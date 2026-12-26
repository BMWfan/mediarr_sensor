# Private, bounded Plex library renditions.
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import closing, nullcontext
import hashlib
import json
import logging
import re
from pathlib import Path
import sqlite3
import time

import aiohttp
from aiohttp import web

from .image_timing import record
from .artwork_policy import Capacity, Comparison, MAX_IMAGE, SIZES, resize, valid_rendition

_LOGGER = logging.getLogger(__name__)
PENDING_BYTES = 8 * 1024 * 1024
PENDING_COUNT = 64
DISK_BYTES = 128 * 1024 * 1024
REVISION_TTL = 7 * 86400
TYPES = {"image/jpeg", "image/png", "image/webp", "image/avif", "image/gif"}
ERRORS = {404: web.HTTPNotFound, 502: web.HTTPBadGateway}


def _matches(body, mime):
    """Reject error pages even if an upstream proxy labels them as images."""
    if mime == "image/webp":
        return body[:4] == b"RIFF" and body[8:12] == b"WEBP"
    if mime == "image/avif":
        return body[4:12] in (b"ftypavif", b"ftypavis")
    return body.startswith({
        "image/jpeg": b"\xff\xd8\xff",
        "image/png": b"\x89PNG\r\n\x1a\n",
        "image/gif": (b"GIF87a", b"GIF89a"),
    }[mime])


def _error(status):
    headers = {"Cache-Control": "no-store"}
    if status == 413:
        return web.HTTPRequestEntityTooLarge(
            max_size=MAX_IMAGE, actual_size=MAX_IMAGE + 1, headers=headers
        )
    return ERRORS[status](headers=headers)


def _disk(directory, key, value=None):
    """Run only on the HA executor. Persist no URLs, credentials or item names."""
    digest = hashlib.sha256(json.dumps((key, SIZES[key[2]])).encode()).hexdigest()
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        return None
    path = directory / "renditions.sqlite"
    if path.is_symlink() or (value is None and not path.is_file()):
        return None
    with closing(sqlite3.connect(path, timeout=1 if value else .05)) as db, db:
        now = int(time.time())
        if value is None:
            row = db.execute(
                "SELECT body, mime, created FROM images WHERE id=? AND created BETWEEN ? AND ? "
                "AND length(body) BETWEEN 1 AND ?", (digest, now-REVISION_TTL+1, now, MAX_IMAGE)
            ).fetchone()
            if row and row[1] in TYPES and valid_rendition(*row[:2]):
                return row
            return None
        db.execute("CREATE TABLE IF NOT EXISTS images "
                   "(id TEXT PRIMARY KEY, created INTEGER, mime TEXT, body BLOB)")
        body, mime, created = value
        db.execute("INSERT OR REPLACE INTO images VALUES (?, ?, ?, ?)",
                   (digest, created, mime, body))
        db.execute("DELETE FROM images WHERE created<=?", (now-REVISION_TTL,))
        db.execute("DELETE FROM images WHERE rowid IN (SELECT rowid FROM "
                   "(SELECT rowid, sum(length(body)) OVER (ORDER BY rowid DESC) AS bytes, "
                   "row_number() OVER (ORDER BY rowid DESC) AS pos FROM images) "
                   "WHERE bytes>? OR pos>4096)", (DISK_BYTES,))


async def _fetch(get, key, mode):
    _, number, kind, revision = key
    path = f"/library/metadata/{number}/{kind}"
    width, height = SIZES[kind]
    params = {"url": path + (f"?v={revision}" if revision else ""), "width": width, "height": height,
              "minSize": 0, "upscale": 0}
    route, query = (path, None) if mode == "original" else ("/photo/:/transcode", params)
    started = time.monotonic()
    async with get(route, params=query) as response:
        received = time.monotonic()
        record("headers", received - started)
        if query and response.status in (400, 404, 405, 415, 501):
            raise Unsupported()
        if response.status == 413 or (response.status == 200 and (response.content_length or 0) > MAX_IMAGE):
            raise _error(413)
        if response.status != 200 or response.content_type not in TYPES:
            raise _error(404 if response.status < 500 else 502)
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(body) + len(chunk) > MAX_IMAGE:
                raise _error(413)
            body.extend(chunk)
        record("body", time.monotonic() - received)
        if not _matches(body, response.content_type):
            raise _error(404)
        return bytes(body), response.content_type


class Unsupported(Exception):
    """Plex does not provide this rendition."""


class Artwork:
    def __init__(self, hass, cache):
        self.hass = hass
        self.cache = cache
        self.slots = Capacity()
        self.profiles = {}
        self.generation = 0
        self.foreground = 0
        self.last_request = 0
        self.diagnostic = None
        self.worker = None
        self.warm_plan = None
        self.warm_offset = 0
        self.locks = {}
        self.failed = OrderedDict()
        self.read_slots = asyncio.Semaphore(4)
        self.pending = OrderedDict()
        self.pending_bytes = 0
        self.writer = None

    def persist(self, key, value):
        # Overflow remains memory-only. Count the in-flight write in both bounds.
        if self.writer and not self.writer.done() and self.writer.cancelling():
            return
        if (not key[3] or not hasattr(self.hass, "config") or key in self.pending
                or len(self.pending) >= PENDING_COUNT
                or self.pending_bytes + len(value[0]) > PENDING_BYTES):
            return
        self.pending[key] = (*value, int(time.time()))
        self.pending_bytes += len(value[0])
        if self.writer is None or self.writer.done():
            self.writer = self.hass.async_create_background_task(
                self._write_pending(), "mediarr-artwork-cache")

    async def _write_pending(self):
        try:
            while self.pending:
                key = next(iter(self.pending))
                value = self.pending[key]
                await self.disk(key, value)
                self.pending_bytes -= len(value[0])
                del self.pending[key]
        finally:
            self.pending.clear()
            self.pending_bytes = 0

    async def stop_writer(self):
        # A concurrent foreground request may create another writer while
        # cancellation is being awaited. Never clear that replacement queue.
        writer = self.writer
        # A task cancelled before first execution never reaches its finally.
        self.pending.clear()
        self.pending_bytes = 0
        if writer and not writer.done():
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        if self.writer is writer:
            self.writer = None

    async def disk(self, key, value=None):
        if not key[3] or not hasattr(self.hass, "config"):
            return None
        # Readers have separate SQLite connections and never queue behind
        # the Python writer. A busy database is a best-effort miss.
        started = time.monotonic()
        async with self.read_slots if value is None else nullcontext():
            try:
                return await self.hass.async_add_executor_job(
                    _disk, self.hass.config.path(".mediarr-artwork"), key, value
                )
            except (OSError, sqlite3.Error):
                _LOGGER.debug("Artwork disk cache unavailable")
                return None
            finally:
                _LOGGER.debug("Artwork %s cache_%s_ms=%.1f", key[2],
                              "read" if value is None else "write",
                              (time.monotonic()-started)*1000)

    async def load(self, key, get, *, background=False):
        if not background:
            self.interrupt_diagnostic()
            self.generation += 1
            self.foreground += 1
        try:
            return await self._load(key, get, background)
        finally:
            if not background:
                self.foreground -= 1
                self.last_request = time.monotonic()

    async def _load(self, key, get, background):
        # Waiters recheck both caches and failures. A cancelled leader releases
        # its slot and the next waiter may safely retry.
        state = self.locks.setdefault(key, [asyncio.Lock(), 0])
        state[1] += 1
        start = time.monotonic()
        try:
            async with state[0]:
                record("lock", time.monotonic() - start)
                cached = self.cache.get(key)
                if cached and time.monotonic()-cached[0] < (REVISION_TTL if key[3] else 300):
                    self.cache.move_to_end(key)
                    return cached[1:], "memory"
                failure = self.failed.get(key)
                if failure and failure[0] > time.monotonic():
                    raise _error(failure[1])
                self.failed.pop(key, None)
                reading = time.monotonic()
                value = await self.disk(key)
                record("disk_read", time.monotonic() - reading)
                origin = "disk"
                if not value:
                    if background and not self.idle():
                        return None, "deferred"
                    origin = "plex"
                    try:
                        async with asyncio.timeout(25):
                            value = await self.fetch(get, key, start, background)
                    except (aiohttp.ClientError, TimeoutError, web.HTTPException) as exc:
                        status = exc.status if isinstance(exc, web.HTTPException) else 502
                        if background:
                            raise _error(status) from None
                        delay = {413: 300, 404: 60, 502: 5}[status]
                        self.failed[key] = (time.monotonic()+delay, status)
                        if len(self.failed) > 1024:
                            self.failed.popitem(last=False)
                        raise _error(status) from None
                if origin == "disk":
                    body, mime, created = value
                    age = max(0, time.time() - created)
                else:
                    body, mime = value
                    age = 0
                    self.persist(key, value)
                item = (body, mime, '"' + hashlib.sha256(body).hexdigest() + '"')
                self.cache[key] = (time.monotonic()-age, *item)
                self.cache.move_to_end(key)
                while len(self.cache) > 256 or sum(len(v[1]) for v in self.cache.values()) > 32*1024*1024:
                    self.cache.popitem(last=False)
                return item, origin
        finally:
            state[1] -= 1
            if not state[1]:
                del self.locks[key]

    def profile(self, key):
        return self.profiles.setdefault((key[0], key[2]), Comparison())

    async def measure(self, get, key, mode):
        start = time.monotonic()
        try:
            body, mime = await _fetch(get, key, mode)
        finally:
            received = time.monotonic()
            record("fetch", received - start)
        size = len(body)
        if mode == "original":
            scaled = await self.hass.async_add_executor_job(resize, body, key[2])
            if not scaled:
                raise _error(404)
            body, mime = scaled, "image/jpeg"
        elif not await self.hass.async_add_executor_job(valid_rendition, body, mime):
            raise _error(404)
        ready = time.monotonic()
        record("process", ready - received)
        metrics = ((received-start)*1000, (ready-start)*1000, size, len(body))
        _LOGGER.debug("Artwork %s %s fetch_ms=%.1f ready_ms=%.1f received=%d output=%d",
                      key[2], mode, *metrics)
        return (body, mime), metrics

    def idle(self):
        return not self.foreground and time.monotonic()-self.last_request > 1

    async def fetch(self, get, key, start, background):
        queued = time.monotonic()
        async with self.slots.slot(key[2] == "art"):
            sent = time.monotonic()
            record("queue", sent - queued)
            profile = self.profile(key)
            compare = background and profile.attempts < 6 and len(profile.pairs) < 4
            original = bool(profile.attempts % 2) if compare else profile.original
            first, second = (("original", "transcode") if original else ("transcode", "original"))
            if compare:
                profile.attempts += 1
            try:
                async with asyncio.timeout(15):
                    try:
                        value, metrics = await self.measure(get, key, first)
                    except (Unsupported, web.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
                        if not original and not isinstance(exc, Unsupported):
                            raise
                        compare = False
                        try:
                            value, metrics = await self.measure(get, key, second)
                        except Unsupported:
                            raise _error(404) from None
                    if compare:
                        self.probe = (profile, first, metrics, second)
            finally:
                elapsed = time.monotonic()-sent
                _LOGGER.debug("Artwork %s before_plex_ms=%.1f plex_ms=%.1f background=%s",
                              key[2], (sent-start)*1000, elapsed*1000, background)
            return value

    def schedule(self, sources, rows, scope, transport, current):
        # Keep the landing screen hot, then advance through older titles in
        # small batches. Only a complete library refresh can start a batch.
        def added(row):
            try:
                return int(row.get("added") or 0)
            except (TypeError, ValueError):
                return 0
        def landing_priority(row):
            # Match Cinema's default filter, including partially watched series.
            progress = row.get("episode_progress") or {}
            watched = row.get("watched") is True
            if row.get("media_type") == "tv" and progress.get("available") is True:
                watched = not progress.get("unwatched_count")
            return watched, -added(row)

        recent = sorted(rows, key=landing_priority)
        jobs = []
        def append_images(kind, batch):
            for row in batch:
                index = row.get("_image_source")
                number = row.get("key")
                revision = row.get(f"_{kind}_revision")
                if (type(index) is not int or not 0 <= index < len(sources)
                        or sources[index]["provider"] != "plex"
                        or not row.get(f"_has_{kind}")
                        or not re.fullmatch(r"[0-9]{1,19}", str(number))
                        or not re.fullmatch(r"[a-f0-9]{16}", str(revision))):
                    continue
                source = sources[index]
                key = (scope([source]), str(number), kind, revision)
                jobs.append((key, source))
        append_images("thumb", recent[:12])
        append_images("art", recent[:4])
        signature = tuple(key for key, _ in jobs)
        now = time.monotonic()
        if self.warm_plan == signature and (
                now-self.scheduled < 900 or self.worker and not self.worker.done()):
            return
        if self.diagnostic and not self.diagnostic.done():
            return
        # Advance independently for each kind, wrapping to the first older
        # item when the end of the current snapshot has been reached.
        for kind, head, size in (("thumb", 12, 24), ("art", 4, 8)):
            pages = max(1, (len(recent)-head+size-1)//size)
            start = head + self.warm_offset % pages * size
            append_images(kind, recent[start:start+size])
        self.warm_offset += 1
        self.stop()
        self.warm_plan, self.scheduled = signature, now
        if jobs:
            self.worker = self.hass.async_create_background_task(
                self.warm(jobs, transport, current), "mediarr-artwork")

    def interrupt_diagnostic(self):
        if self.diagnostic and not self.diagnostic.done():
            self.diagnostic.cancel()

    def stop(self):
        self.interrupt_diagnostic()
        if self.worker and not self.worker.done():
            self.worker.cancel()
        self.warm_plan = None

    async def warm(self, jobs, transport, current):
        failures = skipped = 0
        for key, source in jobs:
            await asyncio.sleep(.2)
            while not self.idle():
                await asyncio.sleep(.5)
            if not current():
                return
            try:
                generation = self.generation
                get = transport(source)
                self.probe = None
                await self.load(key, get, background=True)
                # The first response is now published and its lock released.
                if self.probe and generation == self.generation and self.idle() and current():
                    profile, first, metrics, second = self.probe
                    try:
                        async with self.slots.slot(key[2] == "art"):
                            async with asyncio.timeout(4):
                                _, other = await self.measure(get, key, second)
                    except (Unsupported, web.HTTPException, aiohttp.ClientError, TimeoutError):
                        continue
                    if generation != self.generation or not current():
                        continue
                    profile.pairs.append((metrics, other) if first == "original" else (other, metrics))
            except web.HTTPException as exc:
                if exc.status in (404, 413):
                    skipped += 1
                    if skipped >= 6:
                        return
                    continue
                failures += 1
                if failures >= 2:
                    return
