# Home Assistant integration module
"""Ordered Plex reads with bounded fan-out and no speculative offsets on short pages."""
import asyncio

from .media_details import MediaDetailsError

PAGE_SIZE = 100
WINDOW = 3


async def plex_records(get, source, key):
    """Probe the first page, then read at most three known offsets together."""
    async def page(offset):
        response = await get(source, f"/library/sections/{key}/all", includeGuids=1, sort="addedAt:desc",
                             **{"X-Plex-Container-Start": offset,
                                "X-Plex-Container-Size": PAGE_SIZE})
        return response.get("MediaContainer", {})

    records = []
    total = None
    width = 1
    while total is None or len(records) < total:
        start = len(records)
        stop = start + width * PAGE_SIZE
        offsets = range(start, min(stop, total) if total is not None else stop, PAGE_SIZE)
        # Drain the bounded batch on a provider failure before another refresh.
        pages = await asyncio.gather(*(page(n) for n in offsets), return_exceptions=True)
        for offset, result in zip(offsets, pages):
            if isinstance(result, BaseException):
                raise result
            rows = result.get("Metadata", [])
            if not isinstance(rows, list):
                raise MediaDetailsError("library_incomplete", "Invalid Plex library records.")
            end = offset + len(rows)
            try:
                total = int(result.get("totalSize", total if total is not None
                                       else result.get("size", end)))
                actual = int(result.get("offset", offset))
            except (TypeError, ValueError) as error:
                raise MediaDetailsError("library_incomplete", "Invalid Plex page bounds.") from error
            if actual != offset or total < end or (not rows and end < total):
                raise MediaDetailsError("library_incomplete", "Plex returned an incomplete library page.")
            records.extend(rows)
            if end >= total:
                return records
            if len(rows) != PAGE_SIZE:
                # A server-side page cap invalidates later speculative offsets.
                width = 1
                break
            width = WINDOW
    return records
