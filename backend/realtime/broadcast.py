# realtime/broadcast.py
"""
Publish live events to everyone in a company (or one user). Safe to call from anywhere:
it waits for the surrounding transaction to commit, and never raises into the caller.
"""
import asyncio
import logging
import os
import threading
import weakref
from contextlib import contextmanager

from asgiref.sync import SyncToAsync, async_to_sync
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
import json

log = logging.getLogger(__name__)


def company_group(company_id):
    return f'company.{company_id}'


def user_group(user_id):
    return f'user.{user_id}'


_muted = threading.local()
_pending = set()  # strong references, so queued sends aren't garbage-collected before they run


@contextmanager
def muted():
    """Publish nothing in this block (e.g. while seeding a brand-new demo company nobody is watching yet)."""
    before = getattr(_muted, 'on', False)
    _muted.on = True
    try:
        yield
    finally:
        _muted.on = before


def _server_loop():
    """daphne's event loop when we're in one of its request threads, else None (Celery, shell, management commands)."""
    loop = getattr(SyncToAsync.threadlocal, 'main_event_loop', None)
    if loop is None or getattr(SyncToAsync.threadlocal, 'main_event_loop_pid', None) != os.getpid():
        return None
    return None if loop.is_closed() else loop


_turns = weakref.WeakKeyDictionary()  # event loop -> lock: queued sends go out one at a time, in order


async def _group_send(lock, layer, group, message, event):
    async with lock:  # all at once would overflow the channel layer's small connection pool
        try:
            await layer.group_send(group, message)
        except Exception as exc:  # realtime is best-effort
            log.warning('Realtime publish %s failed: %s', event, exc)


def _queue(loop, layer, group, message, event):
    """Runs on the server's loop."""
    lock = _turns.get(loop)
    if lock is None:
        lock = _turns[loop] = asyncio.Lock()
    task = loop.create_task(_group_send(lock, layer, group, message, event))
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def _send(group, event, data):
    from channels.layers import get_channel_layer

    layer = get_channel_layer()
    if layer is None:
        return
    try:
        # round-trip through JSON so UUIDs, decimals and datetimes arrive as plain values
        payload = json.loads(json.dumps(data, cls=DjangoJSONEncoder))
        message = {'type': 'realtime.event', 'event': event, 'data': payload, 'at': timezone.now().isoformat()}
        loop = _server_loop()
        if loop is not None:
            # Hand the send to the server's loop and don't wait for it. Waiting (async_to_sync) deadlocked the
            # whole server: when daphne kills a request whose client has gone, Django's cleanup blocks the loop
            # until this request thread finishes, while the thread blocked waiting for the loop. 0% CPU, and
            # nothing answered (not even /health/) until a restart.
            loop.call_soon_threadsafe(_queue, loop, layer, group, message, event)
        else:
            async_to_sync(layer.group_send)(group, message)
    except Exception as exc:  # realtime is best-effort; the request must still succeed
        log.warning('Realtime publish %s failed: %s', event, exc)


def publish(company_id, event, data, *, user_id=None):
    if not getattr(settings, 'REALTIME_ENABLED', True) or not company_id or getattr(_muted, 'on', False):
        return
    group = user_group(user_id) if user_id else company_group(company_id)
    transaction.on_commit(lambda: _send(group, event, data))
