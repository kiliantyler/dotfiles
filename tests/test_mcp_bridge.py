"""Tests for the Bun-based ~/.local/bin/mcp-bridge stdio bridge and Secret Drop header helper."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import select
import subprocess
import tempfile
import threading
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "dotfiles"
TEMPLATE = SOURCE / "private_dot_local/bin/executable_mcp-bridge.tmpl"
READ_DEADLINE_SECONDS = 10.0


def render_bridge(destination: Path) -> Path:
    rendered = subprocess.run(
        ["chezmoi", "execute-template"],
        input=TEMPLATE.read_text(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    target = destination / "mcp-bridge"
    target.write_text(rendered)
    target.chmod(0o755)
    return target


def read_line_with_deadline(stream, deadline_seconds: float = READ_DEADLINE_SECONDS) -> str:
    """Bound every subprocess pipe read so a stalled child fails at the read boundary."""
    fd = stream.fileno()
    deadline = time.monotonic() + deadline_seconds
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for line from subprocess after {deadline_seconds}s")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            continue
        chunk = os.read(fd, 1)
        if not chunk:
            return buf.decode("utf-8")
        buf.extend(chunk)
        if chunk == b"\n":
            return buf.decode("utf-8")


class McpBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._bin_dir = tempfile.TemporaryDirectory()
        cls.bridge = render_bridge(Path(cls._bin_dir.name))

    @classmethod
    def tearDownClass(cls):
        cls._bin_dir.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.secret_root = self.home / ".local/share/secret-drop"
        self.secrets_dir = self.secret_root / "secrets"
        self.secret_root.mkdir(parents=True, mode=0o700)
        self.secret_root.chmod(0o700)
        self.secrets_dir.mkdir(mode=0o700)
        self.secrets_dir.chmod(0o700)

    def write_secret(self, address: str, value: str, mode: int = 0o600) -> Path:
        path = self.secrets_dir / f"{address}.secret"
        path.write_text(value)
        path.chmod(mode)
        return path

    def clean_env(self) -> dict[str, str]:
        # Minimal PATH proves mcp-bridge does not rely on mise shims or shell PATH setup.
        return {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}

    def start_server(self, handler_cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}/mcp"

    def test_template_renders_direct_bun_shebang(self):
        text = self.bridge.read_text()
        shebang = text.splitlines()[0]
        self.assertTrue(shebang.startswith("#!/"))
        self.assertTrue(shebang.endswith("/.local/share/mise/installs/bun/latest/bin/bun"))
        for forbidden in ("mcp-remote", "npx", "mise/shims", "secret_drop.py"):
            self.assertNotIn(forbidden, text)

    def test_headers_mode_reads_private_secret_and_supports_fields_and_options(self):
        self.write_secret("kanvil-api-key", "kv_secret_123")
        self.write_secret("service.token", "field_val_456")

        res = subprocess.run(
            [str(self.bridge), "headers", "--name", "kanvil-api-key"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(res.stdout), {"Authorization": "Bearer kv_secret_123"})

        res_field = subprocess.run(
            [str(self.bridge), "headers", "--name=service.token", "--header=X-Api-Key", "--prefix="],
            env=self.clean_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(res_field.stdout), {"X-Api-Key": "field_val_456"})

        res_missing = subprocess.run(
            [str(self.bridge), "headers", "--name", "does-not-exist"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(res_missing.stdout), {})

    def test_secret_safety_checks_reject_unsafe_storage_and_never_leak_secret(self):
        leaked_sentinel = "super-sensitive-token-xyz"

        # Invalid names
        for bad_name in ("../escape", "UPPERCASE", "a.b.c", "bad/name"):
            with self.subTest(bad_name=bad_name):
                res = subprocess.run(
                    [str(self.bridge), "headers", "--name", bad_name],
                    env=self.clean_env(),
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(res.returncode, 0)

        # Wrong file permissions (0644)
        self.write_secret("world-readable", leaked_sentinel, mode=0o644)
        res = subprocess.run(
            [str(self.bridge), "headers", "--name", "world-readable"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn(leaked_sentinel, res.stdout + res.stderr)

        # Symlink secret file
        target = self.home / "outside.txt"
        target.write_text(leaked_sentinel)
        target.chmod(0o600)
        link = self.secrets_dir / "linked.secret"
        link.symlink_to(target)
        res = subprocess.run(
            [str(self.bridge), "headers", "--name", "linked"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn(leaked_sentinel, res.stdout + res.stderr)

        # Multi-line secret
        self.write_secret("multiline", f"{leaked_sentinel}\nsecond-line")
        res = subprocess.run(
            [str(self.bridge), "headers", "--name", "multiline"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn(leaked_sentinel, res.stdout + res.stderr)

        # Group-readable secrets directory
        self.write_secret("good-key", leaked_sentinel)
        self.secrets_dir.chmod(0o755)
        try:
            res = subprocess.run(
                [str(self.bridge), "headers", "--name", "good-key"],
                env=self.clean_env(),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn(leaked_sentinel, res.stdout + res.stderr)
        finally:
            self.secrets_dir.chmod(0o700)

        # Bridge mode fails cleanly on missing secret
        res = subprocess.run(
            [str(self.bridge), "missing-key", "https://example.invalid/mcp"],
            env=self.clean_env(),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_bridge_streamable_http_session_sse_json_notifications_and_shutdown(self):
        self.write_secret("test-token", "tok_live_987")
        seen = []
        delete_done = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen.append(("POST", self.path, dict(self.headers.items()), body))
                method = body.get("method")
                if method == "initialize":
                    # Multi-line data: event plus SSE comment to test full SSE framing.
                    pretty = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "fake-mcp", "version": "1.0"},
                            },
                        },
                        indent=2,
                    )
                    sse = ": keepalive\nevent: message\n" + "".join(
                        f"data: {line}\n" for line in pretty.splitlines()
                    ) + "\n"
                    payload = sse.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Mcp-Session-Id", "sess-abc-123")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif method == "tools/list":
                    payload = json.dumps(
                        {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "ping"}]}}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_DELETE(self):
                seen.append(("DELETE", self.path, dict(self.headers.items()), None))
                self.send_response(204)
                self.end_headers()
                delete_done.set()

        _, url = self.start_server(Handler)
        proc = subprocess.Popen(
            [str(self.bridge), "test-token", url],
            env=self.clean_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.kill)

        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n").encode()
        )
        proc.stdin.flush()
        init_resp = json.loads(read_line_with_deadline(proc.stdout))
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "fake-mcp")

        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode()
        )
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n").encode()
        )
        proc.stdin.flush()

        tools_resp = json.loads(read_line_with_deadline(proc.stdout))
        self.assertEqual(tools_resp["id"], 2)
        self.assertEqual(tools_resp["result"]["tools"], [{"name": "ping"}])

        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=READ_DEADLINE_SECONDS), 0)
        self.assertTrue(delete_done.wait(timeout=READ_DEADLINE_SECONDS))

        # Verify headers on every request, including session & protocol propagation.
        self.assertEqual([entry[0] for entry in seen], ["POST", "POST", "POST", "DELETE"])
        for _, _, hdrs, _ in seen:
            lowered = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(lowered["authorization"], "Bearer tok_live_987")
            self.assertEqual(lowered["x-kanvil-agent"], "antigravity")
        tools_hdrs = {k.lower(): v for k, v in seen[2][2].items()}
        self.assertEqual(tools_hdrs["mcp-session-id"], "sess-abc-123")
        self.assertEqual(tools_hdrs["mcp-protocol-version"], "2025-03-26")
        delete_hdrs = {k.lower(): v for k, v in seen[3][2].items()}
        self.assertEqual(delete_hdrs["mcp-session-id"], "sess-abc-123")

    def test_bridge_handles_pipelined_init_http_errors_and_redirects(self):
        self.write_secret("edge-token", "tok_edge_secret")
        seen_headers = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                method = body.get("method")
                if self.path == "/mcp" and method == "same_origin_redirect":
                    self.send_response(307)
                    self.send_header("Location", "/mcp-v2")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "cross_origin_redirect":
                    self.send_response(302)
                    self.send_header("Location", "https://attacker.example/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    payload = json.dumps(
                        {"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2025-03-26"}}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", "pipelined-sess")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                seen_headers[method] = {k.lower(): v for k, v in self.headers.items()}
                if method == "after_init" or (self.path == "/mcp-v2" and method == "same_origin_redirect"):
                    payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif method == "server_500":
                    msg = b"upstream exploded"
                    self.send_response(500)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                elif method == "jsonrpc_400":
                    payload = json.dumps(
                        {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32602, "message": "Bad params"}}
                    ).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def do_DELETE(self):
                self.send_response(204)
                self.end_headers()

        _, url = self.start_server(Handler)
        stdin_lines = [
            "not-json-at-all",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "after_init", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "server_500", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "jsonrpc_400", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "same_origin_redirect", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "cross_origin_redirect", "params": {}}),
        ]
        res = subprocess.run(
            [str(self.bridge), "edge-token", url],
            env=self.clean_env(),
            input="\n".join(stdin_lines) + "\n",
            capture_output=True,
            text=True,
            timeout=READ_DEADLINE_SECONDS,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertNotIn("tok_edge_secret", res.stdout + res.stderr)

        responses = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        by_id = {msg["id"]: msg for msg in responses}
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(by_id[2]["result"], {"ok": True})
        self.assertEqual(seen_headers["after_init"]["mcp-session-id"], "pipelined-sess")
        self.assertEqual(by_id[3]["error"]["code"], -32000)
        self.assertIn("500", by_id[3]["error"]["message"])
        self.assertEqual(by_id[4]["error"], {"code": -32602, "message": "Bad params"})
        self.assertEqual(by_id[5]["result"], {"ok": True})
        self.assertEqual(by_id[6]["error"]["code"], -32000)
        self.assertIn("cross-origin", by_id[6]["error"]["message"].lower())


if __name__ == "__main__":
    unittest.main()
