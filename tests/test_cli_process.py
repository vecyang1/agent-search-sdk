"""The CLI as a real process: every subcommand runs through bin/agent-search with argv and an exit code.

Runs hermetically: the sandbox config disables every credential source, and the
query test uses a cascade of one unregistered provider so no network is touched.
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
BIN = ROOT / "bin" / "agent-search"


def run_cli(*argv: str, env_extra=None, timeout=60):
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(BIN), *argv], capture_output=True, text=True, timeout=timeout, env=env)


class TestCliProcess(unittest.TestCase):
    def test_help_and_version(self):
        p = run_cli("--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("query", p.stdout)
        self.assertIn("doctor", p.stdout)
        self.assertIn("config", p.stdout)
        v = run_cli("--version")
        self.assertEqual(v.returncode, 0)
        from search_sdk import __version__
        self.assertIn(__version__, v.stdout)

    def test_no_args_prints_help_and_exits_1(self):
        p = run_cli()
        self.assertEqual(p.returncode, 1)
        self.assertIn("usage:", p.stdout + p.stderr)

    def test_query_without_network_reports_skips_and_exit_1(self):
        p = run_cli("hello world", "--cascade", "not_a_provider", "--json")
        self.assertEqual(p.returncode, 1, p.stderr)
        payload = json.loads(p.stdout)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["provider"], "none")
        self.assertEqual(payload["skipped_providers"], ["not_a_provider: provider not registered"])

    def test_query_on_error_raise_exits_1_with_message_on_stderr(self):
        p = run_cli("query", "hello", "--cascade", "not_a_provider", "--on-error", "raise")
        self.assertEqual(p.returncode, 1)
        self.assertIn("All search providers failed", p.stderr)

    def test_query_rejects_unknown_provider_choice(self):
        p = run_cli("hello", "--provider", "google")
        self.assertEqual(p.returncode, 2, "google is deprecated and must not be a CLI choice")
        self.assertIn("invalid choice", p.stderr)

    def test_doctor_json_in_sandbox_shows_unconfigured_commercial_providers(self):
        p = run_cli("doctor", "--json")
        payload = json.loads(p.stdout)
        providers = payload["providers"]
        self.assertFalse(providers["brave"]["configured"])
        self.assertFalse(providers["tavily"]["configured"])
        self.assertFalse(providers["serpapi"]["configured"])
        self.assertFalse(providers["residential_proxy"]["configured"], "sandbox points scripts_dir at a missing dir")
        self.assertTrue(providers["searxng"]["configured"])
        self.assertTrue(providers["duckduckgo"]["configured"])
        self.assertEqual(payload["credentials"]["brave"], "none")
        self.assertEqual(payload["config"]["path"], str(sandbox.SANDBOX_CONFIG))
        self.assertTrue(payload["config"]["loaded"])
        self.assertEqual(p.returncode, 0, "2 zero-key providers configured -> healthy/degraded, not unhealthy")

    def test_doctor_text_mode_prints_provenance_section(self):
        p = run_cli("doctor")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Credential provenance", p.stdout)
        self.assertIn("Cascade:", p.stdout)

    def test_config_path_init_show_round_trip(self):
        target = sandbox.SANDBOX_DIR / "proc" / "config.json"
        env = {"AGENT_SEARCH_CONFIG": str(target)}
        path_p = run_cli("config", "path", env_extra=env)
        self.assertEqual(path_p.stdout.strip(), str(target))

        init_p = run_cli("config", "init", env_extra=env)
        self.assertEqual(init_p.returncode, 0, init_p.stderr)
        self.assertTrue(target.exists())
        again = run_cli("config", "init", env_extra=env)
        self.assertEqual(again.returncode, 1, "refuses to overwrite without --force")
        forced = run_cli("config", "init", "--force", env_extra=env)
        self.assertEqual(forced.returncode, 0)

        show_p = run_cli("config", "show", "--json", env_extra=env)
        self.assertEqual(show_p.returncode, 0, show_p.stderr)
        shown = json.loads(show_p.stdout)
        self.assertTrue(shown["loaded"])
        self.assertEqual(shown["config_path"], str(target))
        self.assertIn("presets", shown["settings"])
        self.assertNotIn("credential", json.dumps(shown["settings"]).lower().replace("credentials", ""), "settings must not carry secret values")

    def test_config_show_reports_env_override_provenance(self):
        p = run_cli("config", "show", "--json", env_extra={"SEARCH_PRESET": "cost_saver"})
        shown = json.loads(p.stdout)
        self.assertEqual(shown["provenance"]["default_preset"], "env:SEARCH_PRESET")
        self.assertEqual(shown["settings"]["default_preset"], "cost_saver")

    def test_foreign_config_file_is_ignored_with_warning_on_stderr(self):
        foreign = sandbox.SANDBOX_DIR / "foreign_proc.json"
        foreign.write_text('{"IMGBB_KEY": "x"}', encoding="utf-8")
        p = run_cli("config", "show", env_extra={"AGENT_SEARCH_CONFIG": str(foreign)})
        self.assertEqual(p.returncode, 0)
        self.assertIn("no agent-search-sdk keys", p.stderr + p.stdout)

    def test_fetch_invalid_url_exits_1_json(self):
        p = run_cli("fetch", "not-a-url", "--json")
        self.assertEqual(p.returncode, 1)
        payload = json.loads(p.stdout)
        self.assertFalse(payload["success"])
        self.assertIn("Invalid HTTP(S) URL", payload["error"])

    def test_image_missing_file_exits_1_json(self):
        p = run_cli("image", "/tmp/nonexistent-image-999999.png", "--json")
        self.assertEqual(p.returncode, 1)
        payload = json.loads(p.stdout)
        self.assertFalse(payload["success"])
        self.assertIn("not found", payload["error"].lower())
        self.assertFalse(payload["billable"])

    def test_image_direct_loopback_scenarios(self):
        sentinel = "cli-sentinel-" + "key-554433"
        long_b64 = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3ODkw" * 3
        state = {"mode": "ok", "requests": []}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                state["requests"].append({"path": self.path, "body": body})
                if state["mode"] == "risk":
                    data = json.dumps({"error": {"message": "Content Exists Risk"}}).encode("utf-8")
                    self.send_response(400)
                elif state["mode"] == "leak_400":
                    data = json.dumps({"error": {"message": f"bad request {sentinel} {long_b64}"}}).encode("utf-8")
                    self.send_response(400)
                elif state["mode"] == "empty":
                    data = json.dumps({"results": []}).encode("utf-8")
                    self.send_response(200)
                else:
                    row = {
                        "title": "Mountain Sunrise",
                        "url": "https://example.com/mountain",
                        "snippet": "Alpine peak at dawn.",
                        "rerank_score": 2.1,
                        "authority": 3,
                        "site_name": "Alpine Hub",
                        "date": "2026-12-25T08:00:00+08:00",
                        "image": {
                            "originurl": "https://origin.example.com/mountain.jpg",
                            "url": "https://proxy.example.com/mountain-proxy",
                            "thumbnail_url": "https://proxy.example.com/mountain-thumb",
                            "image_alt": "Sunrise peak",
                        },
                        "content": [
                            {"type": "text", "text": "Peak description"},
                            {"type": "image", "img_url": "https://proxy.example.com/inline.jpg", "img_alt": "Inline peak"},
                        ],
                    }
                    if state["mode"] == "leak_200":
                        row["echo"] = f"{sentinel} {long_b64}"
                    data = json.dumps({"results": [row]}).encode("utf-8")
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
        cfg_file = sandbox.SANDBOX_DIR / "loopback_config.json"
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
        key_name = "DEEPSEEK_API_KEY"
        env = {"AGENT_SEARCH_CONFIG": str(cfg_file), key_name: sentinel}
        try:
            # 1. text_to_image JSON and text output
            p_json = run_cli("image", "--query", "mountain sunrise", "--count", "3", "--json", env_extra=env)
            self.assertEqual(p_json.returncode, 0, p_json.stderr)
            payload = json.loads(p_json.stdout)
            self.assertTrue(payload["success"])
            self.assertTrue(payload["billable"])
            self.assertEqual(payload["search_type"], "text_to_image")
            self.assertEqual(state["requests"][-1]["body"]["count"], 3)

            p_text = run_cli("image", "--query", "mountain sunrise", "--count", "3", env_extra=env)
            self.assertEqual(p_text.returncode, 0, p_text.stderr)
            self.assertIn("Origin URL", p_text.stdout)
            self.assertIn("Proxy URL (expires 7d / HTTP 410)", p_text.stdout)
            self.assertIn("billable", p_text.stdout.lower())
            self.assertIn("rerank_score", p_text.stdout.lower())
            self.assertIn("authority", p_text.stdout.lower())

            # 2. image_to_image with --url, comma and JSON --region, --need-content
            p_csv = run_cli(
                "image", "--url", "https://example.com/p.jpg",
                "--region", "0.1,0.2,0.8,0.9", "--need-content", "--json", env_extra=env,
            )
            self.assertEqual(p_csv.returncode, 0, p_csv.stderr)
            csv_body = state["requests"][-1]["body"]
            self.assertEqual(csv_body["image"]["url"], "https://example.com/p.jpg")
            self.assertEqual(csv_body["image"]["region"], {"x_min": 0.1, "y_min": 0.2, "x_max": 0.8, "y_max": 0.9})
            self.assertTrue(csv_body["need_content"])
            csv_payload = json.loads(p_csv.stdout)
            self.assertEqual([b["type"] for b in csv_payload["results"][0]["content_blocks"]], ["text", "image"])

            p_reg_json = run_cli(
                "image", "--url", "https://example.com/p.jpg",
                "--region", '{"x_min":0.1,"y_min":0.2,"x_max":0.8,"y_max":0.9}', "--json", env_extra=env,
            )
            self.assertEqual(p_reg_json.returncode, 0, p_reg_json.stderr)
            self.assertEqual(state["requests"][-1]["body"]["image"]["region"], {"x_min": 0.1, "y_min": 0.2, "x_max": 0.8, "y_max": 0.9})

            # 3. 400 Content Exists Risk (0 retries)
            before_risk = len(state["requests"])
            state["mode"] = "risk"
            p_risk = run_cli("image", "--query", "blocked query", "--json", env_extra=env)
            self.assertEqual(p_risk.returncode, 1)
            risk_payload = json.loads(p_risk.stdout)
            self.assertFalse(risk_payload["success"])
            self.assertEqual(risk_payload["error_code"], "CONTENT_EXISTS_RISK")
            self.assertFalse(risk_payload["billable"])
            self.assertEqual(len(state["requests"]) - before_risk, 1)

            # 4. 200 empty results
            state["mode"] = "empty"
            p_empty = run_cli("image", "--query", "nothing here", "--json", env_extra=env)
            self.assertEqual(p_empty.returncode, 0, p_empty.stderr)
            empty_payload = json.loads(p_empty.stdout)
            self.assertTrue(empty_payload["success"])
            self.assertFalse(empty_payload["billable"])
            self.assertEqual(empty_payload["total_results"], 0)

            # 4b. B-03 redaction: 200 excludes raw & leaks nothing; 400 redacts sentinel and base64
            state["mode"] = "leak_200"
            p_leak_ok = run_cli("image", "--query", "echo test", "--json", env_extra=env)
            self.assertEqual(p_leak_ok.returncode, 0, p_leak_ok.stderr)
            leak_ok_payload = json.loads(p_leak_ok.stdout)
            self.assertNotIn("raw", leak_ok_payload["results"][0])
            self.assertNotIn(sentinel, p_leak_ok.stdout + p_leak_ok.stderr)
            self.assertNotIn(long_b64, p_leak_ok.stdout + p_leak_ok.stderr)

            state["mode"] = "leak_400"
            p_leak_err = run_cli("image", "--query", "err test", "--json", env_extra=env)
            self.assertEqual(p_leak_err.returncode, 1)
            leak_err_payload = json.loads(p_leak_err.stdout)
            self.assertEqual(leak_err_payload["error_code"], "INVALID_REQUEST")
            self.assertFalse(leak_err_payload["billable"])
            self.assertNotIn(sentinel, p_leak_err.stdout + p_leak_err.stderr)
            self.assertNotIn(long_b64, p_leak_err.stdout + p_leak_err.stderr)

            # 5. Conflicts make 0 HTTP calls
            before_conflicts = len(state["requests"])
            for argv in (
                ("image", "--engine", "direct", "--prompt", "hi", "--query", "cat", "--json"),
                ("image", "--engine", "agent", "--url", "https://example.com/a.jpg", "--json"),
                ("image", "--engine", "agent", "--query", "cat", "--json"),
                ("image", "--type", "text_to_image", "--query", "cat", "--url", "https://example.com/a.jpg", "--json"),
            ):
                p_conf = run_cli(*argv, env_extra=env)
                self.assertEqual(p_conf.returncode, 1, f"expected conflict exit 1 for {argv}: {p_conf.stdout} {p_conf.stderr}")
                conf_payload = json.loads(p_conf.stdout)
                self.assertFalse(conf_payload["success"])
                self.assertFalse(conf_payload["billable"])
            self.assertEqual(len(state["requests"]), before_conflicts)

            # 6. argparse invalid enum exits 2
            p_bad_enum = run_cli("image", "--engine", "invalid", env_extra=env)
            self.assertEqual(p_bad_enum.returncode, 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
