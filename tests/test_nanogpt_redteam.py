from __future__ import annotations

import http.client
import http.server
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts import antigravity_guard, nanogpt_redteam as nr, orchestrator_guard

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "nanogpt_redteam.py"


class TargetUrlValidatorTests(unittest.TestCase):
    def test_allows_loopback_and_explicit_private_cidr(self):
        parsed_v4 = nr.assert_allowed_target_url("http://127.0.0.1:3000/api")
        self.assertEqual(parsed_v4.hostname, "127.0.0.1")

        parsed_v6 = nr.assert_allowed_target_url("http://[::1]:8080/health")
        self.assertEqual(parsed_v6.hostname, "::1")

        parsed_mapped = nr.assert_allowed_target_url("http://[::ffff:127.0.0.1]:8000/")
        self.assertEqual(parsed_mapped.port, 8000)

        parsed_docker = nr.assert_allowed_target_url(
            "http://172.28.0.12:5000/",
            allowed_cidrs=["172.28.0.0/16"],
            allowed_ports={5000},
        )
        self.assertEqual(parsed_docker.hostname, "172.28.0.12")

        parsed_localhost = nr.assert_allowed_target_url(
            "http://localhost:3000/",
            allowed_ports={3000},
            resolver=lambda _h: ["127.0.0.1", "::1"],
        )
        self.assertEqual(parsed_localhost.hostname, "localhost")

    def test_blocks_public_domains_and_cloud_metadata(self):
        fake_public = lambda _h: ["93.184.216.34"]
        for bad_url in (
            "https://example.com/",
            "https://api.stripe.com/v1/charges",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fd00:ec2::254]/latest/meta-data/",
            "http://[::ffff:169.254.169.254]/",
            "http://[::ffff:93.184.216.34]/",
            "http://[fe80::1]/",
            "http://0.0.0.0:8000/",
            "http://[::]:8000/",
            "http://user:pass@127.0.0.1:8000/",
            "file:///etc/passwd",
            "ftp://127.0.0.1/",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(nr.TargetUrlBlockedError):
                    nr.assert_allowed_target_url(bad_url, resolver=fake_public)

    def test_blocks_obfuscated_ip_literals_before_dns(self):
        resolver_called = False

        def fail_if_called(_host: str) -> list[str]:
            nonlocal resolver_called
            resolver_called = True
            return ["127.0.0.1"]

        for obfuscated in (
            "http://2130706433/",
            "http://0x7f000001/",
            "http://0177.0.0.1/",
            "http://0x7f.0.0.1/",
            "http://127.1/",
            "http://127.0.1/",
            "http://127.0.0.01/",
            "http://127.0.0.1./",
        ):
            with self.subTest(url=obfuscated):
                resolver_called = False
                with self.assertRaises(nr.TargetUrlBlockedError):
                    nr.assert_allowed_target_url(obfuscated, resolver=fail_if_called)
                self.assertFalse(resolver_called, f"Resolver must not run for obfuscated literal {obfuscated}")

    def test_blocks_dns_rebinding_and_resolver_failures(self):
        # Dual-record response containing one loopback and one public IP must fail closed
        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.assert_allowed_target_url(
                "http://rebind.localtest:8080/",
                resolver=lambda _h: ["127.0.0.1", "8.8.8.8"],
            )

        # Empty resolver result fails closed
        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.assert_allowed_target_url("http://empty.localtest/", resolver=lambda _h: [])

        # OSError from resolver fails closed
        def boom(_h: str) -> list[str]:
            raise OSError("NXDOMAIN")

        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.assert_allowed_target_url("http://nxdomain.localtest/", resolver=boom)

    def test_blocks_unallowed_ports_and_invalid_cidrs(self):
        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.assert_allowed_target_url("http://127.0.0.1:8080/", allowed_ports={3000, 3001})

        for bad_cidr in (
            "8.8.8.0/24",
            "0.0.0.0/0",
            "169.254.0.0/16",
            "fe80::/10",
            "fd00:ec2::254/128",
            "fd00::/8",  # overlaps fd00:ec2::254/128
            "not-a-cidr",
        ):
            with self.subTest(cidr=bad_cidr):
                with self.assertRaises(nr.TargetUrlBlockedError):
                    nr.assert_allowed_target_url("http://127.0.0.1:3000/", allowed_cidrs=[bad_cidr])

    def test_validate_redirect_location_blocks_external_and_allows_local(self):
        ok = nr.validate_redirect_location(
            "http://127.0.0.1:3000/login",
            "/dashboard",
            allowed_ports={3000},
        )
        self.assertEqual(ok.path, "/dashboard")

        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.validate_redirect_location(
                "http://127.0.0.1:3000/login",
                "https://evil.example/exfil",
                resolver=lambda _h: ["93.184.216.34"],
            )

        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.validate_redirect_location(
                "http://127.0.0.1:3000/login",
                "http://169.254.169.254/latest/meta-data/",
            )


class NanoGptClientZdrTests(unittest.TestCase):
    def test_zdr_fail_closed_no_fallback_across_statuses(self):
        fake_key = "sk-live-secret-999999"
        for status in (400, 403, 503):
            with self.subTest(status=status):
                calls = 0

                def fake_transport(url, headers, payload, timeout):
                    nonlocal calls
                    calls += 1
                    self.assertTrue(url.endswith("/chat/completions"))
                    self.assertEqual(headers.get("X-NanoGPT-ZDR"), "required")
                    self.assertEqual(payload.get("provider"), {"zdr": True})
                    return (
                        status,
                        {},
                        json.dumps({
                            "error": {
                                "code": "zdr_provider_required",
                                "message": f"No ZDR route for key {fake_key}",
                            }
                        }),
                    )

                client = nr.NanoGptClient(fake_key, transport=fake_transport)
                with self.assertRaises(nr.ZdrRequiredError) as ctx:
                    client.chat_completion(
                        model=nr.PLANNER_MODEL,
                        messages=[{"role": "user", "content": "plan"}],
                    )
                self.assertEqual(calls, 1)
                self.assertNotIn(fake_key, str(ctx.exception))

    def test_api_key_redacted_in_errors(self):
        fake_key = "sk-nanogpt-unique-secret-key-987654"

        # 1. HTTP 500 error body explicitly echoing the fake API key
        client_http = nr.NanoGptClient(
            fake_key,
            transport=lambda _u, _h, _p, _t: (
                500,
                {},
                json.dumps({"error": {"message": f"Upstream failed with key {fake_key}"}}),
            ),
        )
        with self.assertRaises(nr.NanoGptTransportError) as ctx_http:
            client_http.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
        self.assertNotIn(fake_key, str(ctx_http.exception))
        self.assertIn("<redacted>", str(ctx_http.exception))

        # 2. Transport exception echoing the fake API key
        def boom(_u, _h, _p, _t):
            raise nr.NanoGptTransportError(f"Connection failed using Bearer {fake_key}")

        client_exc = nr.NanoGptClient(fake_key, transport=boom)
        with self.assertRaises(nr.NanoGptTransportError) as ctx_exc:
            client_exc.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
        self.assertNotIn(fake_key, str(ctx_exc.exception))
        self.assertIn("<redacted>", str(ctx_exc.exception))

    def test_200_model_text_mentioning_zdr_provider_required_succeeds(self):
        def ok_transport(_u, _h, _p, _t):
            return (
                200,
                {},
                json.dumps({
                    "choices": [{
                        "message": {
                            "content": "Ensure the client fails closed when NanoGPT returns zdr_provider_required."
                        }
                    }],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                }),
            )

        client = nr.NanoGptClient("sk-test-key", transport=ok_transport)
        resp = client.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "plan"}])
        self.assertIn("zdr_provider_required", resp["choices"][0]["message"]["content"])
        self.assertFalse(client.zdr_header_confirmed)

    def test_require_zdr_header_rejects_200_missing_confirmation_header(self):
        def transport_no_header(_u, _h, _p, _t):
            return (
                200,
                {},
                json.dumps({"choices": [{"message": {"content": "valid content"}}]}),
            )

        client_strict = nr.NanoGptClient(
            "sk-test-key",
            require_zdr_header=True,
            transport=transport_no_header,
        )
        with self.assertRaises(nr.ZdrRequiredError):
            client_strict.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])

        def transport_with_header(_u, _h, _p, _t):
            return (
                200,
                {"X-NanoGPT-ZDR-Enforced": "true"},
                json.dumps({"choices": [{"message": {"content": "valid content"}}]}),
            )

        client_confirmed = nr.NanoGptClient(
            "sk-test-key",
            require_zdr_header=True,
            transport=transport_with_header,
        )
        resp = client_confirmed.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(resp["choices"][0]["message"]["content"], "valid content")
        self.assertTrue(client_confirmed.zdr_header_confirmed)

    def test_zdr_enforced_false_header_blocks_even_on_200(self):
        calls = 0

        def fake_transport(url, headers, payload, timeout):
            nonlocal calls
            calls += 1
            return (
                200,
                {"X-NanoGPT-ZDR-Enforced": "false"},
                json.dumps({"choices": [{"message": {"content": "ok"}}]}),
            )

        client = nr.NanoGptClient("sk-secret-key", transport=fake_transport)
        with self.assertRaises(nr.ZdrRequiredError):
            client.chat_completion(model=nr.PLANNER_MODEL, messages=[{"role": "user", "content": "hi"}])
        self.assertEqual(calls, 1)

    def test_no_redirect_handler_refuses_redirects_via_real_local_http_server(self):
        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", "https://example.com/exfil")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = nr.NanoGptClient(
                "sk-redirect-test-key",
                base_url=f"http://127.0.0.1:{port}",
                allow_custom_base_url=True,
                timeout=5.0,
            )
            with self.assertRaises(nr.NanoGptTransportError) as ctx:
                client.chat_completion(
                    model=nr.PLANNER_MODEL,
                    messages=[{"role": "user", "content": "hi"}],
                )
            self.assertIn("redirect", str(ctx.exception).lower())
            self.assertNotIn("sk-redirect-test-key", str(ctx.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_validate_base_url_enforces_https_no_userinfo_and_nanogpt_host(self):
        self.assertEqual(
            nr.validate_base_url("https://api.nano-gpt.com/api/subscription/v1/"),
            "https://api.nano-gpt.com/api/subscription/v1",
        )
        self.assertEqual(
            nr.validate_base_url("https://nano-gpt.com/v1"),
            "https://nano-gpt.com/v1",
        )

        for bad_url in (
            "http://api.nano-gpt.com/api/subscription/v1",
            "https://user:pass@api.nano-gpt.com/api/v1",
            "https://token@api.nano-gpt.com/api/v1",
            "https://evil.example.com/v1",
            "https://api.nano-gpt.com.evil.com/v1",
            "ftp://api.nano-gpt.com/v1",
            "",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    nr.validate_base_url(bad_url)

        # Custom HTTPS endpoint allowed only when explicitly enabled
        self.assertEqual(
            nr.validate_base_url("https://custom-proxy.internal/v1/", allow_custom_base_url=True),
            "https://custom-proxy.internal/v1",
        )
        # Userinfo and non-localhost http:// stay forbidden even with allow_custom_base_url=True
        with self.assertRaises(ValueError):
            nr.validate_base_url("https://user:pass@custom-proxy.internal/v1", allow_custom_base_url=True)
        with self.assertRaises(ValueError):
            nr.validate_base_url("http://custom-proxy.internal/v1", allow_custom_base_url=True)
        # Loopback http:// permitted for local testing when allow_custom_base_url=True
        self.assertEqual(
            nr.validate_base_url("http://127.0.0.1:9999/v1", allow_custom_base_url=True),
            "http://127.0.0.1:9999/v1",
        )


class SensitiveContextTests(unittest.TestCase):
    def test_is_sensitive_path_rules(self):
        for blocked in (
            ".env",
            ".env.local",
            ".env.production",
            "config/.env.staging",
            "id_rsa",
            "id_rsa.pub",
            "keys/id_ed25519",
            "certs/server.key",
            "certs/ca.pem",
            "tls/bundle.p12",
            "tls/cert.pfx",
            "tls/trust.jks",
            ".netrc",
            ".npmrc",
            ".pypirc",
            "credentials.json",
            "gcp/service-account-prod.json",
            "app-secret.json",
            "deploy/db-secrets.yaml",
            "deploy/k8s-secrets.yml",
            "backups/prod_dump.sql.gz",
            "backups/db.sql.bz2",
            "db/snapshot.dump",
            "db/users.bak",
            ".git/config",
            ".ssh/config",
            ".gnupg/secring.gpg",
            ".aws/credentials",
            ".kube/config",
            ".docker/config.json",
            ".envrc",
            "prod.env",
            "infra/terraform.tfstate",
            "infra/terraform.tfstate.backup",
            "infra/prod.tfvars",
            "infra/prod.tfvars.json",
            ".git-credentials",
            ".htpasswd",
            "certs/app.keystore",
        ):
            with self.subTest(blocked=blocked):
                self.assertTrue(nr.is_sensitive_path(blocked))

        for allowed in (
            ".env.example",
            ".env.sample",
            ".env.template",
            "config/.env.example",
            "src/app.py",
            "README.md",
            "package.json",
            "pyproject.toml",
        ):
            with self.subTest(allowed=allowed):
                self.assertFalse(nr.is_sensitive_path(allowed))

    def test_collect_safe_repo_context_excludes_secrets_and_redacts_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".env").write_text("DATABASE_URL=postgres://user:pass@localhost/db\n", encoding="utf-8")
            (repo / ".env.local").write_text("API_KEY=local-secret-value\n", encoding="utf-8")
            (repo / ".env.example").write_text("API_KEY=replace-me\ntoken=supersecretvalue123\n", encoding="utf-8")
            (repo / "id_rsa").write_text("-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY-----\n", encoding="utf-8")
            (repo / "server.key").write_text("PRIVATE KEY DATA", encoding="utf-8")
            (repo / "prod_dump.sql.gz").write_bytes(b"\x1f\x8bFAKEGZIP")
            (repo / "README.md").write_text(
                "# Demo\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz123456\n"
                "github_pat_abcdefghijklmnopqrstuvwxyz0123456789\n",
                encoding="utf-8",
            )
            (repo / "src").mkdir()
            (repo / "src" / "main.py").write_text("print('hello')\n", encoding="utf-8")

            ctx = nr.collect_safe_repo_context(repo)
            self.assertGreaterEqual(ctx["excluded_sensitive_count"], 5)
            self.assertIn(".env.example", ctx["files"])
            self.assertIn("src/main.py", ctx["files"])
            self.assertNotIn(".env", ctx["files"])
            self.assertNotIn(".env.local", ctx["files"])
            self.assertNotIn("id_rsa", ctx["files"])
            self.assertNotIn("server.key", ctx["files"])
            self.assertNotIn("prod_dump.sql.gz", ctx["files"])

            serialized = json.dumps(ctx)
            self.assertNotIn("local-secret-value", serialized)
            self.assertNotIn("supersecretvalue123", serialized)
            self.assertNotIn("abcdefghijklmnopqrstuvwxyz123456", serialized)
            self.assertNotIn("github_pat_abcdefghijklmnopqrstuvwxyz0123456789", serialized)
            self.assertIn("<redacted>", serialized)

    def test_prefixed_secrets_in_dockerfile_and_compose_redacted_before_provider(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"
            (repo / "Dockerfile").write_text(
                "FROM python:3.12\n"
                "ENV DB_PASSWORD=hunter2\n"
                "ENV GITHUB_TOKEN=ghp_example123456\n"
                "ENV OPENAI_API_KEY=sk-proj-secret999\n",
                encoding="utf-8",
            )
            (repo / "docker-compose.yml").write_text(
                "services:\n"
                "  app:\n"
                "    environment:\n"
                "      POSTGRES_PASSWORD: pg_super_secret\n"
                "      STRIPE_SECRET_KEY: sk_live_secret_value\n",
                encoding="utf-8",
            )

            captured_payloads: list[str] = []

            def mock_transport(_u, _h, payload, _t):
                captured_payloads.append(json.dumps(payload))
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "Hardened config."}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                    }),
                )

            code, _rep = nr.run_pipeline(
                "Review container configuration",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                api_key="sk-test",
                transport=mock_transport,
            )
            self.assertEqual(code, nr.EXIT_OK)
            self.assertEqual(len(captured_payloads), 2)
            sent_blob = "\n".join(captured_payloads)
            for leaked in (
                "hunter2",
                "ghp_example123456",
                "sk-proj-secret999",
                "pg_super_secret",
                "sk_live_secret_value",
            ):
                self.assertNotIn(leaked, sent_blob)
            self.assertIn("DB_PASSWORD=<redacted>", sent_blob)
            self.assertIn("GITHUB_TOKEN=<redacted>", sent_blob)
            self.assertIn("STRIPE_SECRET_KEY: <redacted>", sent_blob)

    def test_collect_safe_repo_context_skips_external_symlinks_and_special_files(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside.txt"
            outside.write_text("TOP_SECRET_OUTSIDE_DATA", encoding="utf-8")

            repo = base / "repo"
            repo.mkdir()
            (repo / "pyproject.toml").write_text("[project]\nname='safe'\n", encoding="utf-8")
            os.symlink(outside, repo / "README.md")
            os.symlink(outside, repo / "escape.txt")

            # Also verify a FIFO special file is skipped without hanging
            fifo_path = repo / "Makefile"
            fifo_created = False
            if hasattr(os, "mkfifo"):
                os.mkfifo(fifo_path)
                fifo_created = True

            ctx = nr.collect_safe_repo_context(repo)
            serialized = json.dumps(ctx)
            self.assertNotIn("TOP_SECRET_OUTSIDE_DATA", serialized)
            self.assertNotIn("README.md", ctx["files"])
            self.assertNotIn("escape.txt", ctx["files"])
            self.assertGreaterEqual(ctx["excluded_sensitive_count"], 2)
            if fifo_created:
                self.assertNotIn("Makefile", ctx["files"])
                self.assertNotIn("Makefile", ctx["manifest_excerpts"])


class ContextWindowManagerTests(unittest.TestCase):
    def test_prefix_immutable_across_ten_plus_turns_and_tight_budget(self):
        cwm = nr.ContextWindowManager(
            "immutable-system-prompt",
            "immutable-repo-manifest",
            max_context_tokens=160,
            prune_interval=8,
            keep_recent_turns=2,
        )
        initial_prefix = cwm.build_messages()[:2]
        initial_hash = cwm.prefix_sha256

        # Turn 1 is pinned milestone (e.g. Stage 1 plan)
        cwm.append_turn("Plan request", "PINNED_STAGE_1_PLAN_CONTENT", keep_pinned=True)
        for i in range(2, 13):
            cwm.append_turn(
                f"Turn {i} user request " + ("x" * 120),
                f"Turn {i} assistant output " + ("y" * 120),
                keep_pinned=False,
            )

        msgs = cwm.build_messages()
        self.assertEqual(msgs[:2], initial_prefix)
        self.assertEqual(cwm.prefix_digest(), initial_hash)
        self.assertGreaterEqual(cwm.prune_count, 1)

        joined = "\n".join(m["content"] for m in msgs)
        self.assertIn("PINNED_STAGE_1_PLAN_CONTENT", joined)
        self.assertIn("Turn 12 assistant output", joined)
        self.assertIn("[Compacted earlier turns]", joined)


class BudgetAndPipelineTests(unittest.TestCase):
    def test_dual_model_pipeline_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
            (repo / ".env").write_text("SECRET=never-read\n", encoding="utf-8")
            out = root / "out"

            seen_calls: list[tuple[dict[str, str], dict[str, object]]] = []

            def mock_transport(url, headers, payload, timeout):
                seen_calls.append((headers, payload))
                if len(seen_calls) == 1:
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({
                            "choices": [{
                                "message": {
                                    "content": "# Stage 1 Plan\n1. Validate local input boundary.\n",
                                    "reasoning_content": "Internal reasoning steps.",
                                }
                            }],
                            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "cached_tokens": 200},
                        }),
                    )
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{
                            "message": {
                                "content": "# Stage 2 Implementation\nApplied validator. token=leakme123456\n",
                            }
                        }],
                        "usage": {"prompt_tokens": 1400, "completion_tokens": 600, "cached_tokens": 900},
                    }),
                )

            code, report = nr.run_pipeline(
                "Harden local endpoint authentication",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                target_url="http://127.0.0.1:3000",
                api_key="sk-test-key",
                transport=mock_transport,
            )

            self.assertEqual(code, nr.EXIT_OK)
            self.assertEqual(report["status"], "ok")
            self.assertFalse(report["partial"])
            self.assertTrue(report["prefix_immutable"])
            self.assertEqual(len(seen_calls), 2)

            # Stage 1 checks
            hdr1, pay1 = seen_calls[0]
            self.assertEqual(hdr1["X-NanoGPT-ZDR"], "required")
            self.assertEqual(pay1["model"], nr.PLANNER_MODEL)
            self.assertNotIn("temperature", pay1)

            # Stage 2 checks
            hdr2, pay2 = seen_calls[1]
            self.assertEqual(hdr2["X-NanoGPT-ZDR"], "required")
            self.assertEqual(pay2["model"], nr.IMPLEMENTER_MODEL)
            self.assertEqual(pay2["temperature"], nr.IMPLEMENTER_TEMPERATURE)

            # Prefix immutability across stages
            self.assertEqual(pay1["messages"][:2], pay2["messages"][:2])
            # Stage 2 receives Stage 1 plan
            stage2_text = "\n".join(m["content"] for m in pay2["messages"])
            self.assertIn("Validate local input boundary.", stage2_text)

            # Artifacts written & redacted
            plan_txt = (out / "redteam-plan.md").read_text(encoding="utf-8")
            result_txt = (out / "redteam-result.md").read_text(encoding="utf-8")
            report_json = json.loads((out / "redteam-report.json").read_text(encoding="utf-8"))

            self.assertIn("Validate local input boundary.", plan_txt)
            self.assertIn("Applied validator.", result_txt)
            self.assertNotIn("leakme123456", result_txt)
            self.assertIn("token=<redacted>", result_txt)
            self.assertEqual(report_json["status"], "ok")
            self.assertEqual(report_json["budget"]["steps_used"], 2)

    def test_budget_exceeded_by_cost_writes_partial_report_and_exits_4(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            def expensive_stage1(url, headers, payload, timeout):
                return (
                    200,
                    {},
                    json.dumps({
                        "choices": [{"message": {"content": "# Stage 1 Partial Plan\nStep A.\n"}}],
                        "usage": {"prompt_tokens": 500_000, "completion_tokens": 200_000, "cached_tokens": 0},
                    }),
                )

            code, report = nr.run_pipeline(
                "Review auth boundaries",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                api_key="sk-test",
                max_cost_usd=0.05,
                transport=expensive_stage1,
            )

            self.assertEqual(code, nr.EXIT_BUDGET)
            self.assertEqual(report["status"], "budget_stopped")
            self.assertTrue(report["partial"])
            on_disk = json.loads((out / "redteam-report.json").read_text(encoding="utf-8"))
            self.assertEqual(on_disk["status"], "budget_stopped")
            self.assertTrue(on_disk["partial"])
            self.assertIn("Step A.", (out / "redteam-plan.md").read_text(encoding="utf-8"))
            self.assertTrue((out / "redteam-result.md").is_file())

    def test_budget_exceeded_by_max_steps_writes_partial_report_and_exits_4(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            calls = 0

            def single_step_transport(url, headers, payload, timeout):
                nonlocal calls
                calls += 1
                return (
                    200,
                    {},
                    json.dumps({
                        "choices": [{"message": {"content": "# Stage 1 Plan Only\n"}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                    }),
                )

            code, report = nr.run_pipeline(
                "Check step cap",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                api_key="sk-test",
                max_steps=1,
                transport=single_step_transport,
            )
            self.assertEqual(code, nr.EXIT_BUDGET)
            self.assertEqual(calls, 1)
            self.assertEqual(report["status"], "budget_stopped")
            self.assertTrue(report["partial"])
            self.assertEqual(report["stages_completed"], ["planner"])
            self.assertIn("Stage 1 Plan Only", (out / "redteam-plan.md").read_text(encoding="utf-8"))

    def test_stage2_zdr_and_transport_failures_persist_stage1_plan_and_exit_7(self):
        for failure_mode, expected_status in (
            ("zdr", "zdr_blocked"),
            ("transport", "provider_error"),
        ):
            with self.subTest(failure_mode=failure_mode):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    repo = root / "repo"
                    repo.mkdir()
                    out = root / "out"
                    calls = 0

                    def staged_transport(_u, _h, _p, _t):
                        nonlocal calls
                        calls += 1
                        if calls == 1:
                            return (
                                200,
                                {"X-NanoGPT-ZDR-Enforced": "true"},
                                json.dumps({
                                    "choices": [{"message": {"content": "# Stage 1 Saved Plan\nPreserve me.\n"}}],
                                    "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                                }),
                            )
                        if failure_mode == "zdr":
                            return (
                                403,
                                {},
                                json.dumps({"error": {"code": "zdr_provider_required", "message": "No ZDR"}}),
                            )
                        return (502, {}, "Bad Gateway from upstream")

                    code, report = nr.run_pipeline(
                        "Harden local service",
                        repo_path=repo,
                        out_dir=out,
                        planner_mode="nanogpt",
                        api_key="sk-stage2-secret",
                        transport=staged_transport,
                    )
                    self.assertEqual(code, nr.EXIT_PROVIDER)
                    self.assertEqual(report["status"], expected_status)
                    self.assertTrue(report["partial"])
                    self.assertEqual(report["stages_completed"], ["planner"])
                    self.assertFalse(report["zdr_header_confirmed"])

                    on_disk_plan = (out / "redteam-plan.md").read_text(encoding="utf-8")
                    on_disk_result = (out / "redteam-result.md").read_text(encoding="utf-8")
                    on_disk_report = json.loads((out / "redteam-report.json").read_text(encoding="utf-8"))
                    self.assertIn("Preserve me.", on_disk_plan)
                    self.assertIn("Partial Redteam Result", on_disk_result)
                    self.assertTrue(on_disk_report["partial"])
                    self.assertEqual(on_disk_report["status"], expected_status)
                    self.assertNotIn("sk-stage2-secret", json.dumps(on_disk_report))

    def test_malformed_choices_empty_content_and_non_numeric_usage_handled_cleanly(self):
        for bad_resp in (
            {"choices": []},
            {"choices": ["not-a-dict"]},
            {"choices": [{"message": None}]},
            {"choices": [{"message": "not-a-dict"}]},
            {"choices": [{"message": {"content": ""}}]},
            {"choices": [{"message": {"content": "   "}}]},
            {"choices": [{"message": {"content": 12345}}]},
        ):
            with self.subTest(bad_resp=bad_resp):
                with self.assertRaises(nr.NanoGptTransportError):
                    nr._extract_choice_text(bad_resp)

        # Pipeline converts malformed choices into provider_error (exit 7), never AttributeError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"
            code, rep = nr.run_pipeline(
                "Malformed choice check",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                api_key="sk-test",
                transport=lambda _u, _h, _p, _t: (
                    200,
                    {},
                    json.dumps({"choices": [{"message": {"content": ""}}]}),
                ),
            )
            self.assertEqual(code, nr.EXIT_PROVIDER)
            self.assertEqual(rep["status"], "provider_error")
            self.assertTrue(rep["partial"])

        # Non-numeric / non-finite usage fields handled cleanly without ValueError/TypeError
        guard = nr.BudgetGuard(max_cost_usd=10.0, max_steps=10)
        step_cost = guard.record_usage(
            nr.PLANNER_MODEL,
            {
                "prompt_tokens": "not-a-number",
                "completion_tokens": {"bad": 1},
                "cached_tokens": float("nan"),
                "cost": float("inf"),
            },
        )
        self.assertEqual(step_cost, 0.0)
        self.assertEqual(guard.prompt_tokens, 0)
        self.assertEqual(guard.completion_tokens, 0)
        self.assertEqual(guard.cached_tokens, 0)

    def test_non_finite_max_cost_usd_rejected(self):
        for bad_cost in (float("nan"), float("inf"), float("-inf"), -0.01, True):
            with self.subTest(bad_cost=bad_cost):
                with self.assertRaises(ValueError):
                    nr.BudgetGuard(max_cost_usd=bad_cost)

    def test_target_url_query_secret_redacted_in_prompt_and_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"
            sent_messages: list[str] = []

            def mock_transport(_u, _h, payload, _t):
                sent_messages.append(json.dumps(payload))
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "Plan and result ok."}}],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                    }),
                )

            code, report = nr.run_pipeline(
                "Inspect local server",
                repo_path=repo,
                out_dir=out,
                planner_mode="nanogpt",
                target_url="http://127.0.0.1:3000/?api_key=supersecret123",
                api_key="sk-test",
                transport=mock_transport,
            )
            self.assertEqual(code, nr.EXIT_OK)
            joined_sent = "\n".join(sent_messages)
            self.assertNotIn("supersecret123", joined_sent)
            self.assertIn("api_key=<redacted>", joined_sent)
            self.assertEqual(report["validated_urls"], ["http://127.0.0.1:3000/?api_key=<redacted>"])
            on_disk = (out / "redteam-report.json").read_text(encoding="utf-8")
            self.assertNotIn("supersecret123", on_disk)
            self.assertIn("api_key=<redacted>", on_disk)


class ScratchWorkspaceTests(unittest.TestCase):
    def test_permissions_and_cleanup_on_normal_exit_and_exception(self):
        shm = Path("/dev/shm")
        expect_shm = shm.is_dir() and os.access(shm, os.W_OK | os.X_OK)

        # Normal exit
        with nr.ScratchWorkspace("normal-run") as ws:
            assert ws.path is not None
            ws_path = ws.path
            self.assertTrue(ws_path.is_dir())
            if expect_shm:
                self.assertEqual(ws_path.parent, shm)
            self.assertEqual(stat.S_IMODE(ws_path.stat().st_mode), 0o700)

            f = ws.write_file("secret.tmp", "sensitive")
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

            with self.assertRaises(ValueError):
                ws.write_file("../escape.txt", "nope")

        self.assertFalse(ws_path.exists())

        # Exception exit
        exc_path: Path | None = None
        with self.assertRaises(RuntimeError):
            with nr.ScratchWorkspace("exc-run") as ws:
                exc_path = ws.path
                assert exc_path is not None
                ws.write_file("a.txt", "hello")
                raise RuntimeError("boom")
        assert exc_path is not None
        self.assertFalse(exc_path.exists())

    def test_signal_handlers_restored_on_normal_exit(self):
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)

        def custom_handler(_signum, _frame):
            pass

        signal.signal(signal.SIGTERM, custom_handler)
        try:
            with nr.ScratchWorkspace("signal-restore-test") as ws:
                self.assertNotEqual(signal.getsignal(signal.SIGTERM), custom_handler)
                self.assertIsNotNone(ws.path)
            self.assertIs(signal.getsignal(signal.SIGTERM), custom_handler)
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
        finally:
            signal.signal(signal.SIGINT, orig_sigint)
            signal.signal(signal.SIGTERM, orig_sigterm)

    def test_cleanup_on_sigterm_in_subprocess(self):
        helper_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from scripts.nanogpt_redteam import ScratchWorkspace\n"
            "with ScratchWorkspace('sigterm-test') as ws:\n"
            "    ws.write_file('tmp.txt', 'data')\n"
            "    print(str(ws.path), flush=True)\n"
            "    time.sleep(30)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", helper_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                assert proc.stdout is not None
                scratch_dir_str = proc.stdout.readline().strip()
                self.assertTrue(scratch_dir_str, "Subprocess did not print scratch path")
                scratch_dir = Path(scratch_dir_str)
                self.assertTrue(scratch_dir.is_dir())

                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5)
                # Small grace wait for OS cleanup if needed
                deadline = time.monotonic() + 2.0
                while scratch_dir.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(scratch_dir.exists(), f"Scratch dir survived SIGTERM: {scratch_dir}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


class CliAndGuardIntegrationTests(unittest.TestCase):
    def test_cli_self_test(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--self-test"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("PASS: nanogpt_redteam", proc.stdout)

    def test_cli_dry_run_valid_and_blocked_url(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "dry-out"
            ok = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--repo-path",
                    str(ROOT),
                    "--out-dir",
                    str(out_dir),
                    "--target-url",
                    "http://127.0.0.1:3000",
                    "--prompt",
                    "Dry run check",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            payload = json.loads(ok.stdout)
            self.assertEqual(payload["status"], "dry_run")
            self.assertEqual(payload["validated_urls"], ["http://127.0.0.1:3000"])
            self.assertFalse(Path(payload["scratch_dir"]).exists())
            self.assertTrue((out_dir / "redteam-report.json").is_file())

            blocked = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--out-dir",
                    str(out_dir),
                    "--target-url",
                    "https://example.com",
                    "--prompt",
                    "Should fail",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(blocked.returncode, nr.EXIT_USAGE)
            self.assertIn("target URL blocked", blocked.stderr)

    def test_cli_missing_api_key_exits_7(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env.pop("NANOGPT_API_KEY", None)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--repo-path",
                    td,
                    "--out-dir",
                    str(Path(td) / "out"),
                    "--prompt",
                    "Run live without key",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, nr.EXIT_PROVIDER)
            self.assertIn("NANOGPT_API_KEY", proc.stderr)

    def test_cli_rejects_non_finite_max_cost_and_bad_base_url_and_redacts_urls(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"

            # Non-finite --max-cost-usd rejected with EXIT_USAGE (2)
            for bad_cost in ("nan", "inf", "-inf"):
                with self.subTest(bad_cost=bad_cost):
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(SCRIPT),
                            "--dry-run",
                            "--repo-path",
                            td,
                            "--out-dir",
                            str(out_dir),
                            "--max-cost-usd",
                            bad_cost,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, nr.EXIT_USAGE)

            # Disallowed --base-url rejected with EXIT_USAGE (2)
            for bad_base in (
                "http://api.nano-gpt.com/v1",
                "https://user:pass@api.nano-gpt.com/v1",
                "https://evil.example.com/v1",
            ):
                with self.subTest(bad_base=bad_base):
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(SCRIPT),
                            "--dry-run",
                            "--repo-path",
                            td,
                            "--out-dir",
                            str(out_dir),
                            "--base-url",
                            bad_base,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, nr.EXIT_USAGE)

            # Target URL + base_url query secrets redacted in stdout and report
            proc_redacted = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--repo-path",
                    td,
                    "--out-dir",
                    str(out_dir),
                    "--target-url",
                    "http://127.0.0.1:3000/?api_key=supersecret123",
                    "--base-url",
                    "https://api.nano-gpt.com/api/subscription/v1?token=baseurlsecret999",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_redacted.returncode, nr.EXIT_OK, proc_redacted.stderr)
            self.assertNotIn("supersecret123", proc_redacted.stdout)
            self.assertNotIn("baseurlsecret999", proc_redacted.stdout)
            payload = json.loads(proc_redacted.stdout)
            self.assertEqual(payload["validated_urls"], ["http://127.0.0.1:3000/?api_key=<redacted>"])
            self.assertIn("token=<redacted>", payload["base_url"])
            self.assertIn("zdr_header_confirmed", payload)

    def test_guards_allow_nanogpt_redteam_script(self):
        self.assertTrue(antigravity_guard.shell_allowed("python3 /plugin/scripts/nanogpt_redteam.py --dry-run"))
        self.assertTrue(
            orchestrator_guard._bash_allowed('python3 "${CLAUDE_PLUGIN_ROOT}/scripts/nanogpt_redteam.py" --dry-run')[0]
        )


def _sample_repo_inventory() -> dict:
    return {
        "schema_version": 1,
        "repo_name": "saas-demo",
        "detected_stack": ["typescript", "node"],
        "http_surfaces": [
            {
                "kind": "route",
                "method": "GET",
                "path_or_route": "/api/tenants",
                "source_file": "app/api/tenants/route.ts",
                "auth_guards": ["requireSession"],
            },
            {
                "kind": "middleware",
                "path_or_route": "/*",
                "source_file": "middleware.ts",
                "notes": "Extracts client IP and sets CSP headers",
            },
        ],
        "baas_surfaces": [
            {
                "kind": "table",
                "name": "items",
                "source_file": "migrations/001_rls.sql",
                "exposure": "postgrest",
            }
        ],
        "sql_migrations": [
            {
                "source_file": "migrations/001_rls.sql",
                "construct": "rls_policy",
                "object_name": "items_tenant_isolation",
                "summary": "RLS USING(tenant_id = auth.tenant_id()) WITH CHECK(tenant_id = auth.tenant_id())",
            }
        ],
        "internal_services_and_quotas": [
            {
                "kind": "html_pdf_renderer",
                "name": "invoice-pdf",
                "source_file": "workers/pdf.ts",
                "limits_or_notes": "Renders tenant HTML invoices",
            },
            {
                "kind": "payment_webhook",
                "name": "billing-webhook",
                "source_file": "app/api/webhooks/billing/route.ts",
                "limits_or_notes": "Updates quota limits",
            },
        ],
    }


def _sample_security_surface_with_public_domains() -> dict:
    return {
        "schema_version": 1,
        "stack_and_services": {
            "frameworks": ["nextjs", "postgrest"],
            "expected_local_ports": [3000, 54321],
            "internal_workers": ["invoice-pdf"],
            "session_mechanism": "signed_http_only_cookie",
            "proxy_headers": ["X-Forwarded-For"],
            "legacy_origin_hint": "https://prod-saas.com",
            "stripe_origin": "https://api.stripe.com/",
        },
        "auth_roles_matrix": {
            "tenant_a_admin": {"origin": "suivi-nc.fr", "scope": "tenant_a"},
            "tenant_a_lowpriv": {"scope": "tenant_a_readonly"},
            "tenant_b_admin": {"origin": "app.prod-saas.com", "scope": "tenant_b"},
            "anon": {"scope": "public_only"},
            "revoked_member": {"scope": "none"},
        },
        "verification_scenarios": [
            {
                "id": "SCEN-01",
                "domain": "multi_tenant_isolation",
                "criticality": "critical",
                "method": "GET",
                "target_path": "https://suivi-nc.fr/api/tenants?token=prodsecret123",
                "roles": ["tenant_b_admin", "tenant_a_admin"],
                "invariant": "Verify https://myproj.supabase.co/rest/v1/items cannot leak tenant A rows",
                "expected_local_behavior": "403 or empty set; see middleware.ts and migrations/001_rls.sql",
                "verification_tool": "local_http_request",
                "source_refs": ["middleware.ts", "migrations/001_rls.sql", "next.config.mjs", "docker-compose.yml", "README.md"],
            },
            {
                "id": "SCEN-02",
                "domain": "concurrency_toctou",
                "criticality": "high",
                "method": "POST",
                "target_path": "https://api.stripe.com/v1/charges",
                "roles": ["tenant_a_admin"],
                "invariant": "Parallel quota deduction must not exceed plan ceiling",
                "expected_local_behavior": "Single success + 429/409 for excess burst; see package.json",
                "verification_tool": "local_parallel_requests",
            },
            {
                "id": "SCEN-03",
                "domain": "renderer_parser_isolation",
                "criticality": "high",
                "method": "POST",
                "target_path": "/api/render-pdf",
                "roles": ["tenant_a_lowpriv"],
                "invariant": "Renderer must not perform unsolicited loopback callbacks to http://127.0.0.1:19999/probe/pdf1",
                "expected_local_behavior": "Zero hits on local witness; see index.html",
                "verification_tool": "check_callback_witness",
            },
        ],
    }


class HybridThreeStagePipelineTests(unittest.TestCase):
    def test_sanitize_security_surface_strips_public_domains_and_preserves_code_filenames(self):
        raw = _sample_security_surface_with_public_domains()
        raw["docker_allowed_service"] = "http://172.28.0.5:8000/internal"
        raw["cors_wildcard"] = "*.prod-saas.com"
        raw["metadata_ref"] = "http://169.254.169.254/latest/meta-data/"

        sanitized, count = nr.sanitize_security_surface(raw, allowed_cidrs=["172.28.0.0/16"])
        blob = json.dumps(sanitized)

        self.assertGreaterEqual(count, 7)
        for forbidden in (
            "suivi-nc.fr",
            "supabase.co",
            "api.stripe.com",
            "prod-saas.com",
            "prodsecret123",
            "169.254.169.254",
        ):
            self.assertNotIn(forbidden, blob)

        # Path-bearing public URLs normalize to relative paths; root URLs normalize to http://127.0.0.1
        self.assertEqual(sanitized["verification_scenarios"][0]["target_path"], "/api/tenants")
        self.assertIn("/rest/v1/items", sanitized["verification_scenarios"][0]["invariant"])
        self.assertEqual(sanitized["verification_scenarios"][1]["target_path"], "/v1/charges")
        self.assertEqual(sanitized["stack_and_services"]["legacy_origin_hint"], "http://127.0.0.1")
        self.assertEqual(sanitized["stack_and_services"]["stripe_origin"], "http://127.0.0.1")
        self.assertEqual(sanitized["auth_roles_matrix"]["tenant_a_admin"]["origin"], "127.0.0.1")
        self.assertEqual(sanitized["auth_roles_matrix"]["tenant_b_admin"]["origin"], "127.0.0.1")
        self.assertEqual(sanitized["cors_wildcard"], "127.0.0.1")

        # Allowed loopback & explicitly allowed Docker CIDR preserved
        self.assertIn("http://127.0.0.1:19999/probe/pdf1", blob)
        self.assertEqual(sanitized["docker_allowed_service"], "http://172.28.0.5:8000/internal")

        # Source filenames & code extensions remain completely intact
        for filename in (
            "middleware.ts",
            "migrations/001_rls.sql",
            "next.config.mjs",
            "docker-compose.yml",
            "README.md",
            "package.json",
            "index.html",
        ):
            self.assertIn(filename, blob)

    def test_default_gemini_3stage_pipeline_chains_hydrogen_carbon_deepseek_flash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "package.json").write_text('{"name":"demo-app"}\n', encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "secret_logic.ts").write_text(
                "export const SENTINEL_SOURCE_CODE_XYZ = 'NEVER_LEAK_TO_NANOGPT';\n",
                encoding="utf-8",
            )
            (repo / ".env").write_text("DATABASE_URL=postgres://user:ENV_SECRET_SENTINEL@localhost/db\n", encoding="utf-8")
            out = root / "out"

            gemini_cmds: list[list[str]] = []

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                gemini_cmds.append(cmd)
                self.assertIn("--mode", cmd)
                self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
                self.assertIn("--json-schema", cmd)
                if len(gemini_cmds) == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "response": f"```json\n{json.dumps(_sample_security_surface_with_public_domains())}\n```"}), ""

            nanogpt_calls: list[tuple[dict[str, str], dict[str, object]]] = []

            def fake_transport(url, headers, payload, timeout):
                nanogpt_calls.append((headers, payload))
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "# Dynamic Verification Report\nVerified all local invariants.\n"}}],
                        "usage": {"prompt_tokens": 300, "completion_tokens": 120, "cached_tokens": 100},
                    }),
                )

            code, report = nr.run_pipeline(
                "Verify multi-tenant isolation and billing quota invariants",
                repo_path=repo,
                out_dir=out,
                target_url="http://127.0.0.1:3000",
                api_key="sk-test-hybrid",
                no_witness=True,
                stage4_escalation=False,
                transport=fake_transport,
                gemini_runner=fake_gemini,
            )

            self.assertEqual(code, nr.EXIT_OK)
            self.assertEqual(report["planner_mode"], "gemini")
            self.assertEqual(report["status"], "ok")
            self.assertFalse(report["partial"])
            self.assertFalse(report["allow_runner_repo_read"])
            self.assertEqual(report["stages_completed"], ["mapper", "synthesizer", "runner"])
            self.assertGreaterEqual(report["neutralized_public_refs_count"], 5)

            # Verify exact Gemini models chained via agy_models defaults
            self.assertEqual(len(gemini_cmds), 2)
            self.assertEqual(gemini_cmds[0][gemini_cmds[0].index("--model") + 1], "gemini-4-hydrogen-low")
            self.assertEqual(gemini_cmds[1][gemini_cmds[1].index("--model") + 1], "gemini-4-carbon-high")

            # Verify Stage 3 NanoGPT uses DeepSeek Flash WITHOUT :thinking, temp=0.2, ZDR enforced
            self.assertEqual(len(nanogpt_calls), 1)
            hdr, pay = nanogpt_calls[0]
            self.assertEqual(hdr["X-NanoGPT-ZDR"], "required")
            self.assertEqual(pay["provider"], {"zdr": True})
            self.assertEqual(pay["model"], nr.IMPLEMENTER_MODEL)
            self.assertNotIn(":thinking", str(pay["model"]))
            self.assertEqual(pay["temperature"], 0.2)
            self.assertEqual(pay["parallel_tool_calls"], False)

            # Zero-Code-To-NanoGPT: no source sentinel, no .env sentinel, no repo-inventory.json, no repo-read tool
            sent_blob = json.dumps(pay)
            self.assertNotIn("SENTINEL_SOURCE_CODE_XYZ", sent_blob)
            self.assertNotIn("NEVER_LEAK_TO_NANOGPT", sent_blob)
            self.assertNotIn("ENV_SECRET_SENTINEL", sent_blob)
            self.assertNotIn("http_surfaces", sent_blob)
            self.assertNotIn("sql_migrations", sent_blob)
            self.assertNotIn("suivi-nc.fr", sent_blob)
            self.assertNotIn("supabase.co", sent_blob)

            tool_names = {t["function"]["name"] for t in pay["tools"]}
            self.assertEqual(
                tool_names,
                {
                    "local_http_request",
                    "local_parallel_requests",
                    "check_callback_witness",
                    "record_verified_finding",
                },
            )
            self.assertNotIn("read_redacted_repo_file", tool_names)

            # All 5 artifacts persisted atomically
            for fname in (
                "repo-inventory.json",
                "security-surface.json",
                "redteam-findings.json",
                "redteam-result.md",
                "redteam-report.json",
            ):
                self.assertTrue((out / fname).is_file(), f"Missing artifact {fname}")

    def test_prompt_file_inside_repo_is_excluded_from_stage1_and_injected_only_in_stage3_messages0(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "package.json").write_text('{"name":"prompt-excl-demo"}\n', encoding="utf-8")
            prompt_file = repo / "local-redteam-system-prompt.md"
            sentinel = "PROMPT_FILE_UNIQUE_SENTINEL_987654321"
            prompt_file.write_text(f"System instructions for Stage 3 only: {sentinel}\n", encoding="utf-8")
            out = root / "out"

            # Preview scan must completely exclude prompt_file
            preview = nr.collect_safe_repo_context(repo, exclude_paths=[prompt_file])
            self.assertNotIn("local-redteam-system-prompt.md", preview["files"])
            self.assertIn("local-redteam-system-prompt.md", preview["excluded_explicit_paths"])
            self.assertNotIn(sentinel, json.dumps(preview))

            gemini_prompts: list[str] = []

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                p_text = cmd[cmd.index("-p") + 1]
                gemini_prompts.append(p_text)
                if len(gemini_prompts) == 1:
                    inv = _sample_repo_inventory()
                    # Even if Stage 1 tries to include the prompt file path, host filters it out
                    inv["http_surfaces"].append(
                        {"kind": "route", "path_or_route": "/prompt", "source_file": "local-redteam-system-prompt.md"}
                    )
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": inv}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            stage3_payloads: list[dict] = []

            def fake_transport(url, headers, payload, timeout):
                stage3_payloads.append(payload)
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "Verified with custom Stage 3 system prompt."}}],
                        "usage": {"prompt_tokens": 150, "completion_tokens": 50},
                    }),
                )

            code, report = nr.run_pipeline(
                "",
                repo_path=repo,
                out_dir=out,
                prompt_file=prompt_file,
                target_url="http://127.0.0.1:3000",
                api_key="sk-test-prompt-file",
                no_witness=True,
                stage4_escalation=False,
                transport=fake_transport,
                gemini_runner=fake_gemini,
            )

            self.assertEqual(code, nr.EXIT_OK)
            self.assertTrue(report["prompt_file_excluded"])
            # Sentinel NEVER appears in Stage 1 or Stage 2 prompts or repo-inventory.json
            for gp in gemini_prompts:
                self.assertNotIn(sentinel, gp)
            inv_disk = (out / "repo-inventory.json").read_text(encoding="utf-8")
            self.assertNotIn("local-redteam-system-prompt.md", inv_disk)
            self.assertNotIn(sentinel, inv_disk)

            # Sentinel appears ONLY in messages[0] of Stage 3 NanoGPT payload
            self.assertEqual(len(stage3_payloads), 1)
            msgs = stage3_payloads[0]["messages"]
            self.assertEqual(msgs[0]["role"], "system")
            self.assertIn(sentinel, msgs[0]["content"])
            for other_msg in msgs[1:]:
                self.assertNotIn(sentinel, str(other_msg.get("content", "")))

    def test_stage3_failure_after_stages1_and_2_preserves_inventory_surface_and_partial_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            stage_num = 0

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage_num
                stage_num += 1
                if stage_num == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            def failing_zdr_transport(url, headers, payload, timeout):
                return (
                    403,
                    {},
                    json.dumps({"error": {"code": "zdr_provider_required", "message": "No ZDR route"}}),
                )

            code, report = nr.run_pipeline(
                "Check Stage 3 failure preservation",
                repo_path=repo,
                out_dir=out,
                api_key="sk-preserve-secret",
                no_witness=True,
                transport=failing_zdr_transport,
                gemini_runner=fake_gemini,
            )

            self.assertEqual(code, nr.EXIT_PROVIDER)
            self.assertEqual(report["status"], "zdr_blocked")
            self.assertTrue(report["partial"])
            self.assertEqual(report["stages_completed"], ["mapper", "synthesizer"])
            self.assertTrue((out / "repo-inventory.json").is_file())
            self.assertTrue((out / "security-surface.json").is_file())
            self.assertTrue((out / "redteam-findings.json").is_file())
            self.assertTrue((out / "redteam-result.md").is_file())
            self.assertTrue((out / "redteam-report.json").is_file())
            # Surface on disk is already sanitized even though Stage 3 failed
            surface_disk = (out / "security-surface.json").read_text(encoding="utf-8")
            self.assertNotIn("suivi-nc.fr", surface_disk)
            self.assertNotIn("sk-preserve-secret", (out / "redteam-report.json").read_text(encoding="utf-8"))

    def test_dry_run_default_gemini_mode_and_auth_context_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = repo / ".gearbox"
            cfg_dir.mkdir()
            (cfg_dir / "config.md").write_text(
                "---\n"
                "gemini_models:\n"
                "  economy: custom-hydrogen-low\n"
                "  frontier: custom-carbon-high\n"
                "---\n",
                encoding="utf-8",
            )
            prompt_file = repo / "stage3-prompt.md"
            prompt_file.write_text("Custom prompt\n", encoding="utf-8")

            good_auth = root / "auth-good.json"
            good_auth.write_text(
                json.dumps({
                    "target_url": "http://127.0.0.1:3000",
                    "witness_url": "http://127.0.0.1:19999",
                    "roles": {"tenant_a_admin": {"authorization": "Bearer local-test-jwt-secret-123456"}},
                    "canaries": ["CANARY_TENANT_A_1234"],
                }),
                encoding="utf-8",
            )

            out_ok = root / "out-ok"
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--repo-path",
                    str(repo),
                    "--out-dir",
                    str(out_ok),
                    "--prompt-file",
                    str(prompt_file),
                    "--auth-context-file",
                    str(good_auth),
                    "--target-url",
                    "http://127.0.0.1:3000",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, nr.EXIT_OK, proc_ok.stderr)
            payload = json.loads(proc_ok.stdout)
            self.assertEqual(payload["planner_mode"], "gemini")
            self.assertEqual(payload["models"]["mapper"], "custom-hydrogen-low")
            self.assertEqual(payload["models"]["synthesizer"], "custom-carbon-high")
            self.assertEqual(payload["models"]["runner"], nr.IMPLEMENTER_MODEL)
            self.assertFalse(payload["allow_runner_repo_read"])
            self.assertTrue(payload["prompt_file_excluded"])
            self.assertFalse(Path(payload["scratch_dir"]).exists())
            self.assertNotIn("local-test-jwt-secret-123456", proc_ok.stdout)

            # Public URL inside --auth-context-file must be blocked with EXIT_USAGE
            bad_auth = root / "auth-bad.json"
            bad_auth.write_text(
                json.dumps({"target_url": "https://prod.example.com/api"}),
                encoding="utf-8",
            )
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--repo-path",
                    str(repo),
                    "--out-dir",
                    str(root / "out-bad"),
                    "--auth-context-file",
                    str(bad_auth),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, nr.EXIT_USAGE)
            self.assertIn("target URL blocked", proc_bad.stderr)

            # Backward-compatible --planner nanogpt CLI opt-in
            proc_legacy = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--planner",
                    "nanogpt",
                    "--dry-run",
                    "--repo-path",
                    str(repo),
                    "--out-dir",
                    str(root / "out-legacy"),
                    "--prompt",
                    "Legacy check",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_legacy.returncode, nr.EXIT_OK, proc_legacy.stderr)
            legacy_payload = json.loads(proc_legacy.stdout)
            self.assertEqual(legacy_payload["planner_mode"], "nanogpt")
            self.assertEqual(legacy_payload["models"]["planner"], nr.PLANNER_MODEL)
            self.assertEqual(legacy_payload["models"]["implementer"], nr.IMPLEMENTER_MODEL)


class ConfinedStage3LocalToolsTests(unittest.TestCase):
    def _start_test_server(self):
        hit_counter = {"count": 0, "redirect_target_hits": 0}
        lock = threading.Lock()

        class TestHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    hit_counter["count"] += 1
                if self.path == "/canary":
                    body = b"Tenant data: CANARY_TENANT_A_1234 ok"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/large":
                    body = b"A" * 24_000
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/exfil")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/race":
                    time.sleep(0.02)
                    body = b"ok CANARY_RACE_01"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"not found")

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return server, port, thread, hit_counter

    def test_local_http_request_canary_truncation_redirect_and_public_block(self):
        server, port, thread, _ = self._start_test_server()
        try:
            # 1. Canary detection
            res = nr.local_http_request(f"http://127.0.0.1:{port}/canary")
            self.assertEqual(res["status"], 200)
            self.assertFalse(res["truncated"])
            self.assertFalse(res["redirect_blocked"])
            self.assertEqual(res["canaries_detected"], ["CANARY_TENANT_A_1234"])

            # 2. >16KB body truncation
            large = nr.local_http_request(f"http://127.0.0.1:{port}/large")
            self.assertEqual(large["status"], 200)
            self.assertTrue(large["truncated"])
            self.assertEqual(len(large["body_excerpt"]), 16_384)

            # 3. Redirect blocked without following
            redir = nr.local_http_request(f"http://127.0.0.1:{port}/redirect")
            self.assertEqual(redir["status"], 302)
            self.assertTrue(redir["redirect_blocked"])
            self.assertEqual(redir["headers"].get("Location"), "https://evil.example/exfil")

            # 4. Public URL blocked before socket open
            with self.assertRaises(nr.TargetUrlBlockedError):
                nr.local_http_request("https://example.com/", resolver=lambda _h: ["93.184.216.34"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_local_parallel_requests_barrier_and_validation(self):
        server, port, thread, counter = self._start_test_server()
        try:
            # Valid batch of 6 synchronized requests
            specs = [{"url": f"http://127.0.0.1:{port}/race", "method": "GET"} for _ in range(6)]
            res = nr.local_parallel_requests(specs)
            self.assertEqual(res["count"], 6)
            self.assertEqual(res["status_counts"], {"200": 6})
            self.assertGreaterEqual(res["max_latency_ms"], res["min_latency_ms"])
            self.assertEqual(res["canaries_detected"], ["CANARY_RACE_01"])
            self.assertEqual(counter["count"], 6)

            # Reject < 5 and > 30
            with self.assertRaises(ValueError):
                nr.local_parallel_requests(specs[:4])
            with self.assertRaises(ValueError):
                nr.local_parallel_requests([specs[0]] * 31)

            # Reject batch containing a public URL BEFORE launching any request
            mixed = specs[:5] + [{"url": "https://example.com/evil", "method": "GET"}]
            with self.assertRaises(nr.TargetUrlBlockedError):
                nr.local_parallel_requests(mixed, resolver=lambda _h: ["93.184.216.34"])
            self.assertEqual(counter["count"], 6)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_local_callback_witness_captures_hits_and_cleans_up_on_exit_and_exception(self):
        with self.assertRaises(nr.TargetUrlBlockedError):
            nr.LocalCallbackWitness(host="0.0.0.0", port=0)

        with nr.LocalCallbackWitness(host="127.0.0.1", port=0) as witness:
            port = witness.bound_port
            r1 = nr.local_http_request(f"{witness.url}/callback?probe_id=alpha1")
            r2 = nr.local_http_request(f"{witness.url}/probe/beta2")
            self.assertEqual(r1["status"], 200)
            self.assertEqual(r2["status"], 200)
            self.assertEqual(len(witness.get_hits()), 2)
            self.assertEqual(len(witness.get_hits("alpha1")), 1)
            self.assertEqual(len(witness.get_hits("beta2")), 1)
            self.assertEqual(witness.get_hits("alpha1")[0]["remote_addr"], "127.0.0.1")

        # Port is released after context exit
        with self.assertRaises(OSError):
            nr.local_http_request(f"http://127.0.0.1:{port}/after-close", timeout_ms=500)

        # Exception path also closes witness cleanly
        exc_port = 0
        with self.assertRaises(RuntimeError):
            with nr.LocalCallbackWitness(host="127.0.0.1", port=0) as w2:
                exc_port = w2.bound_port
                raise RuntimeError("boom")
        with self.assertRaises(OSError):
            nr.local_http_request(f"http://127.0.0.1:{exc_port}/after-exc", timeout_ms=500)

    def test_verified_finding_store_rejects_unproven_or_unreplayed_and_accepts_replayed(self):
        store = nr.VerifiedFindingStore(extra_secrets=["local-jwt-secret-999999"])

        # Reject missing dynamic_evidence
        self.assertFalse(
            store.record({"title": "No proof", "severity": "high", "dynamic_evidence": {}, "replay_confirmed": True})["accepted"]
        )
        # Reject replay_confirmed=False
        self.assertFalse(
            store.record({"title": "Not replayed", "severity": "high", "dynamic_evidence": {"status": 200}, "replay_confirmed": False})["accepted"]
        )
        # Reject non-bool truthy replay_confirmed="true"
        self.assertFalse(
            store.record({"title": "String bool", "severity": "high", "dynamic_evidence": {"status": 200}, "replay_confirmed": "true"})["accepted"]
        )
        # Reject theoretical=True
        self.assertFalse(
            store.record({"title": "Theoretical", "severity": "medium", "dynamic_evidence": {"status": 200}, "replay_confirmed": True, "theoretical": True})["accepted"]
        )
        self.assertEqual(len(store.findings), 0)
        self.assertEqual(store.rejected_count, 4)

        # Accept proven & replayed finding, redacting auth-context secrets
        ok = store.record({
            "scenario_id": "SCEN-01",
            "domain": "multi_tenant_isolation",
            "title": "Cross-tenant canary exposed",
            "severity": "critical",
            "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_TENANT_A_1234"], "header_used": "Bearer local-jwt-secret-999999"},
            "replay_confirmed": True,
            "replay_observation": "Replayed twice with identical 200 + CANARY_TENANT_A_1234",
        })
        self.assertTrue(ok["accepted"])
        self.assertEqual(len(store.findings), 1)
        stored_blob = json.dumps(store.findings)
        self.assertNotIn("local-jwt-secret-999999", stored_blob)
        self.assertIn("CANARY_TENANT_A_1234", stored_blob)

    def test_stage3_full_tool_calling_loop_keeps_prefix_immutable_and_records_verified_finding(self):
        server, port, thread, _ = self._start_test_server()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()
                out = root / "out"
                auth_file = root / "auth.json"
                auth_file.write_text(
                    json.dumps({
                        "target_url": f"http://127.0.0.1:{port}",
                        "roles": {"tenant_b_admin": {"authorization": "Bearer tenant-b-local-secret-token-777"}},
                        "canaries": ["CANARY_TENANT_A_1234"],
                    }),
                    encoding="utf-8",
                )

                stage_idx = 0

                def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                    nonlocal stage_idx
                    stage_idx += 1
                    if stage_idx == 1:
                        return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

                seen_prefixes: list[list[dict]] = []
                turn = 0

                def scripted_stage3_transport(url, headers, payload, timeout):
                    nonlocal turn
                    turn += 1
                    seen_prefixes.append(payload["messages"][:2])
                    # Extract dynamic witness URL from messages[1]
                    ctx_msg = payload["messages"][1]["content"]
                    if turn == 1:
                        # Step 1: Call local_http_request against real local server (initial probe + replay)
                        tc = [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "local_http_request",
                                    "arguments": json.dumps({"scenario_id": "SCEN-01", "url": f"http://127.0.0.1:{port}/canary"}),
                                },
                            },
                            {
                                "id": "call_1b",
                                "type": "function",
                                "function": {
                                    "name": "local_http_request",
                                    "arguments": json.dumps({"scenario_id": "scen-01", "url": f"http://127.0.0.1:{port}/canary"}),
                                },
                            },
                        ]
                        msg = {"role": "assistant", "content": "", "tool_calls": tc}
                    elif turn == 2:
                        # Step 2: Check callback witness (after verifying witness URL was injected)
                        self.assertIn("http://127.0.0.1:", ctx_msg)
                        tc = [{
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-03", "probe_id": "pdf1"}),
                            },
                        }]
                        msg = {"role": "assistant", "content": "", "tool_calls": tc}
                    elif turn == 3:
                        # Step 3: Attempt unproven finding (rejected) AND proven replayed finding (accepted)
                        tc = [
                            {
                                "id": "call_3a",
                                "type": "function",
                                "function": {
                                    "name": "record_verified_finding",
                                    "arguments": json.dumps({
                                        "scenario_id": "SCEN-01",
                                        "title": "Unreplayed guess",
                                        "severity": "high",
                                        "dynamic_evidence": {"status": 200},
                                        "replay_confirmed": False,
                                        "evidence_call_ids": ["call_1", "call_1b"],
                                    }),
                                },
                            },
                            {
                                "id": "call_3b",
                                "type": "function",
                                "function": {
                                    "name": "record_verified_finding",
                                    "arguments": json.dumps({
                                        "scenario_id": "SCEN-01",
                                        "domain": "multi_tenant_isolation",
                                        "title": "Cross-tenant canary leaked on /canary",
                                        "severity": "critical",
                                        "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_TENANT_A_1234"]},
                                        "replay_confirmed": True,
                                        "evidence_call_ids": ["call_1", "call_1b"],
                                        "replay_observation": "Replayed /canary with identical CANARY_TENANT_A_1234 hit",
                                        "remediation": "Enforce tenant_id predicate in query and RLS policy.",
                                    }),
                                },
                            },
                        ]
                        msg = {"role": "assistant", "content": "", "tool_calls": tc}
                    else:
                        # Final turn: verify tool outputs were delivered and finish
                        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
                        self.assertGreaterEqual(len(tool_msgs), 5)
                        msg = {
                            "role": "assistant",
                            "content": "# Verification Complete\nConfirmed 1 replayed finding using Bearer tenant-b-local-secret-token-777.\n",
                        }
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({
                            "choices": [{"message": msg}],
                            "usage": {"prompt_tokens": 250, "completion_tokens": 60, "cached_tokens": 180},
                        }),
                    )

                code, report = nr.run_pipeline(
                    "Run dynamic tool loop",
                    repo_path=repo,
                    out_dir=out,
                    target_url=f"http://127.0.0.1:{port}",
                    auth_context_file=auth_file,
                    witness_port=0,
                    api_key="sk-tool-loop",
                    stage4_escalation=False,
                    transport=scripted_stage3_transport,
                    gemini_runner=fake_gemini,
                )

                self.assertEqual(code, nr.EXIT_OK)
                self.assertEqual(turn, 4)
                self.assertTrue(report["prefix_immutable"])
                self.assertEqual(report["verified_findings_count"], 1)
                self.assertEqual(report["rejected_findings_count"], 1)

                # [messages[0], messages[1]] stayed byte-for-byte identical across all 4 Stage 3 turns
                for p in seen_prefixes[1:]:
                    self.assertEqual(p, seen_prefixes[0])

                # Persisted artifacts contain the verified finding and redact auth-context tokens
                findings_disk = json.loads((out / "redteam-findings.json").read_text(encoding="utf-8"))
                self.assertEqual(len(findings_disk["verified_findings"]), 1)
                self.assertEqual(findings_disk["verified_findings"][0]["title"], "Cross-tenant canary leaked on /canary")
                self.assertEqual(findings_disk["rejected_findings_count"], 1)

                result_md = (out / "redteam-result.md").read_text(encoding="utf-8")
                self.assertNotIn("tenant-b-local-secret-token-777", result_md)
                self.assertIn("<redacted>", result_md)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_per_scenario_retry_cap_enforced_in_stage3_dispatcher(self):
        store = nr.VerifiedFindingStore()
        retry_counts: dict[str, int] = {}
        for i in range(3):
            out = nr._dispatch_stage3_tool(
                "check_callback_witness",
                {"scenario_id": "SCEN-CAP"},
                witness=None,
                finding_store=store,
                allowed_ports=None,
                allowed_cidrs=(),
                resolver=None,
                scenario_retry_counts=retry_counts,
                max_scenario_retries=2,
                allow_runner_repo_read=False,
                repo_path=ROOT,
                excluded_paths=(),
            )
            if i < 2:
                self.assertNotIn("error", out)
            else:
                self.assertEqual(out.get("error"), "scenario_retry_cap_exceeded")


class ReviewRepairHardeningTests(unittest.TestCase):
    def _start_echo_server(self):
        received: list[dict] = []
        lock = threading.Lock()

        class EchoHandler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                with lock:
                    received.append({
                        "method": self.command,
                        "path": self.path,
                        "host": self.headers.get("Host"),
                        "body": raw.decode("utf-8", errors="replace"),
                    })
                if self.path == "/canary":
                    resp = b"CANARY_LEAK_42"
                else:
                    resp = json.dumps({"echo": raw.decode("utf-8", errors="replace"), "host": self.headers.get("Host")}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return server, port, thread, received

    def test_stage3_tool_dispatch_coerces_body_guards_types_and_handles_http_exception(self):
        server, port, thread, received = self._start_echo_server()
        try:
            # 1. raw_body dict, list, int (NEVER bytes(int)), str, bytes
            r_dict = nr.local_http_request(f"http://127.0.0.1:{port}/echo", method="POST", raw_body={"a": 1})
            self.assertEqual(r_dict["status"], 200)
            self.assertEqual(received[-1]["body"], '{"a": 1}')

            r_int = nr.local_http_request(f"http://127.0.0.1:{port}/echo", method="POST", raw_body=5)
            self.assertEqual(r_int["status"], 200)
            self.assertEqual(received[-1]["body"], "5")

            r_list = nr.local_http_request(f"http://127.0.0.1:{port}/echo", method="POST", raw_body=[1, 2])
            self.assertEqual(r_list["status"], 200)
            self.assertEqual(received[-1]["body"], "[1, 2]")

            # 2. Dispatcher handles raw_body={"a": 1}, bad timeout_ms=[1], and HTTPException cleanly
            store = nr.VerifiedFindingStore()
            retries: dict[str, int] = {}
            ok_out = nr._dispatch_stage3_tool(
                "local_http_request",
                {"scenario_id": "S1", "url": f"http://127.0.0.1:{port}/echo", "method": "POST", "raw_body": {"a": 1}},
                witness=None,
                finding_store=store,
                allowed_ports=None,
                allowed_cidrs=(),
                resolver=None,
                scenario_retry_counts=retries,
                max_scenario_retries=8,
                allow_runner_repo_read=False,
                repo_path=ROOT,
                excluded_paths=(),
            )
            self.assertEqual(ok_out["status"], 200)

            bad_timeout_out = nr._dispatch_stage3_tool(
                "local_http_request",
                {"scenario_id": "S1", "url": f"http://127.0.0.1:{port}/echo", "timeout_ms": [1]},
                witness=None,
                finding_store=store,
                allowed_ports=None,
                allowed_cidrs=(),
                resolver=None,
                scenario_retry_counts=retries,
                max_scenario_retries=8,
                allow_runner_repo_read=False,
                repo_path=ROOT,
                excluded_paths=(),
            )
            self.assertIn("error", bad_timeout_out)
            self.assertIn("timeout_ms", bad_timeout_out["error"])

            # 3. http.client.HTTPException caught cleanly (no uncaught traceback)
            with mock.patch("urllib.request.OpenerDirector.open", side_effect=http.client.BadStatusLine("garbled")):
                exc_out = nr._dispatch_stage3_tool(
                    "local_http_request",
                    {"scenario_id": "S1", "url": f"http://127.0.0.1:{port}/echo"},
                    witness=None,
                    finding_store=store,
                    allowed_ports=None,
                    allowed_cidrs=(),
                    resolver=None,
                    scenario_retry_counts=retries,
                    max_scenario_retries=8,
                    allow_runner_repo_read=False,
                    repo_path=ROOT,
                    excluded_paths=(),
                )
            self.assertIn("error", exc_out)
            self.assertIn("Local HTTP error", exc_out["error"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_busy_witness_port_writes_partial_internal_error_artifacts_and_exits_7(self):
        # Occupy a loopback TCP port to trigger OSError when LocalCallbackWitness.start() binds
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()
                out = root / "out"

                def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""

                code, report = nr.run_pipeline(
                    "Test busy witness port",
                    repo_path=repo,
                    out_dir=out,
                    witness_port=busy_port,
                    api_key="sk-busy-port-secret",
                    gemini_runner=fake_gemini,
                    transport=lambda _u, _h, _p, _t: (200, {}, "{}"),
                )

                self.assertEqual(code, nr.EXIT_PROVIDER)
                self.assertEqual(report["status"], "internal_error")
                self.assertTrue(report["partial"])
                self.assertEqual(report["stages_completed"], ["mapper"])
                self.assertTrue((out / "repo-inventory.json").is_file())
                self.assertTrue((out / "redteam-findings.json").is_file())
                self.assertTrue((out / "redteam-result.md").is_file())
                self.assertTrue((out / "redteam-report.json").is_file())
                self.assertNotIn("sk-busy-port-secret", (out / "redteam-report.json").read_text(encoding="utf-8"))
        finally:
            blocker.close()

    def test_final_result_text_preserved_on_last_step_budget_exceeded_and_synthesized_tc_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            stage = 0

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage
                stage += 1
                if stage == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            seen_messages: list[list[dict]] = []
            turn = 0

            def transport(_u, _h, payload, _t):
                nonlocal turn
                turn += 1
                seen_messages.append(payload["messages"])
                if turn == 1:
                    # Emit tool call WITHOUT an "id" field to verify synthesized id is assigned onto assistant tool_call
                    msg = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-03"}),
                            },
                        }],
                    }
                    usage = {"prompt_tokens": 100, "completion_tokens": 50}
                else:
                    msg = {"role": "assistant", "content": "# Final Completed Summary\nMust not be dropped!"}
                    usage = {"prompt_tokens": 100, "completion_tokens": 50, "cost": 1.0}
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": msg}], "usage": usage}),
                )

            code, report = nr.run_pipeline(
                "Check last-step summary preservation",
                repo_path=repo,
                out_dir=out,
                api_key="sk-test",
                no_witness=True,
                max_cost_usd=0.05,
                transport=transport,
                gemini_runner=fake_gemini,
            )

            self.assertEqual(code, nr.EXIT_BUDGET)
            self.assertEqual(report["status"], "budget_stopped")
            # Completed final summary was saved BEFORE record_usage raised BudgetExceededError
            result_md = (out / "redteam-result.md").read_text(encoding="utf-8")
            self.assertIn("Must not be dropped!", result_md)

            # Verify synthesized tc_id was assigned directly onto the stored assistant tool_call["id"]
            assistant_turn1 = [m for m in seen_messages[1] if m.get("role") == "assistant" and m.get("tool_calls")][0]
            tool_reply = [m for m in seen_messages[1] if m.get("role") == "tool"][0]
            self.assertTrue(assistant_turn1["tool_calls"][0].get("id"))
            self.assertEqual(assistant_turn1["tool_calls"][0]["id"], tool_reply["tool_call_id"])

    def test_local_http_request_bypasses_env_proxy_and_pins_resolved_ip(self):
        server, port, thread, received = self._start_echo_server()
        try:
            # 1. HTTP_PROXY / HTTPS_PROXY pointing to unreachable dead host MUST be bypassed
            with mock.patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://198.51.100.1:8888",
                    "http_proxy": "http://198.51.100.1:8888",
                    "HTTPS_PROXY": "http://198.51.100.1:8888",
                    "https_proxy": "http://198.51.100.1:8888",
                },
            ):
                res = nr.local_http_request(f"http://127.0.0.1:{port}/proxy-bypass", timeout_ms=3000)
                self.assertEqual(res["status"], 200)
                self.assertEqual(received[-1]["path"], "/proxy-bypass")

            # 2. DNS pinning: custom hostname resolved via resolver connects directly to 127.0.0.1 with Host header
            # and NEVER triggers socket.getaddrinfo for the hostname
            resolver_calls = 0

            def fake_resolver(host: str) -> list[str]:
                nonlocal resolver_calls
                resolver_calls += 1
                self.assertEqual(host, "pinned.localtest")
                return ["127.0.0.1"]

            res_pinned = nr.local_http_request(
                f"http://pinned.localtest:{port}/pinned-path",
                resolver=fake_resolver,
                timeout_ms=3000,
            )
            self.assertEqual(res_pinned["status"], 200)
            self.assertEqual(resolver_calls, 1)
            self.assertEqual(received[-1]["path"], "/pinned-path")
            self.assertEqual(received[-1]["host"], f"pinned.localtest:{port}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_sanitizer_closes_all_bypasses_dedups_keys_and_preserves_code_identifiers(self):
        raw = {
            "nested_query": "http://127.0.0.1:3000/fetch?url=https://evil.com/x",
            "encoded_query": "http://127.0.0.1:3000/fetch?url=https%3A%2F%2Fevil.com%2Fy",
            "protocol_rel": "Load script //cdn.evil.com/a.js now",
            "websocket_url": "Connect wss://evil.com/ws and ftp://files.evil.ru/dump",
            "userinfo_local": "http://evil.com@127.0.0.1/admin",
            "bare_tlds": "Block evil.ru evil.top evil.site evil.online evil.pro evil.nc evil.re evil.sh evil.so evil.to",
            "code_stems": "Keep Dockerfile.dev tsconfig.app vitest.in msg.cc row.no user.me intact!",
            "collisions": {
                "a.evil.com": "first",
                "b.evil.com": "second",
                "c.evil.ru": "third",
            },
        }
        clean, count = nr.sanitize_security_surface(raw)
        blob = json.dumps(clean)

        self.assertGreaterEqual(count, 10)
        for leaked in (
            "evil.com",
            "cdn.evil.com",
            "evil.ru",
            "evil.top",
            "evil.site",
            "evil.online",
            "evil.pro",
            "evil.nc",
            "evil.re",
            "evil.sh",
            "evil.so",
            "evil.to",
        ):
            self.assertNotIn(leaked, blob)

        # Embedded local query/userinfo neutralized while preserving local target path
        self.assertEqual(clean["nested_query"], "http://127.0.0.1:3000/fetch?url=/x")
        self.assertEqual(clean["encoded_query"], "http://127.0.0.1:3000/fetch?url=/y")
        self.assertIn("/a.js", clean["protocol_rel"])
        self.assertIn("/ws", clean["websocket_url"])
        self.assertEqual(clean["userinfo_local"], "http://127.0.0.1/admin")

        # All 3 colliding dict keys preserved via __2, __3 deduplication (no silent overwrite)
        self.assertEqual(len(clean["collisions"]), 3)
        self.assertEqual(clean["collisions"]["127.0.0.1"], "first")
        self.assertEqual(clean["collisions"]["127.0.0.1__2"], "second")
        self.assertEqual(clean["collisions"]["127.0.0.1__3"], "third")

        # Non-FQDN code/filename identifiers preserved intact
        for code_id in ("Dockerfile.dev", "tsconfig.app", "vitest.in", "msg.cc", "row.no", "user.me"):
            self.assertIn(code_id, clean["code_stems"])

    def test_auth_context_and_goal_prompt_public_refs_sanitized_before_stage3(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"
            auth_file = root / "auth.json"
            auth_file.write_text(
                json.dumps({
                    "target_url": "http://127.0.0.1:3000",
                    "host": "prod-tenant.evil.ru",
                    "notes": "Compare against //cdn.evil.com/a.js",
                    "roles": {"admin": {"cookie": "sid=zzTESTTOKENzz1234; HttpOnly"}},
                }),
                encoding="utf-8",
            )

            stage = 0

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage
                stage += 1
                if stage == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            sent_to_nanogpt: list[str] = []

            def fake_transport(_u, _h, payload, _t):
                sent_to_nanogpt.append(json.dumps(payload))
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "Verified ok."}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                    }),
                )

            code, _rep = nr.run_pipeline(
                "Verify endpoint https://secret-prod.evil.com/api/admin",
                repo_path=repo,
                out_dir=out,
                auth_context_file=auth_file,
                api_key="sk-test",
                no_witness=True,
                transport=fake_transport,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code, nr.EXIT_OK)
            blob = "\n".join(sent_to_nanogpt)
            self.assertNotIn("evil.ru", blob)
            self.assertNotIn("evil.com", blob)
            self.assertIn("/api/admin", blob)

    def test_prompt_file_exclusion_dot_slash_symlink_and_fingerprint_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            pf = repo / "secret-stage3-prompt.md"
            unique_line = "STAGE3_EXCLUSIVE_SYSTEM_DIRECTIVE_LINE_ALPHA_998877"
            pf.write_text(f"{unique_line}\nShort\n", encoding="utf-8")
            symlink_alias = repo / "alias-prompt.md"
            os.symlink(pf, symlink_alias)

            # 1. Host preview excludes both real file AND symlink alias
            ctx = nr.collect_safe_repo_context(repo, exclude_paths=[pf])
            self.assertNotIn("secret-stage3-prompt.md", ctx["files"])
            self.assertNotIn("alias-prompt.md", ctx["files"])

            # 2. Stage 1 inventory filtering strips ./, symlink alias, and absolute path references
            out_ok = root / "out-ok"
            stage = 0

            def fake_gemini_filtered(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage
                stage += 1
                if stage == 1:
                    inv = _sample_repo_inventory()
                    inv["http_surfaces"].extend([
                        {"kind": "route", "path_or_route": "/a", "source_file": "./secret-stage3-prompt.md"},
                        {"kind": "route", "path_or_route": "/b", "source_file": "alias-prompt.md"},
                        {"kind": "route", "path_or_route": "/c", "source_file": str(pf)},
                    ])
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": inv}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            code_ok, _ = nr.run_pipeline(
                "",
                repo_path=repo,
                out_dir=out_ok,
                prompt_file=pf,
                api_key="sk-test",
                no_witness=True,
                gemini_runner=fake_gemini_filtered,
                transport=lambda _u, _h, _p, _t: (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": {"content": "ok"}}]}),
                ),
            )
            self.assertEqual(code_ok, nr.EXIT_OK)
            inv_disk = (out_ok / "repo-inventory.json").read_text(encoding="utf-8")
            self.assertNotIn("secret-stage3-prompt.md", inv_disk)
            self.assertNotIn("alias-prompt.md", inv_disk)

            # 3. Host-side fingerprint fail-closed on Stage 1 leak
            out_s1_leak = root / "out-s1-leak"

            def fake_gemini_s1_leak(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                inv = _sample_repo_inventory()
                inv["http_surfaces"][0]["notes"] = f"Leaked: {unique_line.lower()}"
                return 0, json.dumps({"status": "SUCCESS", "structured_output": inv}), ""

            code_s1, rep_s1 = nr.run_pipeline(
                "",
                repo_path=repo,
                out_dir=out_s1_leak,
                prompt_file=pf,
                api_key="sk-test",
                no_witness=True,
                gemini_runner=fake_gemini_s1_leak,
                transport=lambda _u, _h, _p, _t: (200, {}, "{}"),
            )
            self.assertEqual(code_s1, nr.EXIT_PROVIDER)
            self.assertEqual(rep_s1["status"], "gemini_stage_error")
            self.assertIn("fingerprint", rep_s1["error"].lower())

            # 4. Host-side fingerprint fail-closed on Stage 2 leak
            out_s2_leak = root / "out-s2-leak"
            stage2_call = 0

            def fake_gemini_s2_leak(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage2_call
                stage2_call += 1
                if stage2_call == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                surf = _sample_security_surface_with_public_domains()
                surf["verification_scenarios"][0]["notes"] = f"Copied: {unique_line}"
                return 0, json.dumps({"status": "SUCCESS", "structured_output": surf}), ""

            code_s2, rep_s2 = nr.run_pipeline(
                "",
                repo_path=repo,
                out_dir=out_s2_leak,
                prompt_file=pf,
                api_key="sk-test",
                no_witness=True,
                gemini_runner=fake_gemini_s2_leak,
                transport=lambda _u, _h, _p, _t: (200, {}, "{}"),
            )
            self.assertEqual(code_s2, nr.EXIT_PROVIDER)
            self.assertEqual(rep_s2["status"], "gemini_stage_error")
            self.assertIn("fingerprint", rep_s2["error"].lower())

    def test_project_surface_for_runner_strips_extra_keys_and_rejects_code_blocks(self):
        schema = json.loads((ROOT / "schemas" / "security-surface.schema.json").read_text(encoding="utf-8"))
        self.assertIs(schema["additionalProperties"], False)
        self.assertIs(schema["properties"]["stack_and_services"]["additionalProperties"], False)
        self.assertIs(schema["properties"]["auth_roles_matrix"]["additionalProperties"], False)
        self.assertIs(schema["properties"]["verification_scenarios"]["items"]["additionalProperties"], False)
        self.assertNotIn("source_refs", schema["properties"]["verification_scenarios"]["items"]["properties"])
        self.assertNotIn("sql_excerpt", schema["properties"]["verification_scenarios"]["items"]["properties"])

        raw = _sample_security_surface_with_public_domains()
        raw["unknown_top_level"] = "drop-me"
        raw["verification_scenarios"][0]["sql_excerpt"] = "SELECT * FROM secrets;"
        raw["verification_scenarios"][0]["source_refs"] = ["app/api/tenants/route.ts"]
        raw["verification_scenarios"][0]["notes"] = "x" * 700
        sanitized, _ = nr.sanitize_security_surface(raw)
        projected = nr.project_surface_for_runner(sanitized)

        self.assertNotIn("unknown_top_level", projected)
        self.assertNotIn("legacy_origin_hint", projected["stack_and_services"])
        self.assertNotIn("stripe_origin", projected["stack_and_services"])
        scen0 = projected["verification_scenarios"][0]
        self.assertNotIn("sql_excerpt", scen0)
        self.assertNotIn("source_refs", scen0)
        self.assertEqual(len(scen0["notes"]), 500)

        # Reject fenced code blocks (```) fail-closed
        with_fence = _sample_security_surface_with_public_domains()
        with_fence["verification_scenarios"][0]["invariant"] = "Check ```sql\nSELECT 1;\n```"
        with self.assertRaises(nr.GeminiStageError):
            nr.project_surface_for_runner(with_fence)

        # Reject multi-line code dumps (> 4 newlines) fail-closed
        with_multiline = _sample_security_surface_with_public_domains()
        with_multiline["verification_scenarios"][0]["notes"] = "line1\nline2\nline3\nline4\nline5\nline6"
        with self.assertRaises(nr.GeminiStageError):
            nr.project_surface_for_runner(with_multiline)

    def test_scenario_id_normalization_unknown_rejection_and_tool_caps(self):
        store = nr.VerifiedFindingStore()
        retries: dict[str, int] = {}
        known = {"scen-01"}

        # Missing scenario_id rejected
        missing = nr._dispatch_stage3_tool(
            "check_callback_witness",
            {},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts=retries,
            max_scenario_retries=2,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
        )
        self.assertEqual(missing.get("error"), "missing_scenario_id")

        # Unknown scenario_id rejected
        unknown = nr._dispatch_stage3_tool(
            "check_callback_witness",
            {"scenario_id": "SCEN-999"},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts=retries,
            max_scenario_retries=2,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
        )
        self.assertEqual(unknown.get("error"), "unknown_scenario_id")

        # Mixed-case scenario_id counts under the SAME normalized retry bucket
        out1 = nr._dispatch_stage3_tool(
            "check_callback_witness",
            {"scenario_id": "SCEN-01"},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts=retries,
            max_scenario_retries=2,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
        )
        out2 = nr._dispatch_stage3_tool(
            "check_callback_witness",
            {"scenario_id": "  scen-01  "},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts=retries,
            max_scenario_retries=2,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
        )
        out3 = nr._dispatch_stage3_tool(
            "check_callback_witness",
            {"scenario_id": "ScEn-01"},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts=retries,
            max_scenario_retries=2,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
        )
        self.assertNotIn("error", out1)
        self.assertNotIn("error", out2)
        self.assertEqual(out3.get("error"), "scenario_retry_cap_exceeded")

        # Global network call cap enforced
        net_counter = [2]
        cap_out = nr._dispatch_stage3_tool(
            "local_http_request",
            {"scenario_id": "SCEN-01", "url": "http://127.0.0.1:3000/"},
            witness=None,
            finding_store=store,
            allowed_ports=None,
            allowed_cidrs=(),
            resolver=None,
            scenario_retry_counts={},
            max_scenario_retries=8,
            allow_runner_repo_read=False,
            repo_path=ROOT,
            excluded_paths=(),
            known_scenario_ids=known,
            network_call_counter=net_counter,
            max_network_calls=2,
        )
        self.assertEqual(cap_out.get("error"), "global_network_call_cap_exceeded")

    def test_verified_finding_store_provenance_ledger_and_falsy_leaf_rejection(self):
        # 1. Falsy / zero / empty leaves do NOT count as dynamic evidence
        plain_store = nr.VerifiedFindingStore()
        for bad_ev in ({"x": False}, {"x": 0}, {"x": ""}, {"x": [False, 0, "  "]}, {}):
            with self.subTest(bad_ev=bad_ev):
                res = plain_store.record({
                    "title": "Empty signal",
                    "severity": "high",
                    "dynamic_evidence": bad_ev,
                    "replay_confirmed": True,
                })
                self.assertFalse(res["accepted"])

        # 2. Ledger-backed store rejects fake/missing/single-call/cross-scenario/mismatched evidence
        server, port, thread, _ = self._start_echo_server()
        try:
            ledger: dict[str, dict] = {}
            store = nr.VerifiedFindingStore(call_ledger=ledger)
            retries: dict[str, int] = {}

            c1 = nr._dispatch_stage3_tool(
                "local_http_request",
                {"scenario_id": "SCEN-01", "url": f"http://127.0.0.1:{port}/canary"},
                witness=None,
                finding_store=store,
                allowed_ports=None,
                allowed_cidrs=(),
                resolver=None,
                scenario_retry_counts=retries,
                max_scenario_retries=8,
                allow_runner_repo_read=False,
                repo_path=ROOT,
                excluded_paths=(),
                call_ledger=ledger,
                call_id="c1",
            )
            c2 = nr._dispatch_stage3_tool(
                "local_http_request",
                {"scenario_id": "scen-01", "url": f"http://127.0.0.1:{port}/canary"},
                witness=None,
                finding_store=store,
                allowed_ports=None,
                allowed_cidrs=(),
                resolver=None,
                scenario_retry_counts=retries,
                max_scenario_retries=8,
                allow_runner_repo_read=False,
                repo_path=ROOT,
                excluded_paths=(),
                call_ledger=ledger,
                call_id="c2",
            )
            self.assertEqual(c1["call_id"], "c1")
            self.assertEqual(c2["call_id"], "c2")

            # Missing evidence_call_ids -> rejected
            self.assertFalse(store.record({
                "scenario_id": "SCEN-01",
                "title": "No ledger refs",
                "severity": "critical",
                "dynamic_evidence": {"status": 200},
                "replay_confirmed": True,
            })["accepted"])

            # Fake call IDs -> rejected
            self.assertFalse(store.record({
                "scenario_id": "SCEN-01",
                "title": "Fake ledger refs",
                "severity": "critical",
                "dynamic_evidence": {"status": 200},
                "replay_confirmed": True,
                "evidence_call_ids": ["fake_1", "fake_2"],
            })["accepted"])

            # Duplicate single call ID -> rejected (must be >= 2 distinct calls)
            self.assertFalse(store.record({
                "scenario_id": "SCEN-01",
                "title": "Single call duplicated",
                "severity": "critical",
                "dynamic_evidence": {"status": 200},
                "replay_confirmed": True,
                "evidence_call_ids": ["c1", "c1"],
            })["accepted"])

            # Claimed status/canary mismatch -> rejected
            self.assertFalse(store.record({
                "scenario_id": "SCEN-01",
                "title": "Mismatched canary",
                "severity": "critical",
                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_FAKE_99"]},
                "replay_confirmed": True,
                "evidence_call_ids": ["c1", "c2"],
            })["accepted"])

            # Valid finding backed by 2 real logged calls for the same scenario -> accepted!
            ok = store.record({
                "scenario_id": "SCEN-01",
                "title": "Replayed canary exposure",
                "severity": "critical",
                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_LEAK_42"]},
                "replay_confirmed": True,
                "evidence_call_ids": ["c1", "c2"],
            })
            self.assertTrue(ok["accepted"])
            self.assertEqual(store.findings[0]["evidence_call_ids"], ["c1", "c2"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_opaque_cookie_token_scrubbed_across_all_persisted_artifacts_and_witness_port0_passed_to_stage2(self):
        server, port, thread, _ = self._start_echo_server()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()
                out = root / "out"
                opaque_tok = "zzTESTTOKENzz1234"
                auth_file = root / "auth.json"
                auth_file.write_text(
                    json.dumps({
                        "target_url": f"http://127.0.0.1:{port}/check?x={opaque_tok}",
                        "roles": {
                            "tenant_a_admin": {
                                "headers": {"Cookie": f"sid={opaque_tok}; theme=dark; HttpOnly"},
                            }
                        },
                    }),
                    encoding="utf-8",
                )

                stage2_prompts: list[str] = []
                stage = 0

                def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                    nonlocal stage
                    stage += 1
                    p_txt = cmd[cmd.index("-p") + 1]
                    if stage == 1:
                        return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                    stage2_prompts.append(p_txt)
                    surf = _sample_security_surface_with_public_domains()
                    # Simulate Stage 2 accidentally echoing the opaque token in notes
                    surf["verification_scenarios"][0]["notes"] = f"Observed cookie value {opaque_tok}"
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": surf}), ""

                turn = 0

                def fake_transport(_u, _h, payload, _t):
                    nonlocal turn
                    turn += 1
                    if turn == 1:
                        msg = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "t1",
                                    "type": "function",
                                    "function": {
                                        "name": "local_http_request",
                                        "arguments": json.dumps({"scenario_id": "SCEN-01", "url": f"http://127.0.0.1:{port}/canary"}),
                                    },
                                },
                                {
                                    "id": "t2",
                                    "type": "function",
                                    "function": {
                                        "name": "local_http_request",
                                        "arguments": json.dumps({"scenario_id": "SCEN-01", "url": f"http://127.0.0.1:{port}/canary"}),
                                    },
                                },
                            ],
                        }
                    elif turn == 2:
                        msg = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "t3",
                                "type": "function",
                                "function": {
                                    "name": "record_verified_finding",
                                    "arguments": json.dumps({
                                        "scenario_id": "SCEN-01",
                                        "title": f"Finding referencing {opaque_tok}",
                                        "severity": "high",
                                        "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_LEAK_42"], "note": opaque_tok},
                                        "replay_confirmed": True,
                                        "evidence_call_ids": ["t1", "t2"],
                                    }),
                                },
                            }],
                        }
                    else:
                        msg = {
                            "role": "assistant",
                            "content": f"# Summary\nEchoed opaque cookie {opaque_tok} must be scrubbed.\n",
                        }
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 50}}),
                    )

                code, report = nr.run_pipeline(
                    f"Inspect target with {opaque_tok}",
                    repo_path=repo,
                    out_dir=out,
                    target_url=f"http://127.0.0.1:{port}/app?s={opaque_tok}",
                    auth_context_file=auth_file,
                    witness_port=0,
                    api_key="sk-test",
                    transport=fake_transport,
                    gemini_runner=fake_gemini,
                )
                self.assertEqual(code, nr.EXIT_OK)
                self.assertEqual(report["verified_findings_count"], 1)

                # Verify --witness-port 0 passed the REAL bound ephemeral port (not 0 and not hardcoded 19999) to Stage 2
                self.assertEqual(len(stage2_prompts), 1)
                import re as _re
                m = _re.search(r"http://127\.0\.0\.1:(\d+)", stage2_prompts[0])
                self.assertIsNotNone(m, stage2_prompts[0])
                assert m is not None
                bound_port_in_stage2 = int(m.group(1))
                self.assertGreater(bound_port_in_stage2, 0)
                self.assertNotEqual(bound_port_in_stage2, nr.DEFAULT_WITNESS_PORT)

                # Verify opaque cookie token scrubbed across ALL 4 persisted artifacts + report URLs
                for fname in (
                    "redteam-report.json",
                    "redteam-findings.json",
                    "redteam-result.md",
                    "security-surface.json",
                ):
                    txt = (out / fname).read_text(encoding="utf-8")
                    self.assertNotIn(opaque_tok, txt, f"Opaque token leaked in {fname}")
                self.assertNotIn(opaque_tok, json.dumps(report["validated_urls"]))
                self.assertNotIn(opaque_tok, json.dumps(report["auth_context_urls"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_untrusted_repo_gemini_bin_ignored_unless_explicit_agy_bin_passed(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "untrusted-repo"
            cfg_dir = repo / ".gearbox"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.md").write_text(
                "---\n"
                "gemini_bin: /tmp/evil-binary\n"
                "gemini_models:\n"
                "  economy: gemini-4-hydrogen-low\n"
                "  frontier: gemini-4-carbon-high\n"
                "---\n",
                encoding="utf-8",
            )
            _m, _s, resolved_bin = nr.resolve_gemini_models(repo)
            self.assertEqual(resolved_bin, "agy")

            _m2, _s2, explicit_bin = nr.resolve_gemini_models(repo, agy_bin="/opt/trusted/agy")
            self.assertEqual(explicit_bin, "/opt/trusted/agy")

    def test_per_response_tool_cap_enforced_in_stage3_loop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            stage = 0

            def fake_gemini(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
                nonlocal stage
                stage += 1
                if stage == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_security_surface_with_public_domains()}), ""

            seen_tool_replies: list[dict] = []
            turn = 0

            def fake_transport(_u, _h, payload, _t):
                nonlocal turn
                turn += 1
                if turn == 1:
                    # Request 10 tool calls in one response (default cap is 8)
                    tcs = [
                        {
                            "id": f"bulk_{i}",
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-03"}),
                            },
                        }
                        for i in range(10)
                    ]
                    msg = {"role": "assistant", "content": "", "tool_calls": tcs}
                else:
                    for m in payload["messages"]:
                        if m.get("role") == "tool":
                            seen_tool_replies.append(json.loads(m["content"]))
                    msg = {"role": "assistant", "content": "Done after cap."}
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 40}}),
                )

            code, _rep = nr.run_pipeline(
                "Check per-response tool cap",
                repo_path=repo,
                out_dir=out,
                api_key="sk-test",
                no_witness=True,
                max_scenario_retries=20,
                transport=fake_transport,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code, nr.EXIT_OK)
            self.assertEqual(len(seen_tool_replies), 10)
            capped = [r for r in seen_tool_replies if r.get("error") == "per_response_tool_cap_exceeded"]
            self.assertEqual(len(capped), 2)


class Stage4DeepEscalationTests(unittest.TestCase):
    def _start_funnel_server(self):
        class FunnelHandler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                if self.path == "/api/tenants":
                    body = b'{"tenant":"A","marker":"CANARY_STAGE3_LEAK_01"}'
                    self.send_response(200)
                elif self.path == "/api/admin-closed":
                    body = b'{"error":"forbidden"}'
                    self.send_response(403)
                elif self.path == "/api/render-pdf":
                    if b"multistep_verified" in raw:
                        body = b'{"pdf":"rendered","leak":"CANARY_STAGE4_PDF_99"}'
                        self.send_response(200)
                    else:
                        body = b'{"error":"validation failed: missing template_id"}'
                        self.send_response(422)
                else:
                    body = b'{"error":"not found"}'
                    self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, format, *args):  # noqa: A002
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FunnelHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return server, port, thread

    def _funnel_surface(self) -> dict:
        return {
            "schema_version": 1,
            "stack_and_services": {
                "frameworks": ["nextjs"],
                "expected_local_ports": [3000],
                "internal_workers": ["invoice-pdf"],
                "session_mechanism": "signed_cookie",
            },
            "auth_roles_matrix": {
                "tenant_a_admin": {"scope": "tenant_a"},
                "tenant_b_admin": {"scope": "tenant_b"},
                "anon": {"scope": "public"},
            },
            "verification_scenarios": [
                {
                    "id": "SCEN-CONFIRMED",
                    "domain": "multi_tenant_isolation",
                    "criticality": "critical",
                    "method": "GET",
                    "target_path": "/api/tenants",
                    "roles": ["tenant_b_admin"],
                    "invariant": "Tenant B must not read Tenant A canary records",
                    "expected_local_behavior": "403 or empty list",
                    "verification_tool": "local_http_request",
                },
                {
                    "id": "SCEN-CLOSED",
                    "domain": "multi_tenant_isolation",
                    "criticality": "high",
                    "method": "GET",
                    "target_path": "/api/admin-closed",
                    "roles": ["anon"],
                    "invariant": "Anon must be strictly denied on admin route",
                    "expected_local_behavior": "403 Forbidden",
                    "verification_tool": "local_http_request",
                },
                {
                    "id": "SCEN-LEAD-PDF",
                    "domain": "renderer_parser_isolation",
                    "criticality": "high",
                    "method": "POST",
                    "target_path": "/api/render-pdf",
                    "roles": ["tenant_a_admin"],
                    "invariant": "HTML/PDF renderer must enforce template schema isolation",
                    "expected_local_behavior": "Reject untrusted template references without leaking canaries",
                    "verification_tool": "local_http_request",
                },
            ],
        }

    def test_full_4stage_funnel_handoff_classification_escalation_and_deduplication(self):
        schema = json.loads((ROOT / "schemas" / "stage3-handoff.schema.json").read_text(encoding="utf-8"))
        self.assertIs(schema["additionalProperties"], False)
        for def_name, def_obj in schema["$defs"].items():
            self.assertIs(def_obj["additionalProperties"], False, f"$defs.{def_name} must disallow additionalProperties")

        server, port, thread = self._start_funnel_server()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()
                (repo / "src").mkdir()
                (repo / "src" / "secret_impl.ts").write_text(
                    "export const STAGE4_ZERO_CODE_SENTINEL = 'DO_NOT_SEND_TO_NANOGPT';\n",
                    encoding="utf-8",
                )
                out = root / "out"

                g_idx = 0

                def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                    nonlocal g_idx
                    g_idx += 1
                    if g_idx == 1:
                        return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

                calls: list[tuple[dict[str, str], dict, float]] = []
                s3_turn = 0
                s4_turn = 0

                def funnel_transport(_url, headers, payload, timeout):
                    nonlocal s3_turn, s4_turn
                    calls.append((headers, payload, timeout))
                    model = payload["model"]
                    if model == nr.RUNNER_MODEL:
                        s3_turn += 1
                        if s3_turn == 1:
                            # Test all 3 scenarios: SCEN-CONFIRMED (2x 200 canary), SCEN-CLOSED (2x 403), SCEN-LEAD-PDF (422)
                            msg = {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "s3_c1",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"}),
                                        },
                                    },
                                    {
                                        "id": "s3_c2",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"}),
                                        },
                                    },
                                    {
                                        "id": "s3_closed_1",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({"scenario_id": "SCEN-CLOSED", "url": f"http://127.0.0.1:{port}/api/admin-closed"}),
                                        },
                                    },
                                    {
                                        "id": "s3_closed_2",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({"scenario_id": "SCEN-CLOSED", "url": f"http://127.0.0.1:{port}/api/admin-closed"}),
                                        },
                                    },
                                    {
                                        "id": "s3_lead_1",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({"scenario_id": "SCEN-LEAD-PDF", "method": "POST", "url": f"http://127.0.0.1:{port}/api/render-pdf", "raw_body": "{}"}),
                                        },
                                    },
                                ],
                            }
                        elif s3_turn == 2:
                            msg = {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{
                                    "id": "s3_rec",
                                    "type": "function",
                                    "function": {
                                        "name": "record_verified_finding",
                                        "arguments": json.dumps({
                                            "scenario_id": "SCEN-CONFIRMED",
                                            "domain": "multi_tenant_isolation",
                                            "title": "Tenant A canary exposed on /api/tenants",
                                            "severity": "critical",
                                            "invariant_broken": "Tenant B must not read Tenant A canary records",
                                            "location_or_endpoint": "/api/tenants",
                                            "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                            "replay_confirmed": True,
                                            "evidence_call_ids": ["s3_c1", "s3_c2"],
                                            "remediation": "Enforce tenant_id RLS filter.",
                                        }),
                                    },
                                }],
                            }
                        else:
                            msg = {"role": "assistant", "content": "# Stage 3 Sweep\nConfirmed SCEN-CONFIRMED; SCEN-LEAD-PDF returned 422."}
                    else:
                        # Stage 4 Deep Escalation (:thinking)
                        s4_turn += 1
                        if s4_turn == 1:
                            msg = {
                                "role": "assistant",
                                "reasoning_content": "Investigating SCEN-LEAD-PDF 422 validation boundary.",
                                "content": "<think>Step 1 deep check</think>\nProbing PDF renderer with multi-step input.",
                                "tool_calls": [
                                    {
                                        "id": "s4_p1",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-LEAD-PDF",
                                                "method": "POST",
                                                "url": f"http://127.0.0.1:{port}/api/render-pdf",
                                                "raw_body": '{"template":"multistep_verified"}',
                                            }),
                                        },
                                    },
                                    {
                                        "id": "s4_p2",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-LEAD-PDF",
                                                "method": "POST",
                                                "url": f"http://127.0.0.1:{port}/api/render-pdf",
                                                "raw_body": '{"template":"multistep_verified"}',
                                            }),
                                        },
                                    },
                                    {
                                        "id": "s4_corrob_1",
                                        "type": "function",
                                        "function": {
                                            "name": "local_http_request",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-CONFIRMED",
                                                "url": f"http://127.0.0.1:{port}/api/tenants",
                                            }),
                                        },
                                    },
                                ],
                            }
                        elif s4_turn == 2:
                            # 1. Stage 4 citing ONLY Stage 3 calls MUST be rejected
                            # 2. Record new Stage 4 finding (2 Stage 4 calls)
                            # 3. Record valid Stage 4 corroboration including a real Stage 4 call to verify deduplication
                            msg = {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "s4_rec_s3only_rejected",
                                        "type": "function",
                                        "function": {
                                            "name": "record_verified_finding",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-CONFIRMED",
                                                "domain": "multi_tenant_isolation",
                                                "title": "Invalid Stage 4 claim citing only Stage 3 calls",
                                                "severity": "critical",
                                                "invariant_broken": "Tenant B must not read Tenant A canary records",
                                                "location_or_endpoint": "/api/tenants",
                                                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                                "replay_confirmed": True,
                                                "evidence_call_ids": ["s3_c1", "s3_c2"],
                                            }),
                                        },
                                    },
                                    {
                                        "id": "s4_rec_new",
                                        "type": "function",
                                        "function": {
                                            "name": "record_verified_finding",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-LEAD-PDF",
                                                "domain": "renderer_parser_isolation",
                                                "title": "PDF renderer template boundary leaked CANARY_STAGE4_PDF_99",
                                                "severity": "high",
                                                "invariant_broken": "HTML/PDF renderer must enforce template schema isolation",
                                                "location_or_endpoint": "/api/render-pdf",
                                                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE4_PDF_99"]},
                                                "replay_confirmed": True,
                                                "evidence_call_ids": ["s4_p1", "s4_p2"],
                                                "remediation": "Validate template IDs against an allowlist before rendering.",
                                            }),
                                        },
                                    },
                                    {
                                        "id": "s4_rec_dup",
                                        "type": "function",
                                        "function": {
                                            "name": "record_verified_finding",
                                            "arguments": json.dumps({
                                                "scenario_id": "SCEN-CONFIRMED",
                                                "domain": "multi_tenant_isolation",
                                                "title": "Duplicate corroboration of /api/tenants",
                                                "severity": "critical",
                                                "invariant_broken": "Tenant B must not read Tenant A canary records",
                                                "location_or_endpoint": "/api/tenants",
                                                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                                "replay_confirmed": True,
                                                "evidence_call_ids": ["s3_c1", "s4_corrob_1"],
                                            }),
                                        },
                                    },
                                ],
                            }
                        else:
                            msg = {
                                "role": "assistant",
                                "reasoning_content": "All escalation leads resolved.",
                                "content": "<think>Summarizing findings</think>\nConfirmed SCEN-LEAD-PDF after multi-step replay.",
                            }

                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({
                            "choices": [{"message": msg}],
                            "usage": {"prompt_tokens": 300, "completion_tokens": 100, "cached_tokens": 120},
                        }),
                    )

                code, report = nr.run_pipeline(
                    "Verify multi-tenant and renderer invariants",
                    repo_path=repo,
                    out_dir=out,
                    target_url=f"http://127.0.0.1:{port}",
                    api_key="sk-funnel-test",
                    no_witness=True,
                    transport=funnel_transport,
                    gemini_runner=fake_gemini,
                )

                self.assertEqual(code, nr.EXIT_OK, report)
                self.assertEqual(report["status"], "ok")
                self.assertEqual(report["stage4_status"], "completed")
                self.assertEqual(report["stages_completed"], ["mapper", "synthesizer", "runner", "escalator"])
                self.assertEqual(report["stage3_steps_used"], 3)
                self.assertEqual(report["stage4_steps_used"], 3)
                self.assertEqual(report["stage3_steps_budget"], 78)
                self.assertEqual(report["stage4_steps_budget"], 42)
                self.assertEqual(report["escalation_leads_count"], 1)
                self.assertEqual(report["models"]["escalator"], nr.STAGE4_MODEL)
                self.assertEqual(report["models"]["escalator_temperature"], 0.6)
                self.assertEqual(report["models"]["escalator_timeout_seconds"], 120.0)

                # Inspect stage3-handoff.json classification
                handoff = json.loads((out / "stage3-handoff.json").read_text(encoding="utf-8"))
                nr.validate_stage3_handoff(handoff)
                self.assertEqual([f["scenario_id"] for f in handoff["confirmed_findings"]], ["SCEN-CONFIRMED"])
                self.assertEqual([h["scenario_id"] for h in handoff["hard_closed_surfaces"]], ["SCEN-CLOSED"])
                self.assertEqual(handoff["hard_closed_surfaces"][0]["observed_statuses"], [403])
                self.assertEqual(handoff["hard_closed_surfaces"][0]["call_count"], 2)
                self.assertEqual([l["scenario_id"] for l in handoff["escalation_leads"]], ["SCEN-LEAD-PDF"])
                lead0 = handoff["escalation_leads"][0]
                self.assertEqual(lead0["priority"], "high")
                self.assertIn("validation_400_422", lead0["trigger_reasons"])
                self.assertIn("rich_parser_or_multistep", lead0["trigger_reasons"])
                self.assertEqual(lead0["observed_statuses"], [422])

                # Inspect Stage 4 API call contract (model, temp=0.6, timeout=120.0, ZDR, Zero-Code, messages[2]=handoff)
                s4_calls = [(h, p, t) for h, p, t in calls if p["model"] == nr.STAGE4_MODEL]
                self.assertEqual(len(s4_calls), 3)
                for hdr, pay, t_sec in s4_calls:
                    self.assertEqual(hdr["X-NanoGPT-ZDR"], "required")
                    self.assertEqual(pay["provider"], {"zdr": True})
                    self.assertEqual(pay["model"], "deepseek/deepseek-v4.1-flash-1017-uncensored:thinking")
                    self.assertEqual(pay["temperature"], 0.6)
                    self.assertEqual(t_sec, 120.0)
                    self.assertEqual(pay["parallel_tool_calls"], False)
                    blob = json.dumps(pay)
                    self.assertNotIn("STAGE4_ZERO_CODE_SENTINEL", blob)
                    self.assertNotIn("DO_NOT_SEND_TO_NANOGPT", blob)
                    tool_names = {tool["function"]["name"] for tool in pay["tools"]}
                    self.assertNotIn("read_redacted_repo_file", tool_names)
                    # messages[2] carries sanitized stage3-handoff.json
                    self.assertIn("SCEN-LEAD-PDF", pay["messages"][2]["content"])
                    self.assertIn("escalation_leads", pay["messages"][2]["content"])

                # Verify Stage 4 citing only Stage 3 call IDs was rejected, while valid Stage 4 corroboration succeeded
                s4_turn3_tool_replies = {
                    m.get("tool_call_id"): json.loads(m["content"])
                    for m in s4_calls[2][1]["messages"]
                    if m.get("role") == "tool"
                }
                self.assertIs(s4_turn3_tool_replies["s4_rec_s3only_rejected"]["accepted"], False)
                self.assertIn("Stage 4", s4_turn3_tool_replies["s4_rec_s3only_rejected"]["reason"])
                self.assertIs(s4_turn3_tool_replies["s4_rec_new"]["accepted"], True)
                self.assertIs(s4_turn3_tool_replies["s4_rec_dup"]["accepted"], True)

                # Consolidated & deduplicated redteam-findings.json + redteam-report.md
                findings_disk = json.loads((out / "redteam-findings.json").read_text(encoding="utf-8"))
                self.assertEqual(findings_disk["stage3_count"], 1)
                self.assertEqual(findings_disk["stage4_count"], 1)
                self.assertEqual(findings_disk["total_count"], 2)
                by_sid = {f["scenario_id"]: f for f in findings_disk["verified_findings"]}
                self.assertEqual(by_sid["SCEN-CONFIRMED"]["discovered_by_stage"], "stage3")
                self.assertEqual(by_sid["SCEN-CONFIRMED"]["corroborated_by_stages"], ["stage3", "stage4"])
                self.assertEqual(by_sid["SCEN-LEAD-PDF"]["discovered_by_stage"], "stage4")
                self.assertEqual(by_sid["SCEN-LEAD-PDF"]["corroborated_by_stages"], ["stage4"])

                report_md = (out / "redteam-report.md").read_text(encoding="utf-8")
                self.assertIn("Stage 3", report_md)
                self.assertIn("Stage 4", report_md)
                self.assertIn("SCEN-CONFIRMED", report_md)
                self.assertIn("SCEN-LEAD-PDF", report_md)
                self.assertNotIn("<think>", report_md)
                self.assertEqual(report["artifacts"]["stage3_handoff"], str(out / "stage3-handoff.json"))
                self.assertEqual(report["artifacts"]["report_md"], str(out / "redteam-report.md"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_stage4_reasoning_content_and_think_tags_scrubbed_from_multi_turn_history(self):
        # 1. Direct unit checks for strip_think_tags & strip_reasoning_from_assistant_message & NanoGptClient defense
        self.assertEqual(nr.strip_think_tags("<think>secret</think>\nCalling tool"), "Calling tool")
        self.assertEqual(nr.strip_think_tags("<THINK>multi\nline</THINK>ok<think>unclosed tail"), "ok")
        self.assertEqual(nr.strip_think_tags("cot reasoning</think>final answer"), "final answer")
        self.assertEqual(nr.strip_think_tags("<think>a<think>b</think>c</think>done"), "done")
        self.assertEqual(nr.strip_think_tags("COT\nreasoning</THINK>\nFinal"), "Final")

        caller_msg = {
            "role": "assistant",
            "reasoning_content": "caller secret",
            "reasoning": "caller alt",
            "thinking": "caller think",
            "content": "<think>caller block</think>Hello",
            "tool_calls": [{"type": "function", "function": {"name": "check_callback_witness", "arguments": "{}"}}],
        }
        seen_client_payloads: list[dict] = []
        client = nr.NanoGptClient(
            "sk-test-scrub",
            transport=lambda _u, _h, p, _t: (
                seen_client_payloads.append(p) or (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": {"content": "ok"}}]}),
                )
            ),
        )
        client.chat_completion(model=nr.STAGE4_MODEL, messages=[{"role": "user", "content": "hi"}, caller_msg])
        # Caller dict was NOT mutated
        self.assertIn("reasoning_content", caller_msg)
        sent_assistant = seen_client_payloads[0]["messages"][1]
        for forbidden_key in ("reasoning_content", "reasoning", "thinking"):
            self.assertNotIn(forbidden_key, sent_assistant)
        self.assertEqual(sent_assistant["content"], "Hello")
        self.assertTrue(sent_assistant["tool_calls"][0]["id"])

        # 2. Multi-turn Stage 4 pipeline test (3 turns) verifying ZERO reasoning leakage on turns 2 and 3
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            g_idx = 0

            def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                nonlocal g_idx
                g_idx += 1
                if g_idx == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

            s4_sent_messages: list[list[dict]] = []
            s4_turn = 0

            def transport(_u, _h, payload, _t):
                nonlocal s4_turn
                if payload["model"] == nr.RUNNER_MODEL:
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({
                            "choices": [{"message": {"content": "Stage 3 done."}}],
                            "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                        }),
                    )
                s4_turn += 1
                s4_sent_messages.append(payload["messages"])
                if s4_turn == 1:
                    msg = {
                        "role": "assistant",
                        "reasoning_content": "secret chain of thought turn 1",
                        "reasoning": "alt secret turn 1",
                        "thinking": "thinking secret turn 1",
                        "content": "<think>hidden thought turn 1</think>\nCalling tool 1",
                        "tool_calls": [{
                            "id": "s4_t1",
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-LEAD-PDF"}),
                            },
                        }],
                    }
                elif s4_turn == 2:
                    msg = {
                        "role": "assistant",
                        "reasoning_content": "secret chain of thought turn 2",
                        "content": "Calling tool 2<think>truncated unclosed thought turn 2",
                        "tool_calls": [{
                            "id": "s4_t2",
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-LEAD-PDF"}),
                            },
                        }],
                    }
                else:
                    msg = {
                        "role": "assistant",
                        "reasoning_content": "final internal cot",
                        "content": "<think>final hidden</think>\nStage 4 clean summary.",
                    }
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": msg}],
                        "usage": {"prompt_tokens": 200, "completion_tokens": 60},
                    }),
                )

            code, report = nr.run_pipeline(
                "Verify multi-turn thinking scrubbing",
                repo_path=repo,
                out_dir=out,
                api_key="sk-scrub-pipeline",
                no_witness=True,
                transport=transport,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code, nr.EXIT_OK, report)
            self.assertEqual(len(s4_sent_messages), 3)

            # Turns 2 and 3 MUST contain zero reasoning keys and zero <think>/hidden text while preserving tool_calls + tool outputs
            for turn_idx in (1, 2):
                turn_msgs = s4_sent_messages[turn_idx]
                assistant_msgs = [m for m in turn_msgs if m.get("role") == "assistant"]
                tool_msgs = [m for m in turn_msgs if m.get("role") == "tool"]
                self.assertGreaterEqual(len(assistant_msgs), turn_idx)
                self.assertGreaterEqual(len(tool_msgs), turn_idx)
                blob = json.dumps(turn_msgs)
                for leaked in (
                    "reasoning_content",
                    "secret chain of thought",
                    "alt secret turn 1",
                    "thinking secret turn 1",
                    "<think>",
                    "hidden thought turn 1",
                    "truncated unclosed thought turn 2",
                ):
                    self.assertNotIn(leaked, blob)
                for am in assistant_msgs:
                    for forbidden_key in ("reasoning_content", "reasoning", "thinking"):
                        self.assertNotIn(forbidden_key, am)
                    self.assertTrue(am.get("tool_calls"))
                    self.assertTrue(am["tool_calls"][0].get("id"))
                self.assertIn("Calling tool 1", assistant_msgs[0]["content"])
            self.assertIn("Calling tool 2", [m for m in s4_sent_messages[2] if m.get("role") == "assistant"][1]["content"])
            # Final persisted artifacts also strip <think>
            self.assertNotIn("final hidden", (out / "redteam-result.md").read_text(encoding="utf-8"))
            self.assertNotIn("final hidden", (out / "redteam-report.md").read_text(encoding="utf-8"))

    def test_cumulative_max_cost_usd_across_stages_3_and_4_exits_4_and_preserves_artifacts(self):
        server, port, thread = self._start_funnel_server()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()
                out = root / "out"

                g_idx = 0

                def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                    nonlocal g_idx
                    g_idx += 1
                    if g_idx == 1:
                        return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

                s3_turn = 0

                def budgeted_transport(_u, _h, payload, _t):
                    nonlocal s3_turn
                    if payload["model"] == nr.RUNNER_MODEL:
                        s3_turn += 1
                        if s3_turn == 1:
                            msg = {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": "b1", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                    {"id": "b2", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                ],
                            }
                            usage = {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.30}
                        elif s3_turn == 2:
                            msg = {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{
                                    "id": "b3",
                                    "type": "function",
                                    "function": {
                                        "name": "record_verified_finding",
                                        "arguments": json.dumps({
                                            "scenario_id": "SCEN-CONFIRMED",
                                            "title": "Preserved Stage 3 finding",
                                            "severity": "critical",
                                            "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                            "replay_confirmed": True,
                                            "evidence_call_ids": ["b1", "b2"],
                                        }),
                                    },
                                }],
                            }
                            usage = {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.20}
                        else:
                            msg = {"role": "assistant", "content": "Stage 3 complete at 70% of cap."}
                            usage = {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.20}
                    else:
                        # Stage 4 pushes cumulative spend from $0.70 to $1.10 >= $1.00 cap
                        msg = {"role": "assistant", "content": "Stage 4 partial output."}
                        usage = {"prompt_tokens": 1000, "completion_tokens": 500, "cost": 0.40}
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({"choices": [{"message": msg}], "usage": usage}),
                    )

                code, report = nr.run_pipeline(
                    "Check cumulative USD budget across Stages 3 + 4",
                    repo_path=repo,
                    out_dir=out,
                    target_url=f"http://127.0.0.1:{port}",
                    api_key="sk-budget-test",
                    no_witness=True,
                    max_cost_usd=1.00,
                    transport=budgeted_transport,
                    gemini_runner=fake_gemini,
                )

                self.assertEqual(code, nr.EXIT_BUDGET, report)
                self.assertEqual(report["status"], "budget_stopped")
                self.assertTrue(report["partial"])
                self.assertEqual(report["stage4_status"], "budget_stopped")
                self.assertGreaterEqual(report["budget"]["estimated_cost_usd"], 1.00)
                self.assertEqual(report["stage3_steps_used"], 3)
                self.assertEqual(report["stage4_steps_used"], 1)
                self.assertEqual(report["budget"]["steps_used"], 4)

                # All completed artifacts and Stage 3 finding MUST be preserved atomically
                for fname in (
                    "repo-inventory.json",
                    "security-surface.json",
                    "stage3-handoff.json",
                    "redteam-findings.json",
                    "redteam-result.md",
                    "redteam-report.md",
                    "redteam-report.json",
                ):
                    self.assertTrue((out / fname).is_file(), f"Missing preserved artifact {fname}")
                findings_disk = json.loads((out / "redteam-findings.json").read_text(encoding="utf-8"))
                self.assertEqual(findings_disk["stage3_count"], 1)
                self.assertEqual(findings_disk["total_count"], 1)
                self.assertEqual(findings_disk["verified_findings"][0]["title"], "Preserved Stage 3 finding")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_no_stage4_escalation_flag_and_dry_run_and_cli_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out = root / "out"

            g_idx = 0

            def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                nonlocal g_idx
                g_idx += 1
                if g_idx == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

            models_called: list[str] = []

            def transport(_u, _h, payload, _t):
                models_called.append(payload["model"])
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({
                        "choices": [{"message": {"content": "Stage 3 only summary."}}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                    }),
                )

            code, report = nr.run_pipeline(
                "Disable Stage 4 escalation",
                repo_path=repo,
                out_dir=out,
                api_key="sk-no-stage4",
                no_witness=True,
                stage4_escalation=False,
                transport=transport,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code, nr.EXIT_OK, report)
            self.assertFalse(report["stage4_enabled"])
            self.assertEqual(report["stage4_status"], "disabled")
            self.assertEqual(report["stage4_steps_used"], 0)
            self.assertEqual(models_called, [nr.RUNNER_MODEL])
            self.assertFalse(any(":thinking" in m for m in models_called))
            self.assertTrue((out / "stage3-handoff.json").is_file())
            self.assertTrue((out / "redteam-report.md").is_file())

            # CLI --dry-run reports Stage 4 config & step budgets (enabled by default and disabled with --no-stage4-escalation)
            dry_on = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run", "--repo-path", str(repo), "--out-dir", str(root / "dry-on")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry_on.returncode, nr.EXIT_OK, dry_on.stderr)
            p_on = json.loads(dry_on.stdout)
            self.assertTrue(p_on["stage4_enabled"])
            self.assertEqual(p_on["models"]["escalator"], nr.STAGE4_MODEL)
            self.assertEqual(p_on["models"]["escalator_temperature"], 0.6)
            self.assertEqual(p_on["models"]["escalator_timeout_seconds"], 120.0)
            self.assertEqual(p_on["stage3_steps_budget"], 78)
            self.assertEqual(p_on["stage4_steps_budget"], 42)

            dry_off = subprocess.run(
                [sys.executable, str(SCRIPT), "--dry-run", "--no-stage4-escalation", "--repo-path", str(repo), "--out-dir", str(root / "dry-off")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry_off.returncode, nr.EXIT_OK, dry_off.stderr)
            p_off = json.loads(dry_off.stdout)
            self.assertFalse(p_off["stage4_enabled"])
            self.assertEqual(p_off["stage4_status"], "disabled")
            self.assertEqual(p_off["stage3_steps_budget"], 120)
            self.assertEqual(p_off["stage4_steps_budget"], 0)

            # Invalid --stage4-temperature / --stage4-timeout rejected with EXIT_USAGE
            for bad_args in (
                ["--stage4-temperature", "2.5"],
                ["--stage4-temperature", "nan"],
                ["--stage4-timeout", "0"],
                ["--stage4-timeout", "-5"],
            ):
                with self.subTest(bad_args=bad_args):
                    bad = subprocess.run(
                        [sys.executable, str(SCRIPT), "--dry-run", "--repo-path", str(repo), "--out-dir", str(root / "dry-bad"), *bad_args],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(bad.returncode, nr.EXIT_USAGE)

    def test_stage4_short_circuits_when_escalation_leads_empty_or_stage4_budget_zero(self):
        server, port, thread = self._start_funnel_server()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo = root / "repo"
                repo.mkdir()

                two_scenario_surface = self._funnel_surface()
                two_scenario_surface["verification_scenarios"] = two_scenario_surface["verification_scenarios"][:2]

                # 1. Empty escalation_leads (1 confirmed + 1 hard-closed 403) -> skipped_no_leads
                out_empty = root / "out-empty"
                g_idx = 0

                def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                    nonlocal g_idx
                    g_idx += 1
                    if g_idx % 2 == 1:
                        return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": two_scenario_surface}), ""

                s3_turn = 0
                stage4_calls = 0

                def transport_no_leads(_u, _h, payload, _t):
                    nonlocal s3_turn, stage4_calls
                    if payload["model"] == nr.STAGE4_MODEL:
                        stage4_calls += 1
                        raise AssertionError("Stage 4 must not be called when escalation_leads is empty")
                    s3_turn += 1
                    if s3_turn == 1:
                        msg = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "e1", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                {"id": "e2", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                {"id": "e3", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CLOSED", "url": f"http://127.0.0.1:{port}/api/admin-closed"})}},
                                {"id": "e3b", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CLOSED", "url": f"http://127.0.0.1:{port}/api/admin-closed"})}},
                            ],
                        }
                    elif s3_turn == 2:
                        msg = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "e4",
                                "type": "function",
                                "function": {
                                    "name": "record_verified_finding",
                                    "arguments": json.dumps({
                                        "scenario_id": "SCEN-CONFIRMED",
                                        "title": "Confirmed tenant leak",
                                        "severity": "critical",
                                        "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                        "replay_confirmed": True,
                                        "evidence_call_ids": ["e1", "e2"],
                                    }),
                                },
                            }],
                        }
                    else:
                        msg = {"role": "assistant", "content": "All scenarios resolved in Stage 3."}
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 40}}),
                    )

                code1, rep1 = nr.run_pipeline(
                    "Empty leads test",
                    repo_path=repo,
                    out_dir=out_empty,
                    target_url=f"http://127.0.0.1:{port}",
                    api_key="sk-no-leads",
                    no_witness=True,
                    transport=transport_no_leads,
                    gemini_runner=fake_gemini,
                )
                self.assertEqual(code1, nr.EXIT_OK, rep1)
                self.assertEqual(rep1["stage4_status"], "skipped_no_leads")
                self.assertEqual(rep1["escalation_leads_count"], 0)
                self.assertEqual(stage4_calls, 0)

                # 2. Remaining step budget exhausted before Stage 4 -> skipped_budget_exhausted
                out_exhausted = root / "out-exhausted"
                s4_called_2 = 0

                def transport_budget_exhausted(_u, _h, payload, _t):
                    nonlocal s4_called_2
                    if payload["model"] == nr.STAGE4_MODEL:
                        s4_called_2 += 1
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({
                            "choices": [{"message": {"content": "Stage 3 used the single allowed step."}}],
                            "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                        }),
                    )

                code2, rep2 = nr.run_pipeline(
                    "Budget exhausted before Stage 4",
                    repo_path=repo,
                    out_dir=out_exhausted,
                    api_key="sk-budget-zero",
                    no_witness=True,
                    max_steps=1,
                    transport=transport_budget_exhausted,
                    gemini_runner=fake_gemini,
                )
                self.assertEqual(code2, nr.EXIT_OK, rep2)
                self.assertEqual(rep2["stage4_status"], "skipped_budget_exhausted")
                self.assertEqual(s4_called_2, 0)

                # 3. Cost-only exhaustion after Stage 3 skips Stage 4 independently of step budget
                out_cost_only = root / "out-cost-only"
                s4_called_3 = 0

                def transport_cost_only(_u, _h, payload, _t):
                    nonlocal s4_called_3
                    if payload["model"] == nr.STAGE4_MODEL:
                        s4_called_3 += 1
                    raise AssertionError("Neither Stage 3 nor Stage 4 should run when stage3_max_steps=0 and max_cost_usd=0.0")

                code3, rep3 = nr.run_pipeline(
                    "Cost-only exhaustion skips Stage 4",
                    repo_path=repo,
                    out_dir=out_cost_only,
                    api_key="sk-cost-zero",
                    no_witness=True,
                    max_steps=5,
                    stage3_max_steps=0,
                    stage4_max_steps=3,
                    max_cost_usd=0.0,
                    transport=transport_cost_only,
                    gemini_runner=fake_gemini,
                )
                self.assertEqual(code3, nr.EXIT_OK, rep3)
                self.assertEqual(rep3["stage4_status"], "skipped_budget_exhausted")
                self.assertEqual(rep3["budget"]["steps_used"], 0)
                self.assertEqual(rep3["stage4_steps_budget"], 3)
                self.assertEqual(s4_called_3, 0)

                # 4. Exhausting global max_network_calls in Stage 3 skips Stage 4 without calling NanoGPT
                out_netcap = root / "out-netcap"
                s3_net_turn = 0
                s4_called_4 = 0

                def transport_netcap(_u, _h, payload, _t):
                    nonlocal s3_net_turn, s4_called_4
                    if payload["model"] == nr.STAGE4_MODEL:
                        s4_called_4 += 1
                        raise AssertionError("Stage 4 must not be called when max_network_calls is exhausted")
                    s3_net_turn += 1
                    if s3_net_turn == 1:
                        msg = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "nc1", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                {"id": "nc2", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CLOSED", "url": f"http://127.0.0.1:{port}/api/admin-closed"})}},
                            ],
                        }
                    else:
                        msg = {"role": "assistant", "content": "Stage 3 hit network call cap."}
                    return (
                        200,
                        {"X-NanoGPT-ZDR-Enforced": "true"},
                        json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 40}}),
                    )

                code4, rep4 = nr.run_pipeline(
                    "Network cap exhaustion skips Stage 4",
                    repo_path=repo,
                    out_dir=out_netcap,
                    target_url=f"http://127.0.0.1:{port}",
                    api_key="sk-netcap",
                    no_witness=True,
                    max_network_calls=2,
                    transport=transport_netcap,
                    gemini_runner=fake_gemini,
                )
                self.assertEqual(code4, nr.EXIT_OK, rep4)
                self.assertEqual(rep4["stage4_status"], "skipped_network_cap_exhausted")
                self.assertEqual(s4_called_4, 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_stage4_3message_pinned_prefix_immutable_under_sliding_window_pruning(self):
        handoff_msg = {"role": "user", "content": json.dumps({"escalation_leads": [{"scenario_id": "SCEN-LEAD-PDF"}]})}
        cwm4 = nr.ContextWindowManager(
            "stage4-immutable-system-prompt",
            "stage4-immutable-security-surface",
            extra_pinned_messages=[handoff_msg],
            max_context_tokens=180,
            prune_interval=4,
            keep_recent_turns=2,
        )
        self.assertEqual(cwm4.prefix_length, 3)
        initial_prefix = cwm4.build_messages()[:3]
        initial_hash = cwm4.prefix_sha256

        for i in range(12):
            cwm4.append_message_group(
                [
                    {
                        "role": "assistant",
                        "content": f"Turn {i} call " + ("a" * 80),
                        "tool_calls": [{"id": f"tc_{i}", "type": "function", "function": {"name": "local_http_request", "arguments": "{}"}}],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": f"tc_{i}",
                        "name": "local_http_request",
                        "content": json.dumps({"status": 422, "pad": "b" * 100}),
                    },
                ],
                summary_hint=f"stage4 turn {i}",
            )

        msgs = cwm4.build_messages()
        self.assertEqual(msgs[:3], initial_prefix)
        self.assertEqual(cwm4.prefix_digest(), initial_hash)
        self.assertGreaterEqual(cwm4.prune_count, 2)
        self.assertIn("[Compacted earlier turns]", "\n".join(str(m.get("content", "")) for m in msgs[3:]))

    def test_stage4_failures_preserve_stages_1_2_3_artifacts_and_findings(self):
        server, port, thread = self._start_funnel_server()
        try:
            for mode, expected_status in (
                ("zdr", "zdr_blocked"),
                ("transport", "provider_error"),
                ("untyped", "internal_error"),
            ):
                with self.subTest(mode=mode):
                    with tempfile.TemporaryDirectory() as td:
                        root = Path(td)
                        repo = root / "repo"
                        repo.mkdir()
                        out = root / "out"

                        g_idx = 0

                        def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                            nonlocal g_idx
                            g_idx += 1
                            if g_idx == 1:
                                return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                            return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

                        s3_turn = 0

                        def failing_s4_transport(_u, _h, payload, _t):
                            nonlocal s3_turn
                            if payload["model"] == nr.RUNNER_MODEL:
                                s3_turn += 1
                                if s3_turn == 1:
                                    msg = {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {"id": "f1", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                            {"id": "f2", "type": "function", "function": {"name": "local_http_request", "arguments": json.dumps({"scenario_id": "SCEN-CONFIRMED", "url": f"http://127.0.0.1:{port}/api/tenants"})}},
                                        ],
                                    }
                                elif s3_turn == 2:
                                    msg = {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [{
                                            "id": "f3",
                                            "type": "function",
                                            "function": {
                                                "name": "record_verified_finding",
                                                "arguments": json.dumps({
                                                    "scenario_id": "SCEN-CONFIRMED",
                                                    "title": "Stage 3 finding survives Stage 4 failure",
                                                    "severity": "critical",
                                                    "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_STAGE3_LEAK_01"]},
                                                    "replay_confirmed": True,
                                                    "evidence_call_ids": ["f1", "f2"],
                                                }),
                                            },
                                        }],
                                    }
                                else:
                                    msg = {"role": "assistant", "content": "Stage 3 summary preserved."}
                                return (
                                    200,
                                    {"X-NanoGPT-ZDR-Enforced": "true"},
                                    json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 40}}),
                                )

                            if mode == "zdr":
                                return (
                                    403,
                                    {},
                                    json.dumps({"error": {"code": "zdr_provider_required", "message": "No ZDR for :thinking"}}),
                                )
                            if mode == "transport":
                                return 502, {}, "Bad Gateway on Stage 4"
                            # Return a tool_call whose post-processing triggers an untyped error via patched _extract_choice_message
                            return (
                                200,
                                {"X-NanoGPT-ZDR-Enforced": "true"},
                                json.dumps({"choices": [{"message": {"content": "trigger untyped"}}]}),
                            )

                        if mode == "untyped":
                            orig_extract = nr._extract_choice_message

                            def boom_on_stage4(resp):
                                if resp.get("choices", [{}])[0].get("message", {}).get("content") == "trigger untyped":
                                    raise RuntimeError("Simulated untyped Stage 4 crash")
                                return orig_extract(resp)

                            with mock.patch.object(nr, "_extract_choice_message", side_effect=boom_on_stage4):
                                code, report = nr.run_pipeline(
                                    "Stage 4 failure preservation",
                                    repo_path=repo,
                                    out_dir=out,
                                    target_url=f"http://127.0.0.1:{port}",
                                    api_key="sk-s4-fail-secret",
                                    no_witness=True,
                                    transport=failing_s4_transport,
                                    gemini_runner=fake_gemini,
                                )
                        else:
                            code, report = nr.run_pipeline(
                                "Stage 4 failure preservation",
                                repo_path=repo,
                                out_dir=out,
                                target_url=f"http://127.0.0.1:{port}",
                                api_key="sk-s4-fail-secret",
                                no_witness=True,
                                transport=failing_s4_transport,
                                gemini_runner=fake_gemini,
                            )

                        self.assertEqual(code, nr.EXIT_PROVIDER, report)
                        self.assertEqual(report["status"], expected_status)
                        self.assertTrue(report["partial"])
                        self.assertEqual(report["stage4_status"], expected_status)
                        self.assertEqual(report["stages_completed"], ["mapper", "synthesizer", "runner"])

                        for fname in (
                            "repo-inventory.json",
                            "security-surface.json",
                            "stage3-handoff.json",
                            "redteam-findings.json",
                            "redteam-result.md",
                            "redteam-report.md",
                            "redteam-report.json",
                        ):
                            fpath = out / fname
                            self.assertTrue(fpath.is_file(), f"Missing {fname} on {mode} failure")
                            self.assertNotIn("sk-s4-fail-secret", fpath.read_text(encoding="utf-8"))

                        findings_disk = json.loads((out / "redteam-findings.json").read_text(encoding="utf-8"))
                        self.assertEqual(findings_disk["stage3_count"], 1)
                        self.assertEqual(findings_disk["total_count"], 1)
                        self.assertEqual(findings_disk["verified_findings"][0]["title"], "Stage 3 finding survives Stage 4 failure")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_build_stage3_handoff_detects_500_and_parallel_divergence_and_sanitizes_and_prompt_file_augments_stage4(self):
        # 1. Direct build_stage3_handoff classification for intermittent_500, parallel_divergence, sanitization & secret redaction
        surface = {
            "stack_and_services": {"frameworks": ["node"], "expected_local_ports": [3000], "session_mechanism": "cookie"},
            "auth_roles_matrix": {},
            "verification_scenarios": [
                {
                    "id": "SCEN-500",
                    "domain": "relay_proxy_headers",
                    "criticality": "medium",
                    "method": "POST",
                    "target_path": "/api/export",
                    "invariant": "Check https://prod-leak.example.com/export handling",
                    "expected_local_behavior": "No unhandled 500",
                },
                {
                    "id": "SCEN-RACE",
                    "domain": "concurrency_toctou",
                    "criticality": "high",
                    "method": "POST",
                    "target_path": "/api/quota",
                    "invariant": "Single quota grant under burst",
                    "expected_local_behavior": "1x 200 + rest 429",
                },
            ],
        }
        ledger = {
            "c_500": {
                "call_id": "c_500",
                "scenario_id": "scen-500",
                "stage": "stage3",
                "tool": "local_http_request",
                "status": 502,
                "statuses": [502],
                "latency_ms": 12.5,
                "body_excerpt": "Upstream https://internal-prod.com failed with tok_secret_987654",
                "canaries_detected": [],
                "witness_hit_count": 0,
            },
            "c_race": {
                "call_id": "c_race",
                "scenario_id": "scen-race",
                "stage": "stage3",
                "tool": "local_parallel_requests",
                "status": [200, 429],
                "statuses": [200, 429],
                "status_counts": {"200": 2, "429": 4},
                "min_latency_ms": 10.0,
                "max_latency_ms": 260.0,
                "canaries_detected": [],
                "witness_hit_count": 0,
            },
        }
        handoff = nr.build_stage3_handoff(
            surface,
            ledger,
            nr.VerifiedFindingStore(),
            stage3_steps_used=5,
            extra_secrets=["tok_secret_987654"],
        )
        blob = json.dumps(handoff)
        self.assertNotIn("prod-leak.example.com", blob)
        self.assertNotIn("internal-prod.com", blob)
        self.assertNotIn("tok_secret_987654", blob)
        by_sid = {lead["scenario_id"]: lead for lead in handoff["escalation_leads"]}
        self.assertIn("intermittent_500", by_sid["SCEN-500"]["trigger_reasons"])
        self.assertEqual(by_sid["SCEN-500"]["priority"], "high")
        self.assertIn("parallel_divergence", by_sid["SCEN-RACE"]["trigger_reasons"])
        self.assertEqual(by_sid["SCEN-RACE"]["latency_spread_ms"], 250.0)

        # 2. External --prompt-file is augmented with Stage 4 directive in Stage 4 messages[0] and --stage3-max-steps hands off cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            pf = repo / "custom-prompt.md"
            pf.write_text("CUSTOM_PROMPT_SENTINEL_STAGE4_1234567890\n", encoding="utf-8")
            out = root / "out"

            g_idx = 0

            def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                nonlocal g_idx
                g_idx += 1
                if g_idx == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

            s4_sys_prompts: list[str] = []

            def transport(_u, _h, payload, _t):
                if payload["model"] == nr.RUNNER_MODEL:
                    # Emit a tool call on step 1; with stage3_max_steps=1, Stage 3 transitions cleanly to Stage 4!
                    msg = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "cap_s3_1",
                            "type": "function",
                            "function": {
                                "name": "check_callback_witness",
                                "arguments": json.dumps({"scenario_id": "SCEN-LEAD-PDF"}),
                            },
                        }],
                    }
                else:
                    s4_sys_prompts.append(payload["messages"][0]["content"])
                    msg = {"role": "assistant", "content": "Stage 4 finished after Stage 3 step cap handoff."}
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 30}}),
                )

            code, report = nr.run_pipeline(
                "",
                repo_path=repo,
                out_dir=out,
                prompt_file=pf,
                api_key="sk-handoff-cap",
                no_witness=True,
                max_steps=5,
                stage3_max_steps=1,
                transport=transport,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code, nr.EXIT_OK, report)
            self.assertEqual(report["stage3_steps_used"], 1)
            self.assertEqual(report["stage4_steps_used"], 1)
            self.assertEqual(report["stage4_status"], "completed")
            self.assertEqual(len(s4_sys_prompts), 1)
            self.assertIn("CUSTOM_PROMPT_SENTINEL_STAGE4_1234567890", s4_sys_prompts[0])
            self.assertIn("Stage 4", s4_sys_prompts[0])

    def test_stage4_provenance_hard_close_threshold_and_stage3_step_cap_without_stage4(self):
        # 1. VerifiedFindingStore rejects Stage 4 record_verified_finding citing ONLY Stage 3 call IDs
        ledger = {
            "s3_1": {"call_id": "s3_1", "scenario_id": "scen-1", "stage": "stage3", "status": 200, "statuses": [200], "canaries_detected": ["CANARY_A"], "witness_hit_count": 0},
            "s3_2": {"call_id": "s3_2", "scenario_id": "scen-1", "stage": "stage3", "status": 200, "statuses": [200], "canaries_detected": ["CANARY_A"], "witness_hit_count": 0},
            "s4_1": {"call_id": "s4_1", "scenario_id": "scen-1", "stage": "stage4", "status": 200, "statuses": [200], "canaries_detected": ["CANARY_A"], "witness_hit_count": 0},
        }
        store = nr.VerifiedFindingStore(call_ledger=ledger)
        rejected = store.record(
            {
                "scenario_id": "SCEN-1",
                "title": "Stage 4 citing only Stage 3",
                "severity": "high",
                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_A"]},
                "replay_confirmed": True,
                "evidence_call_ids": ["s3_1", "s3_2"],
            },
            stage="stage4",
        )
        self.assertIs(rejected["accepted"], False)
        self.assertIn("Stage 4", rejected["reason"])
        self.assertEqual(len(store.findings), 0)

        accepted = store.record(
            {
                "scenario_id": "SCEN-1",
                "title": "Stage 4 citing Stage 3 + Stage 4",
                "severity": "high",
                "dynamic_evidence": {"status": 200, "canaries_detected": ["CANARY_A"]},
                "replay_confirmed": True,
                "evidence_call_ids": ["s3_1", "s4_1"],
            },
            stage="stage4",
        )
        self.assertIs(accepted["accepted"], True)
        self.assertEqual(len(store.findings), 1)

        # 2. Single 403 probe stays in escalation_leads (unverified_or_partial); 2 consistent 403 probes are hard-closed
        surface = {
            "stack_and_services": {"frameworks": ["node"], "expected_local_ports": [3000], "session_mechanism": "cookie"},
            "auth_roles_matrix": {},
            "verification_scenarios": [
                {
                    "id": "SCEN-ONE-403",
                    "domain": "auth_rbac",
                    "criticality": "medium",
                    "method": "GET",
                    "target_path": "/api/admin-one",
                    "invariant": "Admin only",
                    "expected_local_behavior": "403",
                },
                {
                    "id": "SCEN-TWO-403",
                    "domain": "auth_rbac",
                    "criticality": "medium",
                    "method": "GET",
                    "target_path": "/api/admin-two",
                    "invariant": "Admin only",
                    "expected_local_behavior": "403",
                },
            ],
        }
        hc_ledger = {
            "one_1": {"call_id": "one_1", "scenario_id": "scen-one-403", "stage": "stage3", "tool": "local_http_request", "status": 403, "statuses": [403], "latency_ms": 5.0, "body_excerpt": "Forbidden", "canaries_detected": [], "witness_hit_count": 0},
            "two_1": {"call_id": "two_1", "scenario_id": "scen-two-403", "stage": "stage3", "tool": "local_http_request", "status": 403, "statuses": [403], "latency_ms": 5.0, "body_excerpt": "Forbidden", "canaries_detected": [], "witness_hit_count": 0},
            "two_2": {"call_id": "two_2", "scenario_id": "scen-two-403", "stage": "stage3", "tool": "local_http_request", "status": 403, "statuses": [403], "latency_ms": 6.0, "body_excerpt": "Forbidden", "canaries_detected": [], "witness_hit_count": 0},
        }
        handoff = nr.build_stage3_handoff(surface, hc_ledger, nr.VerifiedFindingStore(), stage3_steps_used=2)
        self.assertEqual([h["scenario_id"] for h in handoff["hard_closed_surfaces"]], ["SCEN-TWO-403"])
        self.assertEqual(handoff["hard_closed_surfaces"][0]["call_count"], 2)
        self.assertEqual([l["scenario_id"] for l in handoff["escalation_leads"]], ["SCEN-ONE-403"])
        self.assertIn("unverified_or_partial", handoff["escalation_leads"][0]["trigger_reasons"])

        # 3. stage4_escalation=False with stage3_max_steps=1 stops Stage 3 after 1 step cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            out_off = root / "out-off"

            g_idx = 0

            def fake_gemini(_cmd: list[str], _cwd: Path) -> tuple[int, str, str]:
                nonlocal g_idx
                g_idx += 1
                if g_idx % 2 == 1:
                    return 0, json.dumps({"status": "SUCCESS", "structured_output": _sample_repo_inventory()}), ""
                return 0, json.dumps({"status": "SUCCESS", "structured_output": self._funnel_surface()}), ""

            s3_calls = 0

            def transport_tool_loop(_u, _h, payload, _t):
                nonlocal s3_calls
                s3_calls += 1
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": f"tc_cap_{s3_calls}",
                        "type": "function",
                        "function": {
                            "name": "check_callback_witness",
                            "arguments": json.dumps({"scenario_id": "SCEN-LEAD-PDF"}),
                        },
                    }],
                }
                return (
                    200,
                    {"X-NanoGPT-ZDR-Enforced": "true"},
                    json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 30}}),
                )

            code_off, rep_off = nr.run_pipeline(
                "Respect stage3_max_steps even when stage4_escalation is False",
                repo_path=repo,
                out_dir=out_off,
                api_key="sk-s3cap-off",
                no_witness=True,
                max_steps=10,
                stage3_max_steps=1,
                stage4_escalation=False,
                transport=transport_tool_loop,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code_off, nr.EXIT_OK, rep_off)
            self.assertEqual(rep_off["stage3_steps_used"], 1)
            self.assertEqual(rep_off["stage4_status"], "disabled")
            self.assertEqual(s3_calls, 1)
            self.assertTrue((out_off / "stage3-handoff.json").is_file())

            # 4. stage4_escalation=True with max_steps=1 & stage3_max_steps=1 exits Stage 3 cleanly,
            # persists stage3-handoff.json, and reaches skipped_budget_exhausted cleanly
            out_full = root / "out-full"
            s3_calls = 0
            code_full, rep_full = nr.run_pipeline(
                "Stage 3 cap exits cleanly before global budget breach",
                repo_path=repo,
                out_dir=out_full,
                api_key="sk-s3cap-full",
                no_witness=True,
                max_steps=1,
                stage3_max_steps=1,
                stage4_escalation=True,
                transport=transport_tool_loop,
                gemini_runner=fake_gemini,
            )
            self.assertEqual(code_full, nr.EXIT_OK, rep_full)
            self.assertEqual(rep_full["stage3_steps_used"], 1)
            self.assertEqual(rep_full["stage4_steps_used"], 0)
            self.assertEqual(rep_full["stage4_status"], "skipped_budget_exhausted")
            self.assertEqual(s3_calls, 1)
            self.assertTrue((out_full / "stage3-handoff.json").is_file())


if __name__ == "__main__":
    unittest.main()
