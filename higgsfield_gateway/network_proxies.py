"""Consume authorized VerdantFlare Network (app-network) system proxies."""
from __future__ import annotations

import ipaddress
import json
import re
import uuid
from urllib.parse import quote, urlsplit

import httpx

from .jobs import GatewayError


def proxy_reference(value):
    if value is None or value == {"mode": "direct"}:
        return {"mode": "direct"}
    if not isinstance(value, dict) or set(value) != {"mode", "proxy_id", "revision"} or value["mode"] != "proxy":
        raise ValueError("invalid_proxy_reference")
    try:
        identifier = uuid.UUID(value["proxy_id"])
        if not identifier.int or str(identifier) != value["proxy_id"]:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("invalid_proxy_reference") from None
    if type(value["revision"]) is not int or not 1 <= value["revision"] <= 2**53 - 1:
        raise ValueError("invalid_proxy_reference")
    return {"mode": "proxy", "proxy_id": value["proxy_id"], "revision": value["revision"]}


class NetworkProxies:
    def __init__(self, origin: str, token: str, *, client=None):
        parsed = urlsplit(origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or len(token) < 32 or any(c.isspace() for c in token)):
            raise ValueError("invalid_network_configuration")
        self.origin, self.token = origin.rstrip("/"), token
        self.client = client or httpx.Client(trust_env=False, follow_redirects=False, timeout=5)

    def close(self):
        self.client.close()

    def request(self, organization: str, action: str, payload: dict):
        try:
            parsed = uuid.UUID(organization)
            if not parsed.int or str(parsed) != organization:
                raise ValueError()
            with self.client.stream(
                "POST",
                f"{self.origin}/internal/channel-proxies/v1/{action}",
                headers={"Authorization": f"Bearer {self.token}", "X-Organization-Id": organization},
                json={"schema_version": 1, **payload},
            ) as response:
                if response.status_code != 200:
                    raise GatewayError("proxy_unavailable", 502)
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 256 * 1024:
                        raise GatewayError("proxy_unavailable", 502)
                def unique(pairs):
                    result = {}
                    for key, item in pairs:
                        if key in result:
                            raise ValueError()
                        result[key] = item
                    return result
                result = json.loads(data, object_pairs_hook=unique)
                if not isinstance(result, dict) or type(result.get("schema_version")) is not int or result["schema_version"] != 1:
                    raise GatewayError("proxy_unavailable", 502)
                return result
        except GatewayError:
            raise
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise GatewayError("proxy_unavailable", 502) from None

    def list(self, organization: str):
        result = self.request(organization, "list", {})
        if set(result) != {"schema_version", "items"} or not isinstance(result["items"], list) or len(result["items"]) > 128:
            raise GatewayError("proxy_unavailable", 502)
        seen = set()
        for item in result["items"]:
            if not isinstance(item, dict) or set(item) != {"proxy_id", "name", "protocol", "status", "revision", "expires_at"}:
                raise GatewayError("proxy_unavailable", 502)
            try:
                proxy_reference({"mode": "proxy", "proxy_id": item["proxy_id"], "revision": item["revision"]})
            except ValueError:
                raise GatewayError("proxy_unavailable", 502) from None
            if (item["proxy_id"] in seen or not isinstance(item["name"], str) or len(item["name"]) > 200
                    or item["status"] not in {"active", "pending", "off"}
                    or item["protocol"] not in {"http", "https", "socks5", "socks5h"}):
                raise GatewayError("proxy_unavailable", 502)
            seen.add(item["proxy_id"])
        return result

    def resolve_url(self, organization: str, reference: dict) -> str | None:
        try:
            ref = proxy_reference(reference)
        except ValueError:
            raise GatewayError("proxy_unavailable", 502) from None
        if ref["mode"] == "direct":
            return None
        value = self.request(organization, "resolve", {k: ref[k] for k in ("proxy_id", "revision")})
        if (set(value) != {"schema_version", "proxy_id", "revision", "protocol", "host", "port", "username", "password"}
                or value["proxy_id"] != ref["proxy_id"] or type(value["revision"]) is not int
                or value["revision"] != ref["revision"] or value["protocol"] not in {"http", "https", "socks5", "socks5h"}):
            raise GatewayError("proxy_unavailable", 502)
        host = value["host"]
        if not isinstance(host, str) or not host or len(host) > 253:
            raise GatewayError("proxy_unavailable", 502)
        if ":" in host:
            try:
                host = "[" + str(ipaddress.IPv6Address(host)) + "]"
            except ValueError:
                raise GatewayError("proxy_unavailable", 502) from None
        elif not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
            raise GatewayError("proxy_unavailable", 502)
        if type(value["port"]) is not int or not 1 <= value["port"] <= 65535:
            raise GatewayError("proxy_unavailable", 502)
        for name in ("username", "password"):
            if not isinstance(value[name], str) or len(value[name]) > 255 or any(c in value[name] for c in "\0\r\n"):
                raise GatewayError("proxy_unavailable", 502)
        if value["password"] and not value["username"]:
            raise GatewayError("proxy_unavailable", 502)
        protocol = value["protocol"]
        # OpenClash mixed ports (1080-1099) speak both HTTP and SOCKS5; HTTP avoids socksio dependency in httpx and CLI socks5h quirks.
        if protocol in {"socks5", "socks5h"} and host.startswith("openclash.") and not value["username"]:
            scheme = "http"
        else:
            if protocol in {"socks5", "socks5h"}:
                raise GatewayError("proxy_unavailable", 502)
            scheme = protocol
        auth = quote(value["username"], safe="") + ":" + quote(value["password"], safe="") + "@" if value["username"] else ""
        return f"{scheme}://{auth}{host}:{value['port']}"
