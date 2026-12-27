import hashlib
import json
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from higgsfield_gateway.cli import ProviderError
from higgsfield_gateway.jobs import Gateway
from higgsfield_gateway.media import Media
from higgsfield_gateway.server import create_app
from test_gateway import FakeCLI, ORG, request


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.cli = FakeCLI(root / "auth")
        self.gateway = Gateway(root, self.cli, binding="team", organization=ORG, workspace="workspace_test",
                               credit_limit=70, submission_limit=2)
        self.token = "test-internal-token-" + "a" * 32
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.gateway, self.token)),
                                       base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.temp.cleanup()

    async def test_budget_is_scoped_and_does_not_upload(self):
        headers = self.headers() | {"X-VF-Organization-Id": ORG}
        listing = dict(action="list", operation="video.generate")
        dims = dict(duration_seconds=dict(minimum=4, maximum=15), aspect_ratio={"enum": ["16:9"]},
                    mode={"enum": ["text_to_video", "reference_to_video"]}, resolution={"enum": ["720p"]})
        cap = dict(model_id="seedance_2_5", operation="video.generate", execution_state="enabled",
                   parameter_schema=dict(properties=dims))
        async def read(data):
            return await self.client.post("/v1/budget", json=data, headers=headers)
        with patch("higgsfield_gateway.budget.capabilities", return_value=dict(capabilities=[cap])):
            denied = await self.client.post("/v1/budget", json=listing, headers=self.headers())
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(len((await read(listing)).json()["models"]), 1)
            spec = dict(mode="text_to_video", duration_seconds=5, resolution="720p", aspect_ratio="16:9",
                        first_frame=False, last_frame=False)
            data = dict(listing, action="quote", model_id=cap["model_id"], spec=spec, count=3)
            self.assertEqual((await read(data)).json()["amount"], "6")
            self.assertEqual([args[:2] for args in self.cli.calls], [["generate", "cost"]])
            self.assertEqual((await read(dict(data, prompt="private"))).status_code, 422)
            spec.update(mode="reference_to_video", image_count=1, video_count=0, audio_count=0)
            self.assertEqual((await read(data)).json()["status"], "unknown")
            cap["execution_state"] = "adapter_connected_unverified"
            self.assertEqual((await read(listing)).json()["models"], [])
            self.assertEqual((await read(data)).status_code, 422)
            self.assertEqual(len(self.cli.calls), 1)

    async def test_retired_budget_fields_never_reach_gateway(self):
        job = request().model_dump()
        for field in ("price_ceiling", "budget_limit", "budget_unit", "budget_per_call",
                      "total_budget", "points", "platform_points",
                      "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"):
            for value in (None, 0, "private-value"):
                generation = {**job["generation"], field: value}
                for path, body in (("/v1/jobs", {**job, field: value}),
                                   ("/v1/jobs", {**job, "generation": generation}),
                                   ("/v1/cost", generation)):
                    with self.subTest(path=path, field=field, value=value):
                        reply = await self.client.post(path, json=body, headers=self.headers())
                        self.assertEqual(reply.status_code, 422)
                        self.assertEqual(reply.json()["error"], "unsupported_parameter")
                        self.assertEqual(reply.json()["field"], field)
                        self.assertFalse(reply.json()["accepted"])
                        self.assertIn("Update", reply.json()["message"])
                        self.assertNotIn("private-value", reply.text)
        denied = await self.client.post("/v1/jobs", json={**job, "price_ceiling": 1})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.gateway.limits()["submitted_count"], 0)

    def headers(self):
        return {"Authorization": "Bearer " + self.token}

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    async def test_real_mismatch_retained_and_gated(self):
        job = request()
        self.gateway.submit(job)
        self.cli.result = "completed"
        raw = subprocess.check_output([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "color=black:s=1916x1080:r=24:d=2", "-c:v", "mpeg4",
            "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"])
        calls = []
        def fetch(req):
            calls.append(req)
            return httpx.Response(200, content=raw, headers={"content-type": "video/mp4"})
        with httpx.Client(transport=httpx.MockTransport(fetch)) as client:
            media = Media(Path(self.temp.name) / "media", client=client)
            self.gateway.media = media
            with patch.object(media, "validate_url"):
                result = self.gateway.status(job.request_id)
                self.assertEqual(result, self.gateway.status(job.request_id))
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["lifecycle"]["generation"], "completed")
        self.assertEqual(result["lifecycle"]["validation"], "mismatch")
        self.assertEqual(result["media"]["ratio_error_px"], 4)
        self.assertEqual(result["media"]["sha256"], hashlib.sha256(raw).hexdigest())
        base = "/v1/jobs/" + job.request_id
        headers = self.headers()
        self.assertEqual((await self.client.get(base + "/content", headers=headers)).status_code, 409)
        self.assertEqual((await self.client.get(base + "/original", headers=headers)).status_code, 404)
        for key in ("organization_id", "user_id", "project_id", "binding_id", "remote_id"):
            headers["x-" + key.replace("_", "-")] = self.gateway.load(job.request_id)[key]
        response = await self.client.get(base + "/original", headers=headers)
        self.assertEqual(response.content, raw)
        media.path(job.request_id).write_bytes(b"tampered")
        self.assertEqual((await self.client.get(base + "/original", headers=headers)).status_code, 503)

    async def test_recovery_is_explicit_scoped_and_replay_safe(self):
        job = request()
        self.gateway.submit(job)
        self.cli.result = "completed"
        base = "/v1/jobs/" + job.request_id
        failed = self.gateway.status(job.request_id)
        calls = list(self.cli.calls)
        self.assertEqual(self.gateway.status(job.request_id), failed)
        self.assertEqual(calls, self.cli.calls)
        headers = self.headers()
        op = {"operation_id": "f" * 32}
        denied = await self.client.post(base + "/recover", json=op, headers=headers)
        self.assertEqual(denied.status_code, 404)
        for key in ("organization_id", "user_id", "project_id", "binding_id", "remote_id"):
            headers["x-" + key.replace("_", "-")] = self.gateway.load(job.request_id)[key]
        self.assertEqual(calls, self.cli.calls)
        retired = {**op, "budget_limit": None}
        denied = await self.client.post(base + "/recover", json=retired, headers=self.headers())
        self.assertEqual(denied.status_code, 404)
        unsupported = await self.client.post(base + "/recover", json=retired, headers=headers)
        self.assertEqual(unsupported.status_code, 422)
        self.assertEqual(unsupported.json()["error"], "unsupported_parameter")
        self.assertEqual(unsupported.json()["field"], "budget_limit")
        self.assertEqual(calls, self.cli.calls)
        # First user attempt fails. A retry of that same HTTP request has no side effects.
        for _ in range(2):
            r = await self.client.post(base + "/recover", json=op, headers=headers)
            self.assertEqual(r.json()["stage"], "collection_failed")
        self.assertEqual(len(self.gateway.load(job.request_id)["recoveries"]), 1)
        self.gateway.media = SimpleNamespace(
            path=lambda identity: Path(self.temp.name) / "missing.mp4",
            collect=lambda *args: {"integrity": "passed", "validation": "passed"})
        op["operation_id"] = "a" * 32
        before = len(self.cli.calls)
        for _ in range(2):
            r = await self.client.post(base + "/recover", json=op, headers=headers)
            self.assertEqual(r.json()["status"], "completed")
        generated = [c for c in self.cli.calls[before:] if c[0] == "generate"]
        self.assertEqual(generated, [["generate", "get", failed["remote_id"]]])
        self.assertEqual(sum(c[:2] == ["generate", "create"] for c in self.cli.calls), 1)

    async def test_draining_rejects_new_jobs_and_preserves_cost_and_original_status(self):
        first = request()
        response = await self.client.post('/v1/jobs', json=first.model_dump(), headers=self.headers())
        self.assertEqual(response.status_code, 200)
        self.gateway.accepting = False
        before = list(self.cli.calls)
        rejected = await self.client.post('/v1/jobs', json=request(2).model_dump(), headers=self.headers())
        self.assertEqual(rejected.status_code, 503)
        self.assertFalse(rejected.json()['accepted'])
        self.assertEqual(self.cli.calls, before)
        status = await self.client.get('/v1/jobs/' + first.request_id, headers=self.headers())
        self.assertEqual(status.status_code, 200)
        quote = await self.client.post('/v1/cost', json=first.generation.model_dump(), headers=self.headers())
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(sum(c[:2] == ['generate', 'create'] for c in self.cli.calls), 1)

    async def test_unauthenticated_and_duplicate_credentials_rejected(self):
        for headers in ({}, {"Authorization": "Bearer wrong"},
                        [("Authorization", "Bearer " + self.token), ("Authorization", "Bearer " + self.token)]):
            response = await self.client.post("/v1/jobs", json=request().model_dump(), headers=headers)
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.cli.calls, [])

    async def test_malformed_and_duplicate_json_never_submit(self):
        for data in ('{"model":"x","model":"y"}', 'not json'):
            response = await self.client.post("/v1/cost", content=data, headers=self.headers())
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.cli.calls, [])

    async def test_provider_error_does_not_expose_raw_output(self):
        with patch.object(self.cli, "run", side_effect=ProviderError("provider_call_failed")):
            response = await self.client.get("/v1/account", headers=self.headers())
        self.assertEqual(response.json(), {"error": "provider_call_failed"})
        self.assertEqual(response.status_code, 503)

    async def test_idempotent_api_round_trip_returns_no_prompt_or_member_identity(self):
        response = await self.client.post("/v1/jobs", json=request().model_dump(), headers=self.headers())
        self.assertEqual(response.status_code, 200)
        value = response.json()
        for key in ("generation", "user_id", "organization_id", "project_id", "credentials"):
            self.assertNotIn(key, value)
        second = await self.client.post("/v1/jobs", json=request().model_dump(), headers=self.headers())
        self.assertEqual(second.json(), value)
        count = sum(c[:2] == ["generate", "create"] for c in self.cli.calls)
        self.assertEqual(count, 1)


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.calls = []
        def fetch(request):
            self.calls.append(request)
            return httpx.Response(200, content=b"synthetic-mp4", headers={"content-type": "video/mp4"})
        self.client = httpx.Client(transport=httpx.MockTransport(fetch))
        self.media = Media(Path(self.temp.name), client=self.client, hosts={"media.example.invalid"})

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def test_arbitrary_and_internal_urls_are_rejected_without_http(self):
        for url in ("http://media.example.invalid/x", "https://other.invalid/x", "https://user:pass@media.example.invalid/x",
                    "https://127.0.0.1/x", "https://media.example.invalid:8443/x"):
            with self.assertRaises(ProviderError):
                self.media.validate_url(url)
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("10.0.0.1", 443))]):
            with self.assertRaises(ProviderError):
                self.media.validate_url("https://media.example.invalid/x")
        self.assertEqual(self.calls, [])

    def test_result_collection_reuses_verified_file_and_detects_tampering(self):
        identity = request().request_id
        with patch.object(self.media, "validate_url"), patch.object(self.media, "probe", return_value={"width": 1280}):
            one = self.media.collect(identity, "https://media.example.invalid/x", {})
            two = self.media.collect(identity, "https://media.example.invalid/x", {})
            self.assertEqual(one, two)
            self.assertEqual(len(self.calls), 1)
            self.media.path(identity).write_bytes(b"tampered")
            with self.assertRaisesRegex(ProviderError, "media_integrity_failed"):
                self.media.collect(identity, "https://media.example.invalid/x", {})
        self.assertEqual(len(self.calls), 1)

    def test_metadata_interruption_preserves_complete_stream(self):
        identity = request().request_id
        with patch.object(self.media, "validate_url"), patch(
                "higgsfield_gateway.media.atomic_json", side_effect=OSError):
            with self.assertRaises(ProviderError):
                self.media.collect(identity, "https://media.example.invalid/x", {})
        with patch.object(self.media, "probe", return_value={"width": 1280}):
            result = self.media.collect(identity, None, {})
        self.assertEqual(result["integrity"], "passed")
        self.assertEqual(len(self.calls), 1)

    def test_path_traversal_is_rejected(self):
        with self.assertRaisesRegex(ProviderError, "invalid_job_id"):
            self.media.path("../credentials")

    def test_grok_encoder_alignment_retains_strict_ratio_boundary(self):
        generation = {"model": "grok_video_v15_lite", "duration_seconds": 2,
                      "resolution": "480p", "aspect_ratio": "16:9"}
        def probe(width, model="grok_video_v15_lite"):
            data = {"streams": [{"codec_type": "video", "codec_name": "h264", "width": width,
                     "height": 480, "avg_frame_rate": "24/1"}], "format": {"duration": "2.042"}}
            with patch("subprocess.run", return_value=SimpleNamespace(stdout=json.dumps(data))):
                return Media.probe(Path("synthetic.mp4"), {**generation, "model": model})
        self.assertEqual(probe(848)["width"], 848)
        self.assertEqual(probe(854)["width"], 854)
        for width, model in [(832, "grok_video_v15_lite"), (848, "seedance_2_5"), (847, "grok_video_v15_lite")]:
            with self.assertRaisesRegex(ProviderError, "media_contract_mismatch"):
                probe(width, model)


if __name__ == "__main__":
    unittest.main()
