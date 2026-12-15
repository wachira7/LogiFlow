import asyncio
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from logistics_project.asgi import application
from realtime.broadcast import publish
from utils.testing import make_company, make_shipment, make_user

ORIGIN = [(b'origin', b'http://localhost:3000')]
MEMORY_LAYER = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@override_settings(CHANNEL_LAYERS=MEMORY_LAYER, CORS_ALLOWED_ORIGINS=['http://localhost:3000'], CORS_ALLOW_ALL_ORIGINS=False)
class RealtimeTests(TransactionTestCase):
    """TransactionTestCase so on_commit publishing actually runs."""

    def setUp(self):
        self.company = make_company()
        self.user = make_user(company=self.company)
        self.token = str(AccessToken.for_user(self.user))

    async def connect(self, origin=ORIGIN):
        comm = WebsocketCommunicator(application, '/ws/ops/', headers=origin)
        connected, _ = await comm.connect()
        return comm, connected

    async def authed(self, token=None):
        comm, _ = await self.connect()
        await comm.send_json_to({'type': 'auth', 'token': token or self.token})
        return comm, await comm.receive_json_from(timeout=3)

    async def test_requires_a_valid_token_first(self):
        comm, connected = await self.connect()
        self.assertTrue(connected)
        await comm.send_json_to({'type': 'subscribe'})  # anything before auth closes the socket
        self.assertEqual((await comm.receive_output(timeout=3))['code'], 4401)

        comm, reply = await self.authed('not-a-jwt')
        self.assertEqual(reply['type'], 'error')
        await comm.disconnect()

    async def test_other_origins_are_rejected(self):
        _, connected = await self.connect([(b'origin', b'https://evil.example')])
        self.assertFalse(connected)

    async def test_company_members_get_their_company_events_only(self):
        comm, ready = await self.authed()
        self.assertEqual(ready, {'type': 'ready', 'company_id': str(self.company.id)})
        other = await sync_to_async(make_company)()
        await sync_to_async(publish)(other.id, 'exception.updated', {'id': 'theirs'})
        await sync_to_async(publish)(self.company.id, 'exception.updated', {'id': 'ours'})
        msg = await comm.receive_json_from(timeout=3)
        self.assertEqual((msg['type'], msg['data']), ('exception.updated', {'id': 'ours'}))
        self.assertTrue(await comm.receive_nothing(timeout=0.3))
        await comm.send_json_to({'type': 'ping'})
        self.assertEqual(await comm.receive_json_from(timeout=3), {'type': 'pong'})
        await comm.disconnect()

    async def test_api_changes_are_pushed(self):
        comm, _ = await self.authed()

        def raise_one():
            from apps.ops import services
            shipment = make_shipment(self.company, status='SHIPPED')
            services.raise_exception(self.company, exception_type='DAMAGED', title='Crushed carton', shipment=shipment, severity='HIGH')
            return shipment
        shipment = await sync_to_async(raise_one)()
        got = {}
        for _ in range(2):
            m = await comm.receive_json_from(timeout=3)
            got[m['type']] = m['data']
        self.assertEqual(got['exception.updated']['severity'], 'HIGH')
        self.assertTrue(got['exception.updated']['created'])
        self.assertEqual(got['shipment.event']['shipment']['number'], shipment.shipment_number)
        await comm.disconnect()

    async def test_inactive_company_cant_connect(self):
        self.company.is_active = False
        await sync_to_async(self.company.save)()
        comm, reply = await self.authed()
        self.assertEqual(reply['type'], 'error')

    def test_publish_never_raises_without_a_layer(self):
        with override_settings(CHANNEL_LAYERS={}):
            publish(self.company.id, 'x', {'a': 1})  # no exception


class FakeLayer:
    def __init__(self):
        self.sent = []

    async def group_send(self, group, message):
        self.sent.append((group, message['event']))


class PublishDoesNotDeadlockTests(SimpleTestCase):
    """The server froze for 15 days: a killed request's thread waited on the event loop while the loop waited on it."""

    async def test_request_thread_never_waits_for_the_event_loop(self):
        import threading

        from realtime import broadcast

        layer, loop_blocked, returned = FakeLayer(), threading.Event(), threading.Event()

        def request_thread():  # a request thread that publishes after its request was killed
            loop_blocked.wait(timeout=5)
            broadcast._send('company.1', 'shipment.event', {'id': 1})
            returned.set()

        with patch('channels.layers.get_channel_layer', return_value=layer):
            work = asyncio.ensure_future(sync_to_async(request_thread, thread_sensitive=False)())
            await asyncio.sleep(0.05)
            # Block the loop until the thread is done, like Django's cleanup does (executor.shutdown() on the loop)
            loop_blocked.set()
            finished = returned.wait(timeout=2)
            await work
            await asyncio.sleep(0.05)  # the queued send runs once the loop is free
        self.assertTrue(finished, 'publish waited for the blocked event loop: this is the deadlock')
        self.assertEqual(layer.sent, [('company.1', 'shipment.event')])

    async def test_queued_sends_go_out_one_at_a_time_in_order(self):
        from realtime import broadcast

        class SlowLayer(FakeLayer):
            busy = peak = 0

            async def group_send(self, group, message):
                SlowLayer.busy += 1
                SlowLayer.peak = max(SlowLayer.peak, SlowLayer.busy)
                await asyncio.sleep(0.001)
                SlowLayer.busy -= 1
                await super().group_send(group, message)

        layer = SlowLayer()

        def request_thread():
            for i in range(50):
                broadcast._send('company.1', f'e{i}', {})

        with patch('channels.layers.get_channel_layer', return_value=layer):
            await sync_to_async(request_thread, thread_sensitive=False)()
            for _ in range(100):
                if len(layer.sent) == 50:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual([e for _, e in layer.sent], [f'e{i}' for i in range(50)])  # none dropped, in order
        self.assertEqual(SlowLayer.peak, 1)  # never more than one connection's worth at a time

    def test_outside_the_server_it_still_sends_directly(self):
        from realtime import broadcast

        layer = FakeLayer()
        with patch('channels.layers.get_channel_layer', return_value=layer):
            broadcast._send('company.1', 'x', {})  # Celery, shell, management commands: no server loop
        self.assertEqual(layer.sent, [('company.1', 'x')])


class MutedPublishTests(TestCase):
    def test_muted_publishes_nothing(self):
        from realtime import broadcast

        with patch.object(broadcast, '_send') as send, self.captureOnCommitCallbacks(execute=True) as callbacks:
            with broadcast.muted():
                broadcast.publish(1, 'x', {})
            broadcast.publish(1, 'y', {})
        self.assertEqual([c.args[1] for c in send.call_args_list], ['y'])
        self.assertEqual(len(callbacks), 1)
