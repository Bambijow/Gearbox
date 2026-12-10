from __future__ import annotations

import http.server
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
