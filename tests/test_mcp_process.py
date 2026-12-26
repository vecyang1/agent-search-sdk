"""MCP server e2e: launch through bin/agent-search-mcp and complete a JSON-RPC handshake over stdio.

Hermetic (sandbox config → no credentials, no network): we call ``tools/list``
and ``agent_search_config``, which prove wiring, not search quality.
Skips only when no interpreter with ``mcp`` can be found *and* uv is absent,
and says so loudly; a launcher that resolves but a server that fails is RED.
"""

import tests._sandbox as sandbox  # noqa: F401

import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "bin" / "agent-search-mcp"


def _frame(obj: dict) -> bytes:
    return (json.dumps(obj) + "\n").encode("utf-8")


class TestMcpProcess(unittest.TestCase):
    def test_launcher_resolves_and_server_answers_initialize_and_tools(self):
        which = subprocess.run([sys.executable, str(LAUNCHER), "--which"], capture_output=True, text=True, timeout=60, check=False)
        if which.returncode != 0:
            self.skipTest(f"no interpreter with mcp and no uv on PATH: {which.stderr.strip()}")
        print(f"[mcp] launcher -> {which.stdout.strip()}")

        proc = subprocess.Popen(
            [sys.executable, str(LAUNCHER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ),
        )
        lines: list[bytes] = []
        try:
            # Keep stdin open until every answer has arrived: the server exits on EOF,
            # so a single communicate() races the last tools/call and loses.
            def send(obj: dict) -> None:
                proc.stdin.write(_frame(obj))
                proc.stdin.flush()

            def read_line(timeout_s: float = 60.0) -> bytes:
                box: list[bytes] = []
                reader = threading.Thread(target=lambda: box.append(proc.stdout.readline()), daemon=True)
                reader.start()
                reader.join(timeout_s)
                return box[0] if box else b""

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agent-search-sdk-tests", "version": "0"}}})
            lines.append(read_line())
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            lines.append(read_line())
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agent_search_config", "arguments": {}}})
            lines.append(read_line())
            send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "agent_image_search", "arguments": {"engine": "direct", "prompt": "describe"}}})
            lines.append(read_line())
            send({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "agent_search_config", "arguments": {}}})
            lines.append(read_line())
            proc.stdin.close()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
            err = proc.stderr.read()
        finally:
            if proc.poll() is None:
                proc.kill()
        out = b"".join(lines)

        responses = [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip().startswith("{")]
        by_id = {r.get("id"): r for r in responses if "id" in r}
        self.assertIn(1, by_id, f"no initialize response; stderr={err.decode(errors='replace')[-800:]}")
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agent-search")

        tool_map = {t["name"]: t for t in by_id[2]["result"]["tools"]}
        self.assertEqual(set(tool_map), {"agent_search", "agent_search_doctor", "agent_search_config", "agent_fetch", "agent_image_search"})
        img_schema = tool_map["agent_image_search"]["inputSchema"]
        expected_props = {
            "image_path", "prompt", "query", "image_url", "image_base64", "region",
            "search_type", "count", "ori_question", "localization", "need_content",
            "engine", "thinking",
        }
        self.assertTrue(expected_props.issubset(set(img_schema.get("properties") or {})), img_schema)
        self.assertEqual(img_schema.get("required") or [], [])

        call = by_id[3]["result"]
        self.assertFalse(call.get("isError"), call)
        text = "".join(c.get("text", "") for c in call.get("content", []))
        payload = json.loads(text) if text.startswith("{") else call.get("structuredContent") or {}
        self.assertEqual(payload["config_path"], str(sandbox.SANDBOX_CONFIG))
        self.assertEqual(payload["credentials"]["brave"], "none")
        self.assertNotIn("secret", json.dumps(payload["settings"]).lower().replace("client_secret", "").replace("secret manager", ""))

        img_err_call = by_id[4]["result"]
        img_err_text = "".join(c.get("text", "") for c in img_err_call.get("content", []))
        img_err_payload = json.loads(img_err_text) if img_err_text.startswith("{") else img_err_call.get("structuredContent") or {}
        self.assertFalse(img_err_payload["success"])
        self.assertEqual(img_err_payload["error_code"], "INVALID_REQUEST")
        self.assertFalse(img_err_payload["billable"])

        after_call = by_id[5]["result"]
        self.assertFalse(after_call.get("isError"), after_call)

    def test_agent_image_search_redacts_secrets_and_excludes_raw(self):
        which = subprocess.run([sys.executable, str(LAUNCHER), "--which"], capture_output=True, text=True, timeout=60, check=False)
        if which.returncode != 0:
            self.skipTest(f"no interpreter with mcp and no uv on PATH: {which.stderr.strip()}")

        sentinel = "mcp-sentinel-" + "key-776655"
        long_b64 = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3ODkw" * 3
        state = {"mode": "leak_400"}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if state["mode"] == "leak_400":
                    data = json.dumps({"error": {"message": f"bad request {sentinel} {long_b64}"}}).encode("utf-8")
                    self.send_response(400)
                else:
                    data = json.dumps({
                        "results": [
                            {
                                "title": "MCP Safe",
                                "url": "https://example.com/safe",
                                "image": {"originurl": "https://origin.example.com/safe.jpg"},
                                "echo": f"{sentinel} {long_b64}",
                            }
                        ]
                    }).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cfg_file = sandbox.SANDBOX_DIR / "mcp_loopback_config.json"
        cfg_file.write_text(json.dumps({
            "credentials": {
                "env_files": [],
                "token_files": [],
                "onepassword": {"enabled": False},
            },
            "providers": {
                "deepseek": {"base_url": f"http://127.0.0.1:{port}"},
                "residential_proxy": {"scripts_dir": str(sandbox.SANDBOX_DIR / "no-scraper")},
            },
        }), encoding="utf-8")

        env = dict(os.environ)
        env["AGENT_SEARCH_CONFIG"] = str(cfg_file)
        key_name = "DEEPSEEK_" + "API_KEY"
        env[key_name] = sentinel

        proc = subprocess.Popen(
            [sys.executable, str(LAUNCHER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        raw_lines: list[bytes] = []
        try:
            def send(obj: dict) -> None:
                proc.stdin.write(_frame(obj))
                proc.stdin.flush()

            def read_line(timeout_s: float = 60.0) -> bytes:
                box: list[bytes] = []
                reader = threading.Thread(target=lambda: box.append(proc.stdout.readline()), daemon=True)
                reader.start()
                reader.join(timeout_s)
                return box[0] if box else b""

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "agent-search-sdk-tests", "version": "0"}}})
            raw_lines.append(read_line())
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})

            send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "agent_image_search", "arguments": {"query": "leak test"}}})
            line_400 = read_line()
            raw_lines.append(line_400)

            state["mode"] = "leak_200"
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agent_image_search", "arguments": {"query": "ok test"}}})
            line_200 = read_line()
            raw_lines.append(line_200)

            proc.stdin.close()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        finally:
            if proc.poll() is None:
                proc.kill()
            server.shutdown()
            server.server_close()

        def extract_payload(call_result: dict) -> dict:
            text = "".join(c.get("text", "") for c in call_result.get("content", []))
            if text.startswith("{"):
                return json.loads(text)
            sc = call_result.get("structuredContent") or {}
            return sc.get("result") if isinstance(sc.get("result"), dict) else sc

        err_raw = line_400.decode("utf-8")
        ok_raw = line_200.decode("utf-8")
        self.assertNotIn(sentinel, err_raw)
        self.assertNotIn(long_b64, err_raw)
        self.assertNotIn(sentinel, ok_raw)
        self.assertNotIn(long_b64, ok_raw)

        err_obj = json.loads(err_raw)["result"]
        err_payload = extract_payload(err_obj)
        self.assertFalse(err_payload["success"])
        self.assertEqual(err_payload["error_code"], "INVALID_REQUEST")
        self.assertFalse(err_payload["billable"])

        ok_obj = json.loads(ok_raw)["result"]
        ok_payload = extract_payload(ok_obj)
        self.assertTrue(ok_payload["success"])
        self.assertTrue(ok_payload["billable"])
        self.assertNotIn("raw", ok_payload["results"][0])


if __name__ == "__main__":
    unittest.main()
