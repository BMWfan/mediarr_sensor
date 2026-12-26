import unittest

from custom_components.mediarr.plex_policy import account_connection, candidates


class Origins(unittest.TestCase):
    def test_account_and_discovery_enforce_same_policy(self):
        bad = [{"local": True, "uri": uri} for uri in (
            "http://local.plex.direct", "https://foreign.invalid", "https://a.plex.direct:70000",
            "https://user@a.plex.direct", "https://a.plex.direct/path")]
        direct = {"uri": "https://external.plex.direct:32400"}
        lan = {"uri": "https://local.plex.direct:32400", "local": True}
        resource = {"client_identifier": "a", "connections": bad}
        self.assertIsNone(account_connection(resource))
        self.assertIsNone(account_connection({"connections": [lan]}))
        resource["connections"] = bad + [direct]
        self.assertEqual(account_connection(resource), direct)
        resource["connections"].append(lan)
        self.assertEqual(account_connection(resource), lan)
        paths = candidates([dict(resource, provides="server", clientIdentifier="a")], "a")
        self.assertEqual(paths, {direct["uri"]: "direct", lan["uri"]: "lan"})
