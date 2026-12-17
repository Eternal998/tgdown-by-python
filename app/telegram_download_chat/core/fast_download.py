"""Parallel multi-connection media downloader with per-DC connection pooling.

Uses native AES-IGE acceleration (when available via ``crypto_accel``),
512 KB chunk requests to minimize RPC round-trips, persistent per-DC
``MTProtoSender`` pooling with cross-DC auth caching, independent work-stealing
chunk workers with a bounded reorder buffer (eliminating lockstep stalls), and
global connection/cooldown limits to protect Telegram account safety.

The public entry point is :func:`download_file`.
"""

from __future__ import annotations

import asyncio
from collections import deque
import inspect
import logging
import math
import time
from typing import AsyncGenerator, BinaryIO, Dict, List, Optional, Tuple, Union

from telethon import TelegramClient, utils
from telethon.crypto import AuthKey
from telethon.errors import (
    AuthKeyUnregisteredError,
    FileMigrateError,
    FileReferenceExpiredError,
    FloodWaitError,
    InvalidBufferError,
)
from telethon.network import MTProtoSender
from telethon.tl.alltlobjects import LAYER
from telethon.tl.functions import InvokeWithLayerRequest
from telethon.tl.functions.auth import (
    ExportAuthorizationRequest,
    ImportAuthorizationRequest,
)
from telethon.tl.functions.upload import GetFileRequest
from telethon.tl.types import (
    Document,
    InputDocumentFileLocation,
    InputFileLocation,
    InputPeerPhotoFileLocation,
    InputPhotoFileLocation,
)

from .crypto_accel import enable_native_aes

enable_native_aes()

log = logging.getLogger(__name__)

TypeLocation = Union[
    Document,
    InputDocumentFileLocation,
    InputPeerPhotoFileLocation,
    InputFileLocation,
    InputPhotoFileLocation,
]

# Hard ceiling on a single FloodWait. If Telegram asks us to wait longer than
# this on one chunk we bail out and let the caller back off / halve threads
# rather than blocking the whole run.
_MAX_FLOOD_WAIT_SECONDS = 30

# If a single chunk request hasn't returned in this long, treat the parallel
# path as stalled (Telegram likely closed the auxiliary socket and Telethon's
# reconnect loop is spinning on the AttributeError race).
_CHUNK_TIMEOUT_SECONDS = 45

# Hard ceiling on how long we wait for auxiliary senders to disconnect during
# cleanup. Stuck reconnect loops can keep `sender.disconnect()` pending forever.
_CLEANUP_TIMEOUT_SECONDS = 10

# Account-safety global soft budget across ALL concurrent file downloads.
# First connection per active file is always granted so queued files never starve
# in "准备中"; bonus parallel connections only expand within this global cap.
_GLOBAL_MAX_SENDERS = 12
_MAX_PER_DC_POOL = 8
_SENDER_IDLE_TTL_SECONDS = 180.0
_MAX_CHUNK_BYTES = 512 * 1024  # Telegram upload.getFile max optimal part size (512 KB)


class FastDownloadStalled(Exception):
    """Raised when a parallel-chunk request stalls past `_CHUNK_TIMEOUT_SECONDS`."""


class _ReconnectAttrErrorFilter(logging.Filter):
    """Drop Telethon's noisy reconnect-AttributeError tracebacks."""

    def __init__(self) -> None:
        super().__init__()
        self.warned = False

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if not msg.startswith("Unexpected exception reconnecting on attempt"):
            return True
        exc_info = record.exc_info
        if not exc_info or not isinstance(exc_info[1], AttributeError):
            return True
        if "'NoneType' object has no attribute 'connect'" not in str(exc_info[1]):
            return True
        if not self.warned:
            self.warned = True
            log.warning(
                "Telegram closed an auxiliary parallel-download connection; "
                "retrying cleanly on another connection."
            )
        return False


class _ServerClosedRewriteFilter(logging.Filter):
    """Rewrite Telethon's alarming 'Server closed the connection: …' warnings."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage().startswith("Server closed the connection:"):
            record.msg = "Rate limited by Telegram, retrying…"
            record.args = ()
        return True


class _SecurityErrorFilter(logging.Filter):
    """Drop Telethon's 'Security error … wrong session ID' throttling noise."""

    def __init__(self) -> None:
        super().__init__()
        self.warned = False

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if not (
            message.startswith("Security error while unpacking a received message")
            and "wrong session ID" in message
        ):
            return True
        if not self.warned:
            self.warned = True
            log.warning(
                "Telegram is throttling the parallel-download senders "
                "(wrong session ID on replies); suppressing further "
                "security-error noise."
            )
        return False


class _PooledSender:
    """Borrow handle for a pooled MTProtoSender."""

    def __init__(self, dc_id: int, sender: MTProtoSender, pool: "_DCSenderPool") -> None:
        self.dc_id = dc_id
        self.sender = sender
        self.pool = pool
        self.healthy = True
        self.in_flight = False
        self._released = False


class _DCSenderPool:
    """Per-client reusable MTProtoSender pool with shared DC FloodWait gate."""

    def __init__(self, client: TelegramClient, loop: asyncio.AbstractEventLoop) -> None:
        self.client = client
        self.loop = loop
        self._auth_keys: Dict[int, AuthKey] = {}
        self._auth_locks: Dict[int, asyncio.Lock] = {}
        self._export_lock = asyncio.Lock()
        self._idle_senders: Dict[int, deque[Tuple[MTProtoSender, float]]] = {}
        self._dc_cooldown_until: Dict[int, float] = {}
        self._active_slots = 0
        self._active_borrowers = 0
        self._expected_concurrency = 1
        self._slot_cond = asyncio.Condition()
        self._closed = False

    def set_expected_concurrency(self, concurrency: int) -> None:
        """Hint how many sibling files may run concurrently so slots share fairly."""
        try:
            self._expected_concurrency = max(1, int(concurrency))
        except (TypeError, ValueError):
            pass

    def _get_auth_lock(self, dc_id: int) -> asyncio.Lock:
        lock = self._auth_locks.get(dc_id)
        if lock is None:
            lock = asyncio.Lock()
            self._auth_locks[dc_id] = lock
        return lock

    async def wait_dc_cooldown(self, dc_id: int) -> None:
        """Respect any active DC-level FloodWait cooldown before issuing RPCs."""
        until = self._dc_cooldown_until.get(dc_id, 0.0)
        now = time.monotonic()
        if until > now:
            await asyncio.sleep(until - now)

    def note_flood_wait(self, dc_id: int, seconds: int) -> None:
        """Broadcast a short protective pause on ``dc_id`` across all workers."""
        delay = min(max(1, int(seconds)) + 1, _MAX_FLOOD_WAIT_SECONDS)
        until = time.monotonic() + delay
        prev = self._dc_cooldown_until.get(dc_id, 0.0)
        if until > prev:
            self._dc_cooldown_until[dc_id] = until

    def invalidate_auth(self, dc_id: int) -> None:
        """Drop cached exported auth key for ``dc_id`` (e.g. if unregistered)."""
        home_dc = getattr(getattr(self.client, "session", None), "dc_id", None)
        if dc_id != home_dc:
            self._auth_keys.pop(dc_id, None)

    async def _connect_sender(self, dc_id: int, auth_key: Optional[AuthKey]) -> MTProtoSender:
        dc = await self.client._get_dc(dc_id)
        sender = MTProtoSender(auth_key, loggers=self.client._log)
        await sender.connect(
            self.client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=self.client._log,
                proxy=self.client._proxy,
            )
        )
        return sender

    async def _ensure_auth_and_sender(self, dc_id: int) -> MTProtoSender:
        """Create a connected sender on ``dc_id``, exporting auth once per DC."""
        session = getattr(self.client, "session", None)
        home_dc = getattr(session, "dc_id", None)
        if home_dc == dc_id and getattr(session, "auth_key", None) is not None:
            return await self._connect_sender(dc_id, session.auth_key)

        cached = self._auth_keys.get(dc_id)
        if cached is not None:
            return await self._connect_sender(dc_id, cached)

        lock = self._get_auth_lock(dc_id)
        async with lock:
            cached = self._auth_keys.get(dc_id)
            if cached is not None:
                return await self._connect_sender(dc_id, cached)

            sender = await self._connect_sender(dc_id, None)
            try:
                log.debug("Exporting auth once to DC %d for sender pool", dc_id)
                async with self._export_lock:
                    auth = await self.client(ExportAuthorizationRequest(dc_id))
                    prev_query = getattr(self.client._init_request, "query", None)
                    try:
                        self.client._init_request.query = ImportAuthorizationRequest(
                            id=auth.id, bytes=auth.bytes
                        )
                        req = InvokeWithLayerRequest(LAYER, self.client._init_request)
                        await sender.send(req)
                    finally:
                        self.client._init_request.query = prev_query
                if sender.auth_key is not None:
                    self._auth_keys[dc_id] = sender.auth_key
                return sender
            except Exception:
                await self._disconnect_quietly(sender)
                raise

    @staticmethod
    async def _disconnect_quietly(sender: MTProtoSender) -> None:
        try:
            await asyncio.wait_for(sender.disconnect(), timeout=_CLEANUP_TIMEOUT_SECONDS)
        except Exception:
            pass

    def _pop_idle_sender(self, dc_id: int) -> Optional[MTProtoSender]:
        q = self._idle_senders.get(dc_id)
        if not q:
            return None
        now = time.monotonic()
        while q:
            sender, last_used = q.pop()
            if (now - last_used) > _SENDER_IDLE_TTL_SECONDS or not sender.is_connected():
                self.loop.create_task(self._disconnect_quietly(sender))
                continue
            return sender
        return None

    async def borrow_senders(self, dc_id: int, count: int) -> List[_PooledSender]:
        """Borrow 1..``count`` connected senders strictly within ``_GLOBAL_MAX_SENDERS``."""
        count = max(1, count)
        async with self._slot_cond:
            while self._active_slots >= _GLOBAL_MAX_SENDERS and not self._closed:
                await self._slot_cond.wait()
            if self._closed:
                raise RuntimeError("Sender pool is closed")
            free_after_first = _GLOBAL_MAX_SENDERS - self._active_slots - 1
            min_reserve = max(0, self._expected_concurrency - self._active_borrowers - 1)
            spare = max(0, free_after_first - min_reserve)
            granted = 1 + min(count - 1, spare)
            self._active_slots += granted
            self._active_borrowers += 1

        handles: List[_PooledSender] = []
        created_ok = 0
        try:
            async def _get_one() -> _PooledSender:
                idle = self._pop_idle_sender(dc_id)
                if idle is not None:
                    return _PooledSender(dc_id, idle, self)
                sender = await self._ensure_auth_and_sender(dc_id)
                return _PooledSender(dc_id, sender, self)

            first = await _get_one()
            handles.append(first)
            created_ok += 1
            if granted > 1:
                results = await asyncio.gather(
                    *(_get_one() for _ in range(granted - 1)),
                    return_exceptions=True,
                )
                first_err: Optional[BaseException] = None
                for item in results:
                    if isinstance(item, BaseException):
                        if first_err is None:
                            first_err = item
                    else:
                        handles.append(item)
                        created_ok += 1
                if first_err is not None:
                    raise first_err
            return handles
        except Exception:
            for h in handles:
                await self.release_sender(h, _from_borrower=False)
            unreturned = granted - created_ok
            async with self._slot_cond:
                if unreturned > 0:
                    self._active_slots = max(0, self._active_slots - unreturned)
                self._active_borrowers = max(0, self._active_borrowers - 1)
                self._slot_cond.notify_all()
            raise

    async def replace_sender(self, handle: _PooledSender) -> _PooledSender:
        """Discard a broken sender and create a fresh one under the same slot."""
        old_sender = handle.sender
        handle.healthy = False
        await self._disconnect_quietly(old_sender)
        new_sender = await self._ensure_auth_and_sender(handle.dc_id)
        handle.sender = new_sender
        handle.healthy = True
        handle.in_flight = False
        return handle

    async def release_batch(self, handles: List[_PooledSender]) -> None:
        """Return all handles from one borrow call and update borrower count."""
        for h in handles:
            await self.release_sender(h, _from_borrower=False)
        if handles:
            async with self._slot_cond:
                self._active_borrowers = max(0, self._active_borrowers - 1)
                self._slot_cond.notify_all()

    async def release_sender(
        self, handle: _PooledSender, *, _from_borrower: bool = True
    ) -> None:
        """Return healthy sender to DC pool (or disconnect) and free global slot."""
        if handle._released:
            return
        handle._released = True
        try:
            q = self._idle_senders.setdefault(handle.dc_id, deque())
            if (
                handle.healthy
                and not handle.in_flight
                and not self._closed
                and handle.sender.is_connected()
                and len(q) < _MAX_PER_DC_POOL
            ):
                q.append((handle.sender, time.monotonic()))
            else:
                await self._disconnect_quietly(handle.sender)
        finally:
            async with self._slot_cond:
                self._active_slots = max(0, self._active_slots - 1)
                if _from_borrower:
                    self._active_borrowers = max(0, self._active_borrowers - 1)
                self._slot_cond.notify_all()

    async def close(self) -> None:
        """Disconnect all pooled idle senders cleanly."""
        self._closed = True
        senders: List[MTProtoSender] = []
        for q in self._idle_senders.values():
            while q:
                sender, _ = q.popleft()
                senders.append(sender)
        self._idle_senders.clear()
        if senders:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(sender.disconnect() for sender in senders),
                        return_exceptions=True,
                    ),
                    timeout=_CLEANUP_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                pass


def _get_client_pool(client: TelegramClient) -> _DCSenderPool:
    loop = asyncio.get_running_loop()
    pool: Optional[_DCSenderPool] = getattr(client, "_fast_dc_pool", None)
    if pool is None or pool.loop is not loop or pool._closed:
        pool = _DCSenderPool(client, loop)
        try:
            setattr(client, "_fast_dc_pool", pool)
        except Exception:
            pass
    return pool


async def close_client_pool(client: Optional[TelegramClient]) -> None:
    """Close and detach any cached fast-download sender pool on ``client``."""
    if client is None:
        return
    pool: Optional[_DCSenderPool] = getattr(client, "_fast_dc_pool", None)
    if pool is not None:
        await pool.close()
        try:
            delattr(client, "_fast_dc_pool")
        except Exception:
            pass


class ParallelTransferrer:
    """Downloads a Telegram file over pooled per-DC MTProtoSenders without lockstep stalls."""

    def __init__(self, client: TelegramClient, dc_id: Optional[int] = None) -> None:
        enable_native_aes()
        self.client = client
        self.loop = asyncio.get_running_loop()
        session_dc = getattr(getattr(client, "session", None), "dc_id", None)
        self.dc_id: int = dc_id or session_dc or 2
        self._log_filters: List[Tuple[logging.Logger, logging.Filter]] = []

    def _install_log_filter(self) -> None:
        if self._log_filters:
            return
        for logger_name, filter_factory in (
            ("telethon.network.mtprotosender", _ReconnectAttrErrorFilter),
            ("telethon.network.mtprotosender", _SecurityErrorFilter),
            ("telethon.network.connection.connection", _ServerClosedRewriteFilter),
        ):
            logger = logging.getLogger(logger_name)
            log_filter = filter_factory()
            logger.addFilter(log_filter)
            self._log_filters.append((logger, log_filter))

    def _remove_log_filter(self) -> None:
        for logger, log_filter in self._log_filters:
            logger.removeFilter(log_filter)
        self._log_filters = []

    @staticmethod
    def _get_connection_count(
        file_size: int,
        max_count: int = 8,
        full_size: int = 100 * 1024 * 1024,
    ) -> int:
        if file_size > full_size:
            return max_count
        return max(1, math.ceil((file_size / full_size) * max_count))

    @staticmethod
    def get_part_size(file_size: int, part_size_kb: Optional[float] = None) -> int:
        """Return aligned chunk size in bytes for a given file size.

        Uses 512 KB (Telegram's ``MAX_CHUNK_SIZE`` for ``upload.getFile``) by
        default to cut RPC round-trips by 2x-4x vs 128/256 KB, while remaining
        an exact multiple of 128 KB / 256 KB for safe ``.part`` resume alignment.
        """
        if part_size_kb is not None:
            return int(part_size_kb * 1024)
        return _MAX_CHUNK_BYTES

    async def _fetch_chunk(
        self,
        pool: _DCSenderPool,
        handle: _PooledSender,
        file: TypeLocation,
        offset: int,
        limit: int,
    ) -> bytes:
        request = GetFileRequest(file, offset=offset, limit=limit)
        flood_attempts = 0
        socket_retries = 0
        while True:
            await pool.wait_dc_cooldown(handle.dc_id)
            try:
                handle.in_flight = True
                result = await asyncio.wait_for(
                    self.client._call(handle.sender, request),
                    timeout=_CHUNK_TIMEOUT_SECONDS,
                )
                handle.in_flight = False
                return result.bytes
            except asyncio.CancelledError:
                handle.healthy = False
                handle.in_flight = False
                raise
            except asyncio.TimeoutError as e:
                handle.healthy = False
                handle.in_flight = False
                raise FastDownloadStalled(
                    f"Parallel chunk request exceeded {_CHUNK_TIMEOUT_SECONDS}s"
                ) from e
            except FloodWaitError as e:
                handle.in_flight = False
                pool.note_flood_wait(handle.dc_id, e.seconds)
                flood_attempts += 1
                if e.seconds > _MAX_FLOOD_WAIT_SECONDS or flood_attempts > 3:
                    raise
                log.debug(
                    "FloodWait %ss on parallel chunk (attempt %d/3), sleeping",
                    e.seconds,
                    flood_attempts,
                )
                await asyncio.sleep(e.seconds + 0.5)
            except FileReferenceExpiredError:
                handle.in_flight = False
                raise
            except FileMigrateError as e:
                handle.in_flight = False
                old_dc = handle.dc_id
                handle.dc_id = e.new_dc
                self.dc_id = e.new_dc
                if old_dc != e.new_dc:
                    await pool.replace_sender(handle)
                    continue
                raise
            except AuthKeyUnregisteredError:
                handle.healthy = False
                handle.in_flight = False
                pool.invalidate_auth(handle.dc_id)
                if socket_retries < 1:
                    socket_retries += 1
                    await pool.replace_sender(handle)
                    continue
                raise
            except (
                ConnectionError,
                OSError,
                EOFError,
                InvalidBufferError,
                AttributeError,
            ) as e:
                handle.healthy = False
                handle.in_flight = False
                if socket_retries < 2:
                    socket_retries += 1
                    log.debug(
                        "Pooled sender dropped (%s); reconnecting cleanly (%d/2)",
                        e,
                        socket_retries,
                    )
                    await pool.replace_sender(handle)
                    continue
                raise FastDownloadStalled(
                    f"Parallel sender connection error: {e}"
                ) from e

    async def download(
        self,
        file: TypeLocation,
        file_size: int,
        part_size_kb: Optional[float] = None,
        connection_count: Optional[int] = None,
        start_offset: int = 0,
    ) -> AsyncGenerator[bytes, None]:
        connection_count = connection_count or self._get_connection_count(file_size)
        part_size = self.get_part_size(file_size, part_size_kb)
        part_count = math.ceil(file_size / part_size)
        start_part = max(0, min(part_count, start_offset // part_size))
        remaining_parts = part_count - start_part
        if remaining_parts <= 0:
            return

        connection_count = max(1, min(connection_count, remaining_parts))
        log.debug(
            "Parallel download: dc=%d connections=%d part_size=%d start_part=%d part_count=%d",
            self.dc_id,
            connection_count,
            part_size,
            start_part,
            part_count,
        )
        self._install_log_filter()
        pool = _get_client_pool(self.client)
        handles: List[_PooledSender] = []
        tasks: List[asyncio.Task] = []

        try:
            handles = await pool.borrow_senders(self.dc_id, connection_count)
            next_to_claim = start_part
            next_to_yield = start_part
            reorder_buf: Dict[int, bytes] = {}
            max_window = max(6, len(handles) * 4)
            cond = asyncio.Condition()
            eof_seen = False
            fatal_error: Optional[BaseException] = None
            active_workers = len(handles)

            async def _worker(handle: _PooledSender) -> None:
                nonlocal next_to_claim, eof_seen, fatal_error, active_workers
                try:
                    while True:
                        async with cond:
                            while (
                                not eof_seen
                                and fatal_error is None
                                and next_to_claim < part_count
                                and (next_to_claim - next_to_yield) >= max_window
                            ):
                                await cond.wait()

                            if (
                                eof_seen
                                or fatal_error is not None
                                or next_to_claim >= part_count
                            ):
                                return

                            my_part = next_to_claim
                            next_to_claim += 1

                        data = await self._fetch_chunk(
                            pool, handle, file, my_part * part_size, part_size
                        )

                        async with cond:
                            reorder_buf[my_part] = data
                            if not data or len(data) < part_size:
                                eof_seen = True
                            cond.notify_all()
                            if not data or len(data) < part_size:
                                return
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    async with cond:
                        if fatal_error is None:
                            fatal_error = exc
                        cond.notify_all()
                finally:
                    async with cond:
                        active_workers -= 1
                        cond.notify_all()

            tasks = [self.loop.create_task(_worker(h)) for h in handles]

            while next_to_yield < part_count:
                chunk: Optional[bytes] = None
                async with cond:
                    while (
                        next_to_yield not in reorder_buf
                        and fatal_error is None
                        and active_workers > 0
                    ):
                        await cond.wait()

                    if next_to_yield in reorder_buf:
                        chunk = reorder_buf.pop(next_to_yield)
                        next_to_yield += 1
                        cond.notify_all()
                    elif fatal_error is not None:
                        raise fatal_error
                    else:
                        break

                if not chunk:
                    break
                yield chunk
                if len(chunk) < part_size:
                    break
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if handles:
                await pool.release_batch(handles)
            self._remove_log_filter()


async def download_file(
    client: TelegramClient,
    location: TypeLocation,
    out: BinaryIO,
    *,
    file_size: Optional[int] = None,
    connection_count: Optional[int] = None,
    start_offset: int = 0,
    progress_callback=None,
) -> BinaryIO:
    """Download ``location`` to writable binary stream ``out``.

    When ``start_offset`` > 0, resumes from the aligned part boundary; ``out``
    should already be seeked/truncated to ``start_offset``.
    """
    enable_native_aes()
    size = file_size if file_size is not None else getattr(location, "size", None)
    dc_id, input_location = utils.get_input_location(location)
    if size is None:
        raise ValueError("Cannot parallel-download without a known file size")

    downloader = ParallelTransferrer(client, dc_id)
    async for chunk in downloader.download(
        input_location,
        size,
        connection_count=connection_count,
        start_offset=start_offset,
    ):
        out.write(chunk)
        out.flush()
        if progress_callback:
            r = progress_callback(out.tell(), size)
            if inspect.isawaitable(r):
                await r
    return out
