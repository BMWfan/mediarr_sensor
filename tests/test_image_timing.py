import asyncio
import unittest

from custom_components.mediarr.image_timing import image_timings, record, header


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_requests_and_retries(self):
        async def sample(ms):
            with image_timings() as phases:
                record("route", ms / 1000)
                await asyncio.sleep(0)
                record("route", 0.001)
                record("private.example", 1)
            record("route", 1)
            return header(phases)

        self.assertEqual(await asyncio.gather(sample(2), sample(6)),
                         [", mediarr_route;dur=3.0", ", mediarr_route;dur=7.0"])
