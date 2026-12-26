# Verified Plex origin ranking.
import ipaddress
import re
from urllib.parse import urlsplit


def local(url):
    host = urlsplit(url).hostname or ""
    if host.endswith(".plex.direct"):
        host = host.split(".", 1)[0].replace("-", ".")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".local")
    return addr.is_private and not addr.is_reserved


def candidates(data, target):
    """Only trust HTTPS Plex origins advertised for the pinned server."""
    found = {}
    for item in data if isinstance(data, list) else ():
        if not isinstance(item, dict) or not target or item.get("clientIdentifier") != target:
            continue
        if "server" not in str(item.get("provides", "")).split(","):
            continue
        connections = item.get("connections")
        for c in connections if isinstance(connections, list) else ():
            uri = str(c.get("uri", "")).rstrip("/") if isinstance(c, dict) else ""
            if not trusted_origin(uri):
                continue
            found[uri] = "relay" if c.get("relay") else "lan" if c.get("local") else "direct"
    return found


def ranked(base, paths):
    origins = dict(paths)
    origins.setdefault(base, "lan" if local(base) else "configured")
    rank = {"lan": 0, "direct": 1, "configured": 2, "relay": 3}
    return sorted(origins.items(), key=lambda pair: (rank[pair[1]], pair[0] != base))


def trusted_origin(uri):
    if not isinstance(uri, str) or not re.fullmatch(
        r"https://(?:[a-zA-Z0-9-]+\.)+plex\.direct(?::[0-9]{1,5})?", uri
    ):
        return False
    try:
        return urlsplit(uri).port != 0
    except ValueError:
        return False


def account_connection(resource):
    connections = resource.get("connections")
    if not resource.get("client_identifier") or not isinstance(connections, list):
        return None
    safe = [c for c in connections if isinstance(c, dict) and trusted_origin(c.get("uri"))]
    return min(safe, default=None, key=lambda c: (bool(c.get("relay")), not c.get("local")))
