"""Local browser API authority and request validation, without a game."""

import re
import tempfile
import unittest
import uuid
from importlib.util import find_spec
from pathlib import Path

from f1_telemetry.app_runtime import RecordingRuntime
from tests.test_app_runtime import free_port


@unittest.skipUnless(find_spec("flask"), "requires optional library extra")
class LocalAppTests(unittest.TestCase):
    def setUp(self):
        from f1_telemetry.local_app import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.runtime = RecordingRuntime(self.root, udp_port=free_port())
        self.addCleanup(self.runtime.close)
        self.app = create_app(self.runtime)
        self.client = self.app.test_client()
        page = self.client.get("/")
        self.token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.token}

    def test_root_has_working_local_assets_and_library_api_stays_available(self):
        page = self.client.get("/")
        self.assertIn("Check connection", page.text)
        self.assertIn("script-src 'self'", page.headers["Content-Security-Policy"])
        asset = self.client.get("/library_assets/record.js")
        self.assertEqual(asset.status_code, 200)
        asset.close()
        self.assertEqual(self.client.get("/sessions").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/sessions").status_code, 200)
        # Full-app pages run same-origin status polling; route policies are in test_app_shell.
        sessions_policy = self.client.get("/sessions").headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", sessions_policy)
        self.assertNotIn("unsafe-inline", sessions_policy)

    def test_every_mutation_requires_exact_origin_and_instance_token(self):
        for path in ("/api/app/v1/probe", "/api/app/v1/record", f"/api/app/v1/jobs/{uuid.uuid4().hex}/stop"):
            for headers in ({}, {"Origin": "http://localhost"}, {"Origin": "null", "X-CSRF-Token": self.token},
                            {"Origin": "http://evil.invalid", "X-CSRF-Token": self.token},
                            {"Origin": "http://127.0.0.1", "X-CSRF-Token": self.token},
                            {"Origin": "http://localhost", "X-CSRF-Token": "wrong"},
                            {"Origin": "http://localhost", "X-CSRF-Token": "é"}):
                with self.subTest(path=path, headers=headers):
                    result = self.client.post(path, headers=headers, json={})
                    self.assertEqual(result.status_code, 403)
                    self.assertNotIn("Access-Control-Allow-Origin", result.headers)
        self.assertIsNone(self.runtime.status())

    def test_foreign_host_cannot_read_token_or_start_work(self):
        for path in ("/", "/api/app/v1/status", "/api/app/v1/record"):
            result = self.client.get(path, headers={"Host": "evil.invalid"})
            self.assertEqual(result.status_code, 400)
            self.assertNotIn(self.token, result.text)

    def test_malformed_unknown_duplicate_and_path_fields_do_not_start_work(self):
        values = ('[]', '{', '{"request_id":null}', '{"request_id":true}',
                  '{"request_id":"../capture"}', '{"request_id":"' + uuid.uuid4().hex + '","path":"/tmp/arbitrary"}',
                  '{"request_id":"' + uuid.uuid4().hex + '","request_id":"' + uuid.uuid4().hex + '"}')
        for raw in values:
            result = self.client.post("/api/app/v1/record", headers=self.headers, data=raw, content_type="application/json")
            self.assertEqual(result.status_code, 400, raw)
        self.assertEqual(self.client.post("/api/app/v1/record", headers=self.headers, data="x").status_code, 415)
        result = self.client.post("/api/app/v1/record", headers=self.headers, data="x" * 2048, content_type="application/json")
        self.assertEqual(result.status_code, 413)
        self.assertIsNone(self.runtime.status())

    def test_repeated_start_stop_and_refresh_share_persisted_job(self):
        request_id = uuid.uuid4().hex
        result = self.client.post("/api/app/v1/record", headers=self.headers, json={"request_id": request_id})
        self.assertEqual(result.status_code, 202)
        job = result.json["data"]["job"]
        repeated = self.client.post("/api/app/v1/record", headers=self.headers, json={"request_id": request_id})
        self.assertEqual(repeated.json["data"]["job"]["id"], job["id"])
        competing = self.client.post("/api/app/v1/probe", headers=self.headers, json={"request_id": uuid.uuid4().hex})
        self.assertEqual(competing.status_code, 409)
        self.assertEqual(self.client.get("/api/app/v1/status").json["data"]["job"]["id"], job["id"])
        for _ in range(2):
            self.assertIn(self.client.post(f'/api/app/v1/jobs/{job["id"]}/stop', headers=self.headers, json={}).status_code, (200, 202))
        self.runtime.close()
        self.assertEqual(self.client.get(f'/api/app/v1/jobs/{job["id"]}').json["data"]["job"]["state"], "cancelled")
