# Synthetic transport only.
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from PIL import Image
from custom_components.mediarr import artwork as a
from custom_components.mediarr import library as lib


class ArtworkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.hass = SimpleNamespace(
            config=SimpleNamespace(path=lambda name: str(self.root / name)),
            async_add_executor_job=asyncio.to_thread,
            async_create_background_task=lambda coro, name: asyncio.create_task(coro),
        )
        self.loader = a.Artwork(self.hass, OrderedDict())
        self.key = ("source", "77", "thumb", "1234567890abcdef")
        self.calls = []
        self.active = self.peak = self.wide = self.max_wide = 0
        self.status = 200
        self.mime = "image/jpeg"
        out = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(out, "JPEG")
        self.body = self.good = out.getvalue()
        self.length = None

    @asynccontextmanager
    async def get(self, route, params, **kwargs):
        self.calls.append((route, params, kwargs))
        wide = (params or {}).get("url", route).endswith("/art")
        self.active += 1
        self.wide += wide
        self.peak = max(self.peak, self.active)
        self.max_wide = max(self.max_wide, self.wide)
        try:
            async def chunks(size):
                for i in range(0, len(self.body), size):
                    yield self.body[i:i+size]
            await asyncio.sleep(.005)
            yield SimpleNamespace(status=self.status if params else 200,
                                  content_type=self.mime, content_length=self.length,
                                  content=SimpleNamespace(iter_chunked=chunks))
        finally:
            self.active -= 1
            self.wide -= wide

    async def test_cold_restart_isolation_and_expiry(self):
        item, origin = await self.loader.load(self.key, self.get)
        self.assertEqual(origin, "plex")
        self.assertEqual(self.calls[0][1]["width"], 360)
        self.assertEqual((await self.loader.load(self.key, self.get))[1], "memory")
        await self.loader.writer
        cold = a.Artwork(self.hass, OrderedDict())
        self.assertEqual(await cold.load(self.key, self.get), (item, "disk"))
        for key in [("new", *self.key[1:]), (*self.key[:3], "a"*16),
                    (*self.key[:2], "art", self.key[-1])]:
            self.assertEqual((await cold.load(key, self.get))[1], "plex")
        self.assertEqual(self.calls[-1][1]["width"], 1280)
        self.assertNotEqual(self.calls[0][1]["url"], self.calls[2][1]["url"])
        await cold.writer
        with patch.object(a.time, "time", return_value=a.time.time()+6*86400):
            self.assertIsNotNone(await cold.disk(self.key))
        with patch.object(a.time, "time", return_value=a.time.time()+7*86400+1):
            self.assertIsNone(await cold.disk(self.key))
        self.assertEqual(len(self.calls), 4)

    async def test_burst_and_duplicate_waiters(self):
        keys = [("source", str(i), "thumb" if i%2 else "art", "") for i in range(100)]
        await asyncio.gather(*(self.loader.load(k, self.get) for k in keys*3))
        self.assertEqual(len(self.calls), 100)
        self.assertEqual((self.peak, self.max_wide), (4, 2))
        self.assertFalse(self.loader.locks)
        self.assertFalse(list(self.root.iterdir()))

    async def test_size_cap_backoff_and_revision_recovery(self):
        self.body = b"x" * (a.MAX_IMAGE+1)
        for _ in range(6):
            with self.assertRaises(web.HTTPRequestEntityTooLarge):
                await self.loader.load(self.key, self.get)
        self.assertEqual(len(self.calls), 1)
        self.body = self.good
        self.assertEqual((await self.loader.load((*self.key[:3],"b"*16), self.get))[0][0], self.good)
        await self.loader.writer
        self.length = a.MAX_IMAGE+1
        with self.assertRaises(web.HTTPRequestEntityTooLarge):
            await self.loader.load((*self.key[:3],"c"*16), self.get)

    async def test_legacy_and_invalid_responses(self):
        self.status = 404
        out = BytesIO()
        Image.new("RGB", (720, 1080), "blue").save(out, "JPEG")
        self.body = out.getvalue()
        await self.loader.load(self.key, self.get)
        self.assertEqual(self.calls[1][0], "/library/metadata/77/thumb")
        await self.loader.writer
        self.status = 200
        self.mime = "text/html"
        for _ in range(2):
            with self.assertRaises(web.HTTPNotFound):
                await self.loader.load((*self.key[:3], ""), self.get)
        self.assertEqual(len(self.calls), 3)
        self.status = 503
        with self.assertRaises(web.HTTPBadGateway):
            await self.loader.load((*self.key[:3], "d"*16), self.get)
        self.assertEqual(len(self.calls), 4)

    async def test_stalled_writes_do_not_hold_slots(self):
        resume = asyncio.Event()
        waiting = asyncio.Event()
        count = 0

        async def stalled(key, value=None):
            nonlocal count
            if value:
                count += 1
                if count == 1:
                    waiting.set()
                await resume.wait()

        self.loader.disk = stalled
        tasks = [asyncio.create_task(self.loader.load(
            ("source", str(i), "thumb", "a"*16), self.get)) for i in range(24)]
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            await asyncio.wait_for(asyncio.gather(*tasks), 2)
            self.assertEqual(len(self.calls), 24)
            self.assertLessEqual(self.peak, 4)
            self.assertEqual(count, 1)
            self.assertEqual(len(self.loader.pending), 24)
        finally:
            resume.set()
            await asyncio.gather(*tasks)
            await self.loader.writer
        self.assertEqual(count, 24)

    async def test_cancel_releases_slot_and_disk_failure_is_nonfatal(self):
        task = asyncio.create_task(self.loader.load((*self.key[:3], ""), self.get))
        while not self.active:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.loader.locks)
        with patch.object(a, "_disk", side_effect=OSError):
            self.assertEqual((await self.loader.load(self.key, self.get))[1], "plex")

            await self.loader.writer
            self.assertFalse(self.loader.pending)

    async def test_mislabeled_body_never_cached(self):
        self.body = b"<html>not an image</html>"
        with self.assertRaises(web.HTTPNotFound):
            await self.loader.load(self.key, self.get)
        self.assertIsNone(await self.loader.disk(self.key))

    async def test_truncated_rendition_is_not_cached(self):
        self.body = self.good[:-20]
        for _ in range(2):
            with self.assertRaises(web.HTTPNotFound):
                await self.loader.load(self.key, self.get)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(self.key, self.loader.cache)
        self.assertIsNone(await self.loader.disk(self.key))

    async def test_restart_discards_invalid_cached_image(self):
        await self.loader.disk(self.key, (self.good[:-20], self.mime, int(a.time.time())))
        cold = a.Artwork(self.hass, OrderedDict())
        item, origin = await cold.load(self.key, self.get)
        self.assertEqual((origin, item[:2]), ("plex", (self.good, self.mime)))
        await cold.writer
        self.assertEqual((await cold.disk(self.key))[:2], item[:2])

    async def test_disk_eviction(self):
        with patch.object(a, "DISK_BYTES", len(self.body)):
            await self.loader.load(self.key, self.get)
            other = (*self.key[:3], "f"*16)
            await self.loader.load(other, self.get)
            await self.loader.writer
            self.assertIsNone(await self.loader.disk(self.key))
            self.assertIsNotNone(await self.loader.disk(other))

    async def test_view_rendition_private_headers_and_legacy_request(self):
        self.hass.data = {lib.DOMAIN: {"library_client": SimpleNamespace()}}
        request = SimpleNamespace(app={lib.KEY_HASS:self.hass}, query={}, headers={})
        source = dict(provider="plex", url="https://fixture.invalid", token=None)
        with patch.object(lib, "configured_sources", return_value=[source]), patch.object(
            lib, "async_get_clientsession", return_value=SimpleNamespace(get=self.get)
        ):
            view = lib.LibraryImageView()
            response = await view.get(request, "0", "77")
            for phase in ("plex", "lock", "disk_read", "queue", "fetch", "headers", "body", "process"):
                self.assertIn(f"mediarr_{phase};dur=", response.headers["Server-Timing"])
            self.assertNotIn("fixture", response.headers["Server-Timing"])
            self.assertEqual(response.headers["Cache-Control"], "private, max-age=300")
            self.assertEqual(self.calls[0][0], "https://fixture.invalid/photo/:/transcode")
            self.assertFalse(self.calls[0][2]["allow_redirects"])
            self.assertEqual(self.calls[0][1]["url"], "/library/metadata/77/thumb")
            request.headers["If-None-Match"] = response.headers["ETag"]
            self.assertEqual((await view.get(request, "0", "77")).status, 304)

    async def test_fetch_includes_failed_transcode_before_original(self):
        from custom_components.mediarr.image_timing import image_timings
        self.status = 415
        with image_timings() as phases:
            await self.loader.load(self.key, self.get)
        self.assertEqual(len(self.calls), 2)
        self.assertGreaterEqual(phases["fetch"], phases["headers"] + phases["body"])
        await self.loader.writer
