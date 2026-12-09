import http.client
import json
import subprocess
import sys
from threading import Thread

from app.access import Actor
from app.domain.contracts import DEMOS, PROFILE
from app.http_api import create_server
from tests.support import CatalogCase, VIEWER, nonempty_example

VIEW_TOKEN = "fixture-viewer-is-local-only-001"
EDIT_TOKEN = "fixture-editor-is-local-only-002"
PUBLISH_TOKEN = "fixture-publisher-is-local-only-003"


class HttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: Actor("http-editor", "editor"),
                  PUBLISH_TOKEN: Actor("http-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, extra=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def test_health_is_public_profile_is_protected(self):
        self.assertEqual(self.request("GET", "/healthz")[2]["status"], "ok")
        status, headers, _ = self.request("GET", "/v1/profile")
        self.assertEqual((status, headers["WWW-Authenticate"]), (401, "Bearer"))
        self.assertEqual(self.request("GET", "/v1/profile", VIEW_TOKEN)[2]["title"], PROFILE["title"])

    def test_auth_role_gates_edit_and_audit(self):
        state = {"expected_generation": self.generation, "revision": 1}
        for token in (VIEW_TOKEN, EDIT_TOKEN):
            self.assertEqual(self.request("POST", "/v1/publish", token, state)[0], 403)
            self.assertEqual(self.request("GET", "/v1/audit", token)[0], 403)
        self.assertEqual(self.request("GET", "/v1/audit", PUBLISH_TOKEN)[0], 200)

    def test_live_query_and_structured_validation(self):
        query, expected = nonempty_example()
        status, headers, result = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": query, "observe": True})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(result["items"][0]["id"], expected)
        self.assertEqual(len(result["impression_id"]), 32)
        status, _, body = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": []})
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_invalid_content_type_and_duplicate_url_parameter(self):
        status, _, _ = self.request("POST", "/v1/search", VIEW_TOKEN, {"query": {}}, {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", "/v1/audit?after=1&after=2", PUBLISH_TOKEN)
        self.assertEqual(status, 400)

    def test_completion_pact_and_handover_over_http(self):
        query, expected = nonempty_example()
        _, _, observed = self.request("POST", "/v1/search", VIEW_TOKEN,
                                      {"query": query, "observe": True})
        pending = {"impression_id": observed["impression_id"], "item_id": expected}
        status, _, first = self.request("POST", "/v1/completions/pending", VIEW_TOKEN, pending)
        self.assertEqual(status, 200)
        self.assertEqual(first["state"], "pending")
        # 重试只生效一次：相同请求回放同一约定。
        _, _, replay = self.request("POST", "/v1/completions/pending", VIEW_TOKEN, pending)
        self.assertTrue(replay["replay"])
        decide = {"request_key": first["request_key"], "decision": "completed"}
        status, _, decided = self.request("POST", "/v1/completions/decide", VIEW_TOKEN, decide)
        self.assertEqual((status, decided["recorded"]), (200, True))
        _, _, again = self.request("POST", "/v1/completions/decide", VIEW_TOKEN, decide)
        self.assertFalse(again["recorded"])
        # 发布一个新代次作为“新版”，交班报告默认取当前发布与其父代。
        from app.domain.contracts import POLICY
        sstatus, _, staged = self.request("POST", "/v1/stage", PUBLISH_TOKEN,
                                          {"policy": {**POLICY, "fresh_days": 14}},
                                          {"Idempotency-Key": "http-stage-1"})
        self.assertEqual(sstatus, 200, staged)
        pstatus, _, published = self.request(
            "POST", "/v1/publish", PUBLISH_TOKEN,
            {"revision": staged["revision"], "expected_generation": self.generation},
            {"Idempotency-Key": "http-publish-1"})
        self.assertEqual(pstatus, 200, published)
        new_generation = published["generation"]
        status, _, report = self.request("GET", "/v1/handover", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual((report["old_generation"], report["new_generation"]),
                         (self.generation, new_generation))
        self.assertIn(report["scheduling"]["action"], {"select", "select_either", "hold"})
        # 完成回执归回推荐时的旧代次 self.generation，回话后再查可见变化。
        self.assertEqual(report["old"]["completed"], 1)
        self.assertEqual(report["old"]["pacts"]["completed"], 1)
        status, _, bad = self.request("GET", "/v1/handover?new_generation=1", VIEW_TOKEN)
        self.assertEqual(status, 400)
        self.assertIn("error", bad)

    def test_handover_requires_authentication(self):
        self.assertEqual(self.request("GET", "/v1/handover")[0], 401)


class CliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              input=json.dumps(input_json) if input_json is not None else None,
                              capture_output=True, text=True, timeout=10)

    def test_cli_demo_seeds_and_returns_structured_case_results(self):
        result = self.run_cli("demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["passed"], len(DEMOS))
        self.assertEqual(len(report["examples"]), len(DEMOS))
        self.assertEqual(json.loads(self.run_cli("seed").stdout)["created"], False)

    def test_cli_reads_stdin_and_returns_json_errors(self):
        self.seed()
        query, expected = nonempty_example()
        result = self.run_cli("--role", "viewer", "--actor", VIEWER.name, "search", "-", input_json=query)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["items"][0]["id"], expected)
        denied = self.run_cli("--role", "viewer", "audit")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("error", json.loads(denied.stderr))
