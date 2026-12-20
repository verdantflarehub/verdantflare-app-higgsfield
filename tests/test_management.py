import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from test_gateway import FakeCLI, ORG, USER, REMOTE, request
from higgsfield_gateway.cli import ProviderError
from higgsfield_gateway.jobs import Gateway
from higgsfield_gateway.management import create_management_app
from higgsfield_gateway.server import create_app
from higgsfield_gateway.refresh import snapshot, observe_success


class ManagementTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cli = FakeCLI(self.root / "auth")
        self.gateway = Gateway(self.root, self.cli, binding="team", organization=ORG,
                               workspace="workspace_test", credit_limit=0, submission_limit=0)
        self.token = "unit-management-" + "m" * 32
        self.execution_token = "unit-execution-" + "e" * 32
        self.app = create_management_app(self.gateway, token=self.token,
                                         execution_token=self.execution_token, station_id="station-test")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        if self.app.state.management.check_task:
            await self.app.state.management.check_task
        await self.client.aclose()
        self.temp.cleanup()

    def headers(self, **overrides):
        return {"Authorization": "Bearer " + self.token, "X-User-Id": USER,
                "X-Organization-Id": ORG, "X-Station-Id": "station-test", **overrides}

    def change(self, **overrides):
        return dict(binding_id="team", revision=1, credit_limit="4", submission_limit=2,
                    operation_id="management-save", **overrides)

    async def test_authorization_projects_only_persisted_rotation_time(self):
        import json
        import time
        path = self.cli.state / "credentials.json"
        expiry = int(time.time()) + 3600
        path.write_text(json.dumps({"auth_version": 2, "expires_at": expiry,
                                    "access_token": "old-secret", "refresh_token": "old-refresh"}))
        before = snapshot(self.cli.state)
        initial = (await self.client.get("/authorization", headers=self.headers())).json()
        self.assertIsNone(initial["last_refresh_at"])
        path.write_text(json.dumps({"auth_version": 2, "expires_at": expiry + 3600,
                                    "access_token": "new-secret", "refresh_token": "new-refresh"}))
        observe_success(self.cli.state, before)
        checked = await self.check()
        self.assertIsNotNone(checked["last_refresh_at"])
        observed = checked["last_refresh_at"]
        for private in ("old-secret", "new-secret", "old-refresh", "new-refresh", "expires_at"):
            self.assertNotIn(private, json.dumps(checked))
        from higgsfield_gateway.management import Management
        self.assertEqual(Management(self.gateway).authorization()["last_refresh_at"], observed)
        path.unlink()
        self.assertIsNone(Management(self.gateway).authorization()["last_refresh_at"])

    async def test_read_and_write_reject_missing_wrong_and_duplicate_identity(self):
        cases = [{}, self.headers(Authorization="Bearer " + self.execution_token),
                 self.headers(**{"X-Organization-Id": "other", "X-Role": "admin"}),
                 self.headers(**{"X-Station-Id": "other"}), self.headers(**{"X-User-Id": ""}),
                 [*self.headers().items(), ("X-User-Id", USER)],
                 [*self.headers().items(), ("Authorization", "Bearer " + self.token)]]
        for headers in cases:
            for path in ["/overview", "/authorization", "/limits"]:
                response = await self.client.get(path, headers=headers)
                self.assertIn(response.status_code, {401, 403})
                self.assertEqual(set(response.json()), {"code"})
            response = await self.client.put("/limits", json=self.change(), headers=headers)
            self.assertIn(response.status_code, {401, 403})
            response = await self.client.post("/authorization/check", json={}, headers=headers)
            self.assertIn(response.status_code, {401, 403})
            response = await self.client.post("/usage/query", json={}, headers=headers)
            self.assertIn(response.status_code, {401, 403})
            response = await self.client.post("/transactions/query", json={}, headers=headers)
            self.assertIn(response.status_code, {401, 403})
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.gateway.limits()["revision"], 1)

    async def test_activity_reports_installation_occupancy_for_runtime(self):
        import json
        bare = {"Authorization": "Bearer " + self.token}
        response = await self.client.get("/v1/activity", headers=bare)
        self.assertEqual((response.status_code, response.json()),
                         (200, {"schema_version": 1, "scope": "installation", "submitted_count": 0, "active_count": 0}))
        with self.gateway.db() as db:
            for job_id, status in (("a", "queued"), ("b", "in_progress"), ("c", "completed"), ("d", "failed"), ("e", "mystery")):
                db.execute("INSERT INTO jobs (id, digest, record) VALUES (?, ?, ?)",
                           (job_id, "sha256:" + job_id, json.dumps({"status": status, "quoted_credits": "0"})))
        response = await self.client.get("/v1/activity", headers=bare)
        self.assertEqual((response.status_code, response.json()["submitted_count"], response.json()["active_count"]),
                         (200, 5, 3))
        for headers in ({}, {"Authorization": "Bearer " + self.execution_token}):
            self.assertEqual((await self.client.get("/v1/activity", headers=headers)).status_code, 401)
        self.assertEqual(self.cli.calls, [])

    async def test_bound_original_can_collect_and_admit_next_quote(self):
        from types import SimpleNamespace
        self.cli.ambiguous = True
        req = request()
        self.gateway.submit(req)
        path = "/calls/" + req.request_id + "/reconcile"
        change = dict(decision="accepted", remote_id=REMOTE, evidence="provider receipt for original",
                      provider_confirmation=True)
        first = await self.client.post(path, json=change, headers=self.headers())
        self.assertEqual(first.status_code, 200)
        self.assertTrue(self.gateway.cost(request(2).generation)["can_submit"])
        self.cli.result = "completed"
        self.gateway.media = SimpleNamespace(collect=lambda identity, *_: {"original": identity, "integrity": "passed",
                                                                              "validation": "passed"})
        self.assertEqual(self.gateway.status(req.request_id)["media"]["original"], req.request_id)
        repeated = await self.client.post(path, json=change, headers=self.headers())
        self.assertEqual(first.json(), repeated.json())
        self.assertEqual(self.gateway.submit(req)["status"], "completed")
        self.assertEqual(sum(call[:2] == ["generate", "create"] for call in self.cli.calls), 1)

    async def test_reconcile_unknown_binding_and_nonacceptance(self):
        self.cli.ambiguous = True
        first = self.gateway.submit(request())
        # Simulate a second legacy unknown intent on the same binding.
        import json
        with self.gateway.db() as db:
            other = json.loads(db.execute("SELECT record FROM jobs").fetchone()[0])
            other["request_id"] = request(2).request_id
            db.execute("INSERT INTO jobs VALUES(?,?,?)", (other["request_id"], "legacy", json.dumps(other)))
        path = "/calls/" + first["request_id"] + "/reconcile"
        bind = dict(decision="accepted", remote_id=REMOTE, evidence="original provider receipt",
                    provider_confirmation=True)
        denied = await self.client.post(path, json=bind, headers=self.headers(Authorization="Bearer " + self.execution_token))
        self.assertEqual(denied.status_code, 401)
        for payload in ({**bind, "remote_id": None}, {**bind, "evidence": " "}, {**bind, "provider_confirmation": False}):
            self.assertEqual((await self.client.post(path, json=payload, headers=self.headers())).status_code, 422)
        wrong = {**bind, "remote_id": "22222222-2222-4222-8222-222222222222"}
        self.assertEqual((await self.client.post(path, json=wrong, headers=self.headers())).status_code, 409)
        async def post(url, body):
            return await self.client.post(url, json=body, headers=self.headers())
        receipt = (await post(path, bind)).json()
        self.assertEqual(receipt["actor"]["user_id"], USER)
        self.assertEqual(receipt["released_credits"], 0)
        self.assertEqual((await post(path, bind)).json(), receipt)
        self.assertEqual(self.gateway.status(first["request_id"])["remote_id"], REMOTE)
        self.assertEqual(self.gateway.submit(request())["stage"], "remote_pending")
        self.assertTrue(self.gateway.cost(request().generation)["can_submit"])
        other_path = "/calls/" + other["request_id"] + "/reconcile"
        self.assertEqual((await post(other_path, bind)).json()["code"], "REMOTE_ID_ALREADY_BOUND")
        reject = dict(decision="not_accepted", evidence="provider support confirmed original request rejected",
                      provider_confirmation=True)
        receipt = (await post(other_path, reject)).json()
        self.assertEqual(receipt["released_credits"], 2)
        self.assertEqual((await post(other_path, reject)).json(), receipt)
        self.assertEqual((await post(other_path, bind)).status_code, 409)
        self.assertEqual(self.gateway.limits()["reserved_credits"], "2")
        self.assertTrue(self.gateway.cost(request().generation)["can_submit"])
        self.assertEqual(self.gateway.status(other["request_id"])["stage"], "not_accepted")
        self.assertEqual(sum(call[:2] == ["generate", "create"] for call in self.cli.calls), 1)

    async def test_management_credential_cannot_generate(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.gateway, self.execution_token)),
                                     base_url="http://test") as execution:
            response = await execution.post("/v1/jobs", json=request().model_dump(), headers=self.headers())
            self.assertEqual(response.status_code, 401)
        response = await self.client.post("/v1/jobs", json=request().model_dump(), headers=self.headers())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.cli.calls, [])
        with self.assertRaisesRegex(ValueError, "independent_management_identity_required"):
            create_management_app(self.gateway, token=self.token, execution_token=self.token, station_id="station-test")

    async def test_retired_limits_reject_writes_without_modifying_history(self):
        before = self.gateway.limits()
        for _ in range(2):
            response = await self.client.put("/limits", json=self.change(), headers=self.headers())
            self.assertEqual(response.status_code, 410)
            self.assertEqual(response.json(), {"code": "TEAM_LIMITS_RETIRED"})
        self.assertEqual(self.gateway.limits(), before)
        self.assertEqual(self.cli.calls, [])

    async def check(self):
        self.app.state.management.next_check = 0
        response = await self.client.post("/authorization/check", json={}, headers=self.headers())
        self.assertEqual(response.status_code, 202)
        await asyncio.wait_for(self.app.state.management.check_task, timeout=2)
        return (await self.client.get("/authorization", headers=self.headers())).json()

    async def test_observation_preserves_last_balance_and_distinguishes_auth_loss(self):
        initial = (await self.client.get("/authorization", headers=self.headers())).json()
        self.assertEqual(initial["status"], "unavailable")
        self.assertIsNone(initial["last_success"])
        observed = await self.check()
        self.assertEqual(observed["status"], "authorized")
        self.assertEqual(observed["last_success"]["balance_credits"], "100")
        self.assertIsNone(observed["last_refresh_at"])
        self.assertNotIn("private@example.invalid", str(observed))
        for error, state in [("provider_timeout", "unavailable"), ("authorization_required", "authorization_required")]:
            with patch.object(self.cli, "run", side_effect=ProviderError(error)):
                failed = await self.check()
            self.assertEqual(failed["status"], state)
            self.assertTrue(failed["stale"])
            self.assertEqual(failed["last_success"], observed["last_success"])
        restored = create_management_app(self.gateway, token=self.token, execution_token=self.execution_token,
                                          station_id="station-test")
        self.assertEqual(restored.state.management.authorization()["last_success"], observed["last_success"])
        self.assertEqual(self.gateway.limits()["submitted_count"], 0)

    async def test_repeated_check_coalesces_then_throttles(self):
        started, release = threading.Event(), threading.Event()
        original = self.gateway.account
        def held():
            started.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test release not received")
            return original()
        try:
            with patch.object(self.gateway, "account", side_effect=held):
                first = await self.client.post("/authorization/check", json={}, headers=self.headers())
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                second = await self.client.post("/authorization/check", json={}, headers=self.headers())
                self.assertEqual(first.json()["check_id"], second.json()["check_id"])
                state = await self.client.get("/authorization", headers=self.headers())
                self.assertEqual(state.json()["pending_check_id"], first.json()["check_id"])
                release.set()
                await asyncio.wait_for(self.app.state.management.check_task, timeout=2)
        finally:
            release.set()
        response = await self.client.post("/authorization/check", json={}, headers=self.headers())
        self.assertEqual(response.status_code, 429)
        self.assertEqual(len([call for call in self.cli.calls if call[:2] == ["account", "status"]]), 1)

    async def test_first_connection_is_distinct_from_revoked_authorization(self):
        (self.cli.state / "binding.json").unlink()
        initial = (await self.client.get("/authorization", headers=self.headers())).json()
        self.assertEqual(initial["status"], "unconnected")
        checked = await self.check()
        self.assertEqual(checked["status"], "unconnected")
        self.assertIsNone(checked["last_success"])
        self.assertEqual(self.cli.calls, [])

    async def test_usage_has_no_prompt_material_or_unproven_charge(self):
        await self.client.put("/limits", json=self.change(), headers=self.headers())
        await asyncio.to_thread(self.gateway.submit, request())
        response = await self.client.post("/usage/query", json={"page_size": 1}, headers=self.headers())
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIsNone(data["items"][0]["provider_charge"])
        self.assertEqual(data["items"][0]["reconciliation_status"], "unreconciled")
        self.assertEqual(data["provider_transactions_status"], "not_collected")
        for private in ["paper boat", USER, "private@example.invalid", "result_url", "workspace_test"]:
            self.assertNotIn(private, response.text)

    async def test_malformed_inputs_do_not_modify_or_call_provider(self):
        for content in ['{"revision":1,"revision":2}', '{"credit_limit":NaN}', 'null',
                        '{"user_id":"pretend-admin"}', '{"x":"' + 'x' * 8192 + '"}']:
            response = await self.client.put("/limits", content=content,
                                              headers={**self.headers(), "Content-Type": "application/json"})
            self.assertEqual(response.status_code, 410)
        response = await self.client.get("/authorization?role=admin", headers=self.headers())
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.gateway.limits()["revision"], 1)
        self.assertEqual(self.cli.calls, [])

    async def test_transactions_are_safe_persistent_and_never_matched_by_amount(self):
        await self.check()
        usage = (await self.client.post("/usage/query", json={}, headers=self.headers())).json()
        self.assertEqual(usage["items"], [])
        snapshot = usage["provider_transactions"]
        self.assertEqual(snapshot["status"], "observed")
        self.assertFalse(snapshot["stale"])
        self.assertEqual(snapshot["last_success"]["items"], [
            {"action": "spend", "direction": "debit", "created_at": "2026-10-14T09:00:00+00:00",
             "credits": "2", "source": "provider_transactions"}])
        self.assertNotIn("private", str(usage))
        count = len(self.cli.calls)
        await self.client.post("/usage/query", json={}, headers=self.headers())
        self.assertEqual(len(self.cli.calls), count)
        original = self.cli.run
        def unavailable(args, timeout=60):
            if args[:2] == ["account", "transactions"]:
                raise ProviderError("provider_timeout")
            return original(args, timeout)
        with patch.object(self.cli, "run", side_effect=unavailable):
            auth = await self.check()
        self.assertEqual(auth["status"], "authorized")
        restored = create_management_app(self.gateway, token=self.token, execution_token=self.execution_token,
                                          station_id="station-test")
        failed = restored.state.management.transaction_snapshot()
        self.assertTrue(failed["stale"])
        self.assertEqual(failed["status"], "unavailable")
        self.assertEqual(failed["last_success"], snapshot["last_success"])
        self.assertEqual(auth["check_status"], "failed")
        self.assertIsNone(auth["error_code"])
        self.assertEqual(auth["check_error_code"], "PROVIDER_TIMEOUT")
        self.assertEqual(failed["check_id"], auth["check_id"])
        self.assertEqual(failed["error_code"], "PROVIDER_TIMEOUT")

    async def test_zero_legacy_limits_do_not_pause_generation(self):
        overview = (await self.client.get("/overview", headers=self.headers())).json()
        self.assertNotEqual(overview["generation_status"], "paused")
        self.cli.cost = 0
        result = await asyncio.to_thread(self.gateway.submit, request())
        self.assertEqual(result["status"], "running")

    async def test_transactions_reject_invalid_provider_payload_without_losing_old_snapshot(self):
        await self.check()
        previous = self.app.state.management.transaction_snapshot()["last_success"]
        original = self.cli.run
        for payload in [{"items": [None]}, {"items": [{}]}, {"items": [{"credits": float("nan"), "created_at": "2026-10-14T09:00:00Z"}]},
                        {"items": [{"credits": True, "created_at": "2026-10-14T09:00:00Z"}]},
                        {"items": [{"credits": 1, "created_at": "2026-10-14"}]}, {"items": [{}] * 21}]:
            def invalid(args, timeout=60):
                return payload if args[:2] == ["account", "transactions"] else original(args, timeout)
            with patch.object(self.cli, "run", side_effect=invalid):
                auth = await self.check()
            self.assertEqual(auth["status"], "authorized")
            snapshot = self.app.state.management.transaction_snapshot()
            self.assertEqual(snapshot["status"], "unavailable")
            self.assertEqual(snapshot["last_success"], previous)

    async def test_check_stays_pending_until_transactions_finish(self):
        started, release = threading.Event(), threading.Event()
        original = self.gateway.transaction_page
        def held(*args, **kwargs):
            started.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test release not received")
            return original(*args, **kwargs)
        try:
            with patch.object(self.gateway, "transaction_page", side_effect=held):
                response = await self.client.post("/authorization/check", json={}, headers=self.headers())
                check_id = response.json()["check_id"]
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                auth = (await self.client.get("/authorization", headers=self.headers())).json()
                self.assertEqual(auth["status"], "authorized")
                self.assertEqual(auth["check_status"], "pending")
                self.assertEqual(auth["check_id"], check_id)
                self.assertEqual(auth["pending_check_id"], check_id)
                usage = (await self.client.post("/usage/query", json={}, headers=self.headers())).json()
                self.assertEqual(usage["check_status"], "pending")
                release.set()
                await asyncio.wait_for(self.app.state.management.check_task, timeout=2)
        finally:
            release.set()
        auth = (await self.client.get("/authorization", headers=self.headers())).json()
        usage = (await self.client.post("/usage/query", json={}, headers=self.headers())).json()
        self.assertEqual(auth["check_status"], "completed")
        self.assertNotIn("pending_check_id", auth)
        self.assertEqual(usage["provider_transactions"]["check_id"], check_id)
        self.assertEqual(usage["provider_transactions"]["last_success"]["check_id"], check_id)

    async def test_check_storage_failure_has_current_identity_and_no_false_success(self):
        previous = await self.check()
        with patch.object(self.app.state.management, "observe", side_effect=OSError("private storage path")):
            failed = await self.check()
        self.assertEqual(failed["check_status"], "failed")
        self.assertEqual(failed["check_error_code"], "STORAGE_UNAVAILABLE")
        self.assertNotEqual(failed["check_id"], previous["check_id"])
        self.assertEqual(failed["last_success"], previous["last_success"])
        self.assertNotIn("private", str(failed))

    async def test_unexpected_check_failure_never_reuses_a_successful_check(self):
        previous = await self.check()
        with patch.object(self.app.state.management, "observe", side_effect=RuntimeError("private internal detail")):
            failed = await self.check()
        self.assertEqual(failed["check_status"], "failed")
        self.assertEqual(failed["check_error_code"], "CHECK_FAILED")
        self.assertNotEqual(failed["check_id"], previous["check_id"])
        self.assertEqual(failed["last_success"], previous["last_success"])
        self.assertNotIn("private", str(failed))

    async def test_expired_reads_keep_original_success_timestamps_without_provider_calls(self):
        import time
        auth = await self.check()
        previous = self.app.state.management.transaction_snapshot()
        calls = len(self.cli.calls)
        with patch("higgsfield_gateway.management.time.time", return_value=time.time() + 301):
            expired_auth = (await self.client.get("/authorization", headers=self.headers())).json()
            expired_usage = (await self.client.post("/usage/query", json={}, headers=self.headers())).json()
        self.assertTrue(expired_auth["stale"])
        self.assertTrue(expired_usage["provider_transactions"]["stale"])
        self.assertEqual(expired_auth["last_success"], auth["last_success"])
        self.assertEqual(expired_usage["provider_transactions"]["last_success"], previous["last_success"])
        self.assertEqual(len(self.cli.calls), calls)

    async def test_restart_does_not_complete_interrupted_check(self):
        import json
        checked = await self.check()
        with self.gateway.db() as db:
            record = json.loads(db.execute("SELECT record FROM management_observation WHERE id=1").fetchone()[0])
            record["check_status"] = "pending"
            db.execute("UPDATE management_observation SET record=? WHERE id=1", (json.dumps(record),))
        from higgsfield_gateway.management import Management
        result = Management(self.gateway).authorization()
        self.assertEqual(result["check_id"], checked["check_id"])
        self.assertEqual(result["check_status"], "failed")
        self.assertEqual(result["check_error_code"], "CHECK_INTERRUPTED")

    async def test_accepted_check_is_durable_before_first_provider_result(self):
        from higgsfield_gateway.management import Management
        previous = await self.check()
        self.app.state.management.next_check = 0
        started, release = threading.Event(), threading.Event()
        original = self.gateway.account
        def held():
            started.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test release not received")
            return original()
        try:
            with patch.object(self.gateway, "account", side_effect=held):
                accepted = await self.client.post("/authorization/check", json={}, headers=self.headers())
                self.assertEqual(accepted.status_code, 202)
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                restarted = Management(self.gateway).authorization()
                self.assertEqual(restarted["check_id"], accepted.json()["check_id"])
                self.assertEqual(restarted["check_status"], "failed")
                self.assertEqual(restarted["check_error_code"], "CHECK_INTERRUPTED")
                self.assertEqual(restarted["observed_at"], previous["observed_at"])
                self.assertEqual(restarted["last_success"], previous["last_success"])
                release.set()
                await asyncio.wait_for(self.app.state.management.check_task, timeout=2)
        finally:
            release.set()

    async def test_check_is_not_accepted_if_pending_identity_cannot_be_persisted(self):
        with patch.object(self.app.state.management, "begin_check", side_effect=OSError("private storage detail")):
            response = await self.client.post("/authorization/check", json={}, headers=self.headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"code": "STORAGE_UNAVAILABLE"})
        self.assertIsNone(self.app.state.management.check_task)
        self.assertEqual(self.cli.calls, [])

    async def test_provider_pages_are_independent_of_journal_and_recent_snapshot(self):
        await self.check()
        recent = self.app.state.management.transaction_snapshot()["last_success"]
        original = self.cli.run
        def pages(args, timeout=60):
            if args[:2] == ["account", "transactions"]:
                return {"items": [{"action": "grant", "credits": 7, "created_at": "2026-10-01T00:00:00Z"}],
                        "has_more": False, "next_cursor": None}
            return original(args, timeout)
        with patch.object(self.cli, "run", side_effect=pages) as cli:
            result = (await self.client.post("/transactions/query", json={"cursor": "provider-page", "page_size": 3},
                                             headers=self.headers())).json()
            self.assertIn((["account", "transactions", "--size", "3", "--cursor", "provider-page"],),
                          [call.args for call in cli.call_args_list])
        self.assertEqual(result["last_success"]["items"][0]["credits"], "7")
        self.assertEqual(result["last_success"]["pagination"], {"status": "known", "next_cursor": None, "has_more": False})
        self.assertEqual(result["last_success"]["coverage"]["kind"], "provider_page")
        self.assertEqual(self.app.state.management.transaction_snapshot()["last_success"], recent)
        with patch.object(self.cli, "run", side_effect=ProviderError("provider_timeout")):
            failed = (await self.client.post("/transactions/query", json={"cursor": "provider-page", "page_size": 3},
                                             headers=self.headers())).json()
            other = (await self.client.post("/transactions/query", json={"cursor": "other-page", "page_size": 3},
                                            headers=self.headers())).json()
        self.assertEqual(failed["last_success"], result["last_success"])
        self.assertTrue(failed["stale"])
        self.assertEqual(failed["error_code"], "PROVIDER_TIMEOUT")
        self.assertIsNone(other["last_success"])
        calls = len(self.cli.calls)
        usage = await self.client.post("/usage/query", json={"page_size": 1}, headers=self.headers())
        self.assertEqual(usage.status_code, 200)
        self.assertEqual(len(self.cli.calls), calls)
        self.assertEqual(self.gateway.limits()["submitted_count"], 0)

    async def test_provider_query_rejects_unbounded_or_unknown_arguments_before_cli(self):
        for body in [{"page_size": 101}, {"page_size": True}, {"cursor": ""}, {"cursor": "x" * 2049},
                     {"cursor": "line\nvalue"}, {"cursor": "\u754c" * 1000}, {"role": "admin"}]:
            with self.subTest(body_keys=list(body)):
                response = await self.client.post("/transactions/query", json=body, headers=self.headers())
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.cli.calls, [])


if __name__ == "__main__":
    unittest.main()
