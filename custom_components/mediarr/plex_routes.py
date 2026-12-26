# Shared, read-only Plex transport. Never persist discovered addresses or credentials.
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from time import monotonic as now
from xml.etree import ElementTree as ET
from uuid import uuid4

import aiohttp

from .image_timing import record, selected
from .media_details import DOMAIN
from .plex_policy import candidates, local, ranked

_RETRY = 60
_TTL = 900
_NETWORK = (OSError, aiohttp.ClientError, TimeoutError)


async def _identity(session, base, verify):
    async with session.get(base + "/identity", headers={"Accept": "application/json"},
                           timeout=aiohttp.ClientTimeout(total=2), ssl=verify,
                           allow_redirects=False) as response:
        if response.status != 200:
            return None
        try:
            payload = await response.json(content_type=None)
        except ValueError:
            try:
                return ET.fromstring(await response.read()).get("machineIdentifier")
            except ET.ParseError:
                return None
        return payload.get("MediaContainer", {}).get("machineIdentifier")


class Routes:
    def __init__(self, source):
        self.base = source["url"]
        self.target = source["plex_server"]
        self.client = uuid4().hex
        self.lock = asyncio.Lock()
        self.pending = {}
        self.verified = {}
        self.expires = 0
        self.current = "unknown"
        self.changes = 0
        self.paths = {}

    async def refresh(self, session, source):
        if now() < self.expires and not self.lock.locked():
            return
        async with self.lock:
            if now() < self.expires:
                return
            self.expires = now() + _RETRY
            self.verified.clear()
            self.paths.clear()
            base = self.base
            if not self.target:
                if now() < self.pending.get(base, 0):
                    return
                # Legacy account entries lack a stored machine id.
                try:
                    self.target = await _identity(session, base, source.get("verify_ssl", True))
                except (*_NETWORK, ValueError, AttributeError):
                    return
                if not self.target:
                    return
                self.verified[base] = now() + _TTL
            try:
                from .config_flow import _plex_resources
                async with asyncio.timeout(3):
                    data = await _plex_resources(session, self.client, source["token"])
                    paths = candidates(data, self.target)
            except (*_NETWORK, ValueError, AttributeError, TypeError, RuntimeError):
                return
            self.paths = paths
            self.expires = now() + _TTL
            self.pending = {u: t for u, t in self.pending.items() if u in paths or u == base}

    async def choose(self, session, source, excluded):
        # Avoid cloud discovery for a healthy configured LAN server.
        if local(self.base) and self.base not in excluded:
            verify = source.get("verify_ssl", True)
            if await self.check(session, self.base, verify):
                return self.base, "lan", verify
            excluded.add(self.base)

        await self.refresh(session, source)
        # Multi-homed servers may advertise many unreachable interfaces.
        # Leave time for the lower priority routes within the caller's deadline.
        probes = {}
        for url, kind in ranked(self.base, self.paths):
            if url in excluded or now() < self.pending.get(url, 0):
                continue
            if now() >= self.verified.get(url, 0) and url != self.base:
                if probes.get(kind, 0) >= 2:
                    continue
                probes[kind] = probes.get(kind, 0) + 1
            if not self.target and url != self.base:
                continue
            verify = url != self.base or source.get("verify_ssl", True)
            if await self.check(session, url, verify):
                return url, kind, verify
        raise aiohttp.ClientConnectionError("No verified Plex route available")

    async def check(self, session, url, verify):
        async with self.lock:
            if now() < self.pending.get(url, 0):
                return False
            if now() < self.verified.get(url, 0):
                return True
            try:
                actual = await _identity(session, url, verify)
            except (*_NETWORK, ValueError, AttributeError):
                actual = None
            if not self.target and url == self.base:
                self.target = actual
            if not actual or actual != self.target:
                self.reject(url)
                return False
            self.pending.pop(url, None)
            self.verified[url] = now() + _TTL
            return True

    def reject(self, url):
        self.pending[url] = now() + _RETRY
        self.verified.pop(url, None)


def routes_for(hass, source):
    if "plex_server" not in source:
        return None
    scope = sha256(repr((source["url"], source["plex_server"], source["token"],
                         source.get("verify_ssl", True))).encode()).digest()
    routes = hass.data[DOMAIN].setdefault("plex_routes", {})
    if scope not in routes:
        if len(routes) >= 32:
            routes.pop(next(iter(routes)))
        routes[scope] = Routes(source)
    return routes[scope]


@asynccontextmanager
async def plex_get(hass, session, source, path, **kwargs):
    """Retry safe reads before yielding headers. Never replay a caller's body."""
    if not path.startswith("/"):
        raise ValueError("Expected an absolute request path")
    kwargs["allow_redirects"] = False
    routes = routes_for(hass, source)
    if routes is None:
        async with session.get(source["url"] + path, **kwargs) as result:
            selected("manual")
            yield result
        return

    excluded = set()
    for _ in range(6):
        started = now()
        url, route, verify = await routes.choose(session, source, excluded)
        record("route", now() - started)
        excluded.add(url)
        kwargs["ssl"] = verify
        # A dead LAN address must leave time for a direct or relay attempt.
        timeout = kwargs.get("timeout")
        if not isinstance(timeout, aiohttp.ClientTimeout) or timeout.connect is None:
            kwargs["timeout"] = aiohttp.ClientTimeout(
                total=getattr(timeout, "total", None), sock_connect=2)

        async with AsyncExitStack() as stack:
            try:
                result = await stack.enter_async_context(session.get(url + path, **kwargs))
            except _NETWORK:
                routes.reject(url)
                continue
            if result.status in (502, 503, 504):
                routes.reject(url)
                continue
            if routes.current not in ("unknown", route):
                routes.changes += 1
            routes.current = route
            selected(route)
            try:
                yield result
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
                routes.reject(url)
                raise
            return
    raise aiohttp.ClientConnectionError("Plex routes exhausted")


def route_status(hass, source):
    routes = routes_for(hass, source)
    if routes is None:
        return {"route": "manual", "switches": 0}
    return {"route": routes.current, "switches": routes.changes}
