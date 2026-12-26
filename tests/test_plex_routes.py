# Synthetic discovery and HTTP connections only.
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from custom_components.mediarr import plex_routes as p


LAN = "https://192-168-0-9.synthetic.plex.direct:32400"
DIRECT = "https://203-0-113-5.synthetic.plex.direct:32400"
RELAY = "https://relay.synthetic.plex.direct"
SOURCE = dict(url=RELAY, plex_server="alpha", **{"token": ""}, verify_ssl=True)


class Response:
    def __init__(self, status, data):
        self.status, self.data = status, data

    async def __aenter__(self):
        if self.status == 0:
            raise ConnectionError
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self, **kwargs):
        return self.data


class Routes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = SimpleNamespace(data={"mediarr": {}})
        self.calls = []
        self.failed = {}
        self.foreign = set()
        self.discovery = 0
        self.resources = [dict(clientIdentifier="alpha", provides="server", connections=[
            dict(uri=RELAY, relay=True), dict(uri=DIRECT), dict(uri=LAN, local=True)])]

    def get(self, url, **kw):
        self.assertIs(kw["allow_redirects"], False)
        if url.startswith("https://plex.tv/"):
            self.discovery += 1
            return Response(200, self.resources)
        if url.endswith("/identity"):
            self.assertNotIn("X-Plex-Token", kw["headers"])
            name = "other" if url[:-9] in self.foreign else "alpha"
            return Response(200, {"MediaContainer": {"machineIdentifier": name}})
        base = url.removesuffix("/library/sections")
        self.calls.append(base)
        return Response(self.failed.get(base, 200), {})

    async def read(self, source=SOURCE):
        async with p.plex_get(self.hass, self, source, "/library/sections",
                              headers={}, ssl=True, allow_redirects=False) as response:
            return response.status

    async def test_order_and_recovery(self):
        with patch.object(p, "now", return_value=100) as clock:
            self.failed.update({LAN: 0, DIRECT: 503})
            self.assertEqual(await self.read(), 200)
            self.assertEqual(self.calls, [LAN, DIRECT, RELAY])
            self.failed.clear()
            await self.read()
            self.assertEqual(self.calls[-1], RELAY)
            clock.return_value += 65
            await self.read()
            self.assertEqual(self.calls[-1], LAN)

    async def test_foreign_identity_and_untrusted_hosts(self):
        self.foreign.add(LAN)
        self.resources[0]["connections"][:0] = [
            dict(uri="http://bad.plex.direct", local=True),
            dict(uri="https://bad.plex.direct.invalid", local=True),
            dict(uri="https://wrong@bad.plex.direct", local=True)]
        self.resources.append(dict(clientIdentifier="other", provides="server",
                                    connections=[dict(uri=LAN, local=True)]))
        await self.read()
        self.assertEqual(self.calls, [DIRECT])

    async def test_permanent_errors_do_not_fail_over(self):
        for status in (401, 403, 404, 429, 302):
            self.failed[LAN] = status
            self.assertEqual(await self.read(), status)
        self.assertEqual(self.calls, [LAN]*5)

    async def test_manual_is_fixed(self):
        await self.read({"url": DIRECT})
        self.assertEqual(self.calls, [DIRECT])
        self.assertEqual(self.discovery, 0)

    async def test_shared_discovery(self):
        await asyncio.gather(*(self.read() for _ in range(12)))
        self.assertEqual(self.discovery, 1)
        self.assertEqual(self.calls, [LAN]*12)

    async def test_invalid_resources(self):
        self.resources.extend([None, {}, dict(clientIdentifier="alpha", provides="server", connections=1)])
        self.resources[0]["connections"][:0] = [
            dict(uri=LAN + "/redirect", local=True),
            dict(uri=LAN.replace("32400", "99999"), local=True)]
        await self.read()
        self.assertEqual(self.calls, [LAN])

    async def test_local_base_does_not_need_discovery(self):
        await self.read(dict(SOURCE, url=LAN))
        self.assertEqual(self.discovery, 0)
        self.failed[LAN] = 502
        await self.read(dict(SOURCE, url=LAN))
        self.assertEqual(self.calls, [LAN, LAN, DIRECT])

    async def test_old_account_and_status(self):
        source = dict(SOURCE, plex_server=None)
        await self.read(source)
        self.assertEqual(p.route_status(self.hass, source), {"route": "lan", "switches": 0})
        self.failed[LAN] = 504
        await self.read(source)
        self.assertEqual(p.route_status(self.hass, source), {"route": "direct", "switches": 1})
        self.assertEqual(p.route_status(self.hass, SOURCE)["route"], "unknown")

    async def test_unavailable_discovery_keeps_verified_base(self):
        with patch("custom_components.mediarr.config_flow._plex_resources", side_effect=TimeoutError):
            await self.read()
        self.assertEqual(self.calls, [RELAY])

    async def test_no_replay_after_headers(self):
        with self.assertRaises(TimeoutError):
            async with p.plex_get(self.hass, self, SOURCE, "/library/sections"):
                raise TimeoutError
        self.assertEqual(self.calls, [LAN])
        await self.read()
        self.assertEqual(self.calls, [LAN, DIRECT])

    async def test_ha_source_shared_by_library_and_sensor(self):
        from custom_components.mediarr.library import configured_sources
        from custom_components.mediarr.server.plex import _resolve_connection_config

        section = {"use_ha_plex": True}
        self.hass.data["mediarr"]["yaml_config"] = {"plex": section}
        entry = SimpleNamespace(entry_id="fixture", unique_id="alpha",
                                data={"server_config": {"url": RELAY, "token": "fixture"}})
        self.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [entry])
        sensor = _resolve_connection_config(self.hass, section)
        library, = configured_sources(self.hass)
        self.assertEqual(library["plex_server"], "alpha")
        await self.read(sensor)
        await self.read(library)
        self.assertEqual(self.discovery, 1)
        self.assertEqual(self.calls, [LAN, LAN])

    async def test_timing_reports_only_selected_route(self):
        from custom_components.mediarr.image_timing import image_timings, header
        self.failed[LAN] = 503
        with image_timings() as phases:
            await self.read()
        result = header(phases)
        self.assertIn('mediarr_via;desc="direct"', result)
        self.assertIn("mediarr_route;dur=", result)
        self.assertNotIn("plex.direct", result)

    async def test_local_identity_mismatch_never_receives_headers(self):
        self.foreign.add(LAN)
        await self.read(dict(SOURCE, url=LAN))
        self.assertEqual(self.calls, [DIRECT])

    async def test_unreachable_interfaces_leave_room_for_direct(self):
        bad = [f"https://10-0-0-{i}.synthetic.plex.direct" for i in range(10)]
        self.foreign.update(bad)
        self.resources[0]["connections"][:0] = [dict(uri=u, local=True) for u in bad]
        await self.read()
        self.assertEqual(self.calls, [DIRECT])
        self.assertEqual(len(p.routes_for(self.hass, SOURCE).pending), 2)
        await self.read()
        self.assertEqual(self.calls[-1], DIRECT)

    async def test_old_unsafe_account_requires_relink(self):
        from custom_components.mediarr.server.plex import _resolve_connection_config
        config = dict(SOURCE, auth_method="plex_account", verify_ssl=False)
        config.update({"token": "fixture"})
        self.assertTrue(_resolve_connection_config(self.hass, config)["verify_ssl"])
        for url in ("http://untrusted.plex.direct", "https://foreign.invalid"):
            self.assertIsNone(_resolve_connection_config(self.hass, dict(config, url=url)))

    async def test_manual_sensor_default_port_only_on_connection_error(self):
        from custom_components.mediarr.server import plex
        from unittest.mock import AsyncMock, Mock
        session = Mock()
        ok = Response(200, {})
        ok.text = AsyncMock(return_value='<MediaContainer><Directory key="1"/></MediaContainer>')
        session.get.side_effect = [Response(0, {}), ok]
        config = {"url": "https://fixture.invalid", "token": "fixture",
                  "tmdb_api_key": "", "max_items": 10}
        with patch.object(plex, "async_get_clientsession", return_value=session):
            sensor, = await plex.PlexMediarrSensor.create_sensors(self.hass, config)
            self.assertEqual(sensor._base_url, "https://fixture.invalid:32400")
            self.assertTrue(session.get.call_args.kwargs["ssl"])
            session.get.reset_mock()
            session.get.side_effect = [Response(401, {})]
            self.assertFalse(await plex.PlexMediarrSensor.create_sensors(self.hass, config))
            session.get.assert_called_once()
