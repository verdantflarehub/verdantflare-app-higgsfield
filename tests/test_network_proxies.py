import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from higgsfield_gateway.cli import CLI
from higgsfield_gateway.jobs import Gateway
from higgsfield_gateway.management import create_management_app
from higgsfield_gateway.media import Media
from higgsfield_gateway.network_proxies import NetworkProxies, proxy_reference
from test_gateway import FakeCLI, ORG, USER, request

PROXY_ONE = "01a1262d-6404-7974-8699-f5cadbe9ee4e"
PROXY_TWO = "01a1262d-6412-72f2-9c16-6a2564c19aba"


class NetworkProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.network_token = "n" * 40
        self.proxy_calls = []

        def transport_handler(req: httpx.Request) -> httpx.Response:
            self.proxy_calls.append((req.url.path, req.headers.get("Authorization"), req.headers.get("X-Organization-Id"), json.loads(req.content)))
            if req.headers.get("Authorization") != f"Bearer {self.network_token}" or req.headers.get("X-Organization-Id") != ORG:
                return httpx.Response(401, json={"code": "UNAUTHENTICATED"})
            if req.url.path == "/internal/channel-proxies/v1/list":
                return httpx.Response(200, json={
                    "schema_version": 1,
                    "items": [
                        {"proxy_id": PROXY_ONE, "name": "Weyland USA", "protocol": "socks5h", "status": "active", "revision": 2, "expires_at": None},
                        {"proxy_id": PROXY_TWO, "name": "Direct HTTP Gateway", "protocol": "http", "status": "active", "revision": 1, "expires_at": None},
                    ],
                })
            if req.url.path == "/internal/channel-proxies/v1/resolve":
                body = json.loads(req.content)
                if body["proxy_id"] == PROXY_ONE and body["revision"] == 2:
                    return httpx.Response(200, json={
                        "schema_version": 1, "proxy_id": PROXY_ONE, "revision": 2,
                        "protocol": "socks5h", "host": "openclash.openclash.svc.cluster.local",
                        "port": 1082, "username": "", "password": "",
                    })
                if body["proxy_id"] == PROXY_TWO and body["revision"] == 1:
                    return httpx.Response(200, json={
                        "schema_version": 1, "proxy_id": PROXY_TWO, "revision": 1,
                        "protocol": "http", "host": "egress.verdantflare-app.svc.cluster.local",
                        "port": 3128, "username": "svc", "password": "secret!",
                    })
                return httpx.Response(409, json={"code": "CONFLICT"})
            return httpx.Response(404)

        self.net_client = httpx.Client(transport=httpx.MockTransport(transport_handler))
        self.network_proxies = NetworkProxies("http://app-network.verdantflare-app.svc.cluster.local:8080", self.network_token, client=self.net_client)
        self.fake_cli = FakeCLI(self.root / "auth")
        self.real_cli = CLI(Path("hf"), self.root / "auth")
        self.media = Media(self.root / "media", hosts={"media.example.invalid"})
        self.gateway = Gateway(self.root, self.fake_cli, binding="team", organization=ORG, workspace="workspace_test",
                               media=self.media, network_proxies=self.network_proxies)
        self.real_cli.proxy_resolver = self.gateway.resolve_proxy_url
        app = create_management_app(self.gateway, token="m" * 40, execution_token="e" * 40, station_id="station")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.headers = {"Authorization": "Bearer " + "m" * 40, "X-Organization-Id": ORG,
                        "X-User-Id": USER, "X-Station-Id": "station"}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.network_proxies.close()
        self.temp.cleanup()

    async def test_default_account_is_direct_and_strips_proxy_env(self):
        account = (await self.client.get("/accounts/team", headers=self.headers)).json()
        self.assertEqual(account["proxy"], {"mode": "direct"})
        self.assertIsNone(self.gateway.resolve_proxy_url())
        with patch.dict("os.environ", {"HTTPS_PROXY": "http://stale:1081", "http_proxy": "http://stale:1081"}):
            env = self.real_cli.environment()
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("http_proxy", env)

    async def test_list_proxies_and_dynamic_switch_between_proxy_and_direct_with_inflight_job(self):
        # Submit an in-flight remote_pending job first (simulating recovery of remote_pending video_task)
        submitted = self.gateway.submit(request())
        self.assertEqual(submitted["stage"], "remote_pending")

        listed = await self.client.get("/proxies", headers=self.headers)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()["items"]), 2)

        # Switch to OpenClash mixed port (socks5h -> normalized http://)
        patched = await self.client.patch("/accounts/team", headers=self.headers, json={
            "expected_revision": 1,
            "proxy": {"mode": "proxy", "proxy_id": PROXY_ONE, "revision": 2},
        })
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(self.gateway.resolve_proxy_url(), "http://openclash.openclash.svc.cluster.local:1082")
        self.assertEqual(self.real_cli.environment()["HTTPS_PROXY"], "http://openclash.openclash.svc.cluster.local:1082")

        # Switch to authenticated HTTP proxy
        patched2 = await self.client.patch("/accounts/team", headers=self.headers, json={
            "expected_revision": 2,
            "proxy": {"mode": "proxy", "proxy_id": PROXY_TWO, "revision": 1},
        })
        self.assertEqual(patched2.status_code, 200, patched2.text)
        self.assertEqual(self.gateway.resolve_proxy_url(), "http://svc:secret%21@egress.verdantflare-app.svc.cluster.local:3128")

        # Stale revision is rejected with 502 PROXY_UNAVAILABLE without mutating account
        stale = await self.client.patch("/accounts/team", headers=self.headers, json={
            "expected_revision": 3,
            "proxy": {"mode": "proxy", "proxy_id": PROXY_ONE, "revision": 99},
        })
        self.assertEqual(stale.status_code, 502)
        self.assertEqual(stale.json()["code"], "PROXY_UNAVAILABLE")
        self.assertEqual(self.gateway.channel_account.get()["revision"], 3)

        # Switch back to Direct while remote_pending job is still active and verify recovery succeeds
        direct = await self.client.patch("/accounts/team", headers=self.headers, json={
            "expected_revision": 3,
            "proxy": {"mode": "direct"},
        })
        self.assertEqual(direct.status_code, 200, direct.text)
        self.assertIsNone(self.gateway.resolve_proxy_url())
        self.assertEqual(self.gateway.status(submitted["request_id"])["remote_id"], submitted["remote_id"])

    def test_invalid_proxy_references_rejected(self):
        self.assertEqual(proxy_reference(None), {"mode": "direct"})
        self.assertEqual(proxy_reference({"mode": "direct"}), {"mode": "direct"})
        for bad in ({"mode": "other"}, {"mode": "proxy", "proxy_id": "not-uuid", "revision": 1},
                    {"mode": "proxy", "proxy_id": PROXY_ONE, "revision": 0},
                    {"mode": "proxy", "proxy_id": PROXY_ONE, "revision": True},
                    {"mode": "proxy", "proxy_id": PROXY_ONE, "revision": 1, "extra": 1}):
            with self.assertRaises(ValueError):
                proxy_reference(bad)
