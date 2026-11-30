from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import (
    agy_models,
    antigravity_guard,
    antigravity_validate,
    autopilot as ap,
    build_antigravity,
    capabilities,
    claude_review_worker,
    gemini_claude_router,
    gemini_worker,
    model_router,
    review_router,
    route_task,
)

ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo(path: Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    (path / "resources").mkdir()
    (path / "resources" / "client.lua").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True).stdout.strip()


def _make_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class AntigravityGuardTests(unittest.TestCase):
    def test_allows_orchestration_writes_and_blocks_product_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".gearbox").mkdir()
            (root / ".gearbox" / "config.md").write_text(
                "---\nspecs_dir: custom/specs\nplans_dir: custom/plans\n---\n",
                encoding="utf-8",
            )
            ev = {"conversationId": "conv-1", "workspacePaths": [str(root)], "lastUserInput": "/gearbox:loop fix fivem"}
            antigravity_guard.run("activate", ev)
            try:
                # Orchestration dirs allowed
                for rel in (".gearbox/runs/r1/dag.yaml", "custom/specs/s.md", "custom/plans/p.md"):
                    check_ev = {**ev, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / rel)}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "allow", rel)
                # Product files blocked
                for rel in ("resources/client.lua", "fxmanifest.lua", ".gearbox/runs/../../resources/client.lua"):
                    check_ev = {**ev, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / rel)}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "deny", rel)
                # Approved read/gh/agy/script shell commands allowed
                for cmd in (
                    "git status",
                    "git worktree list",
                    "gh issue view 42 --json title,body",
                    "agy models",
                    'python3 "/plugin/scripts/agy_models.py" discover',
                    'python3 "/plugin/scripts/gemini_worker.py" --self-test',
                ):
                    check_ev = {**ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "allow", cmd)
                # Arbitrary or mutating commands denied
                for cmd in ("git commit -m x", "npm test", "agy -p 'edit code'", "rm -rf resources", "gh pr merge 1"):
                    check_ev = {**ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "deny", cmd)
            finally:
                antigravity_guard.run("deactivate", ev)
            # After deactivate, writes are allowed again
            check_ev = {**ev, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / "resources/client.lua")}}}
            self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "allow")


class ModelDiscoveryAndRoutingTests(unittest.TestCase):
    def test_config_driven_routing_across_all_routers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".gearbox").mkdir()
            (root / ".gearbox" / "config.md").write_text(
                "---\n"
                "model_policy: gemini-only\n"
                "orchestrator_model: neon-v4-med\n"
                "gemini_models:\n"
                "  economy: hydro-v4-low\n"
                "  standard: neon-v4-med\n"
                "  deep: neon-v4-high\n"
                "  frontier: carbon-v4-high\n"
                "claude_models:\n"
                "  fast: claude-haiku-custom\n"
                "  standard: claude-sonnet-custom\n"
                "  deep: claude-opus-custom\n"
                "---\n",
                encoding="utf-8",
            )
            # gemini_claude_router respects config + gemini-only for ordinary work
            r_feat = gemini_claude_router.route("feature", claude=False, policy="from-config", cwd=root)
            self.assertEqual(r_feat["status"], "READY")
            self.assertEqual(r_feat["model"], "neon-v4-med")
            self.assertEqual(r_feat["review_provider"], "gemini")
            self.assertEqual(r_feat["review_model"], "neon-v4-high")

            # Critical architecture STILL blocks without Claude Opus even under gemini-only
            r_crit = gemini_claude_router.route("architecture", risk="critical", claude=False, policy="from-config", cwd=root)
            self.assertEqual(r_crit["status"], "BLOCKED")
            self.assertEqual(r_crit["model"], "carbon-v4-high")
            self.assertEqual(r_crit["review_model"], "claude-opus-custom")

            # Specialist lane through route_task substitutes configured models
            r_web = route_task.route_task("web-design", ["inspo"], ["browser"], cwd=root)
            self.assertEqual(r_web["route"]["builder_model"], "neon-v4-med")
            self.assertEqual(r_web["route"]["director_model"], "claude-opus-custom")
            self.assertEqual(r_web["route"]["reviewer_model"], "claude-sonnet-custom")

            # model_router & review_router honor config via --cwd
            mr_args = model_router._apply_defaults(model_router.parser().parse_args(["--task-kind", "feature", "--cwd", str(root)]))
            self.assertEqual(model_router.route(mr_args).model, "neon-v4-med")

            rr_args = review_router._apply_defaults(review_router.parser().parse_args(["--implementation-engine", "gemini", "--task-tier", "normal", "--cwd", str(root)]))
            self.assertEqual(review_router.route(rr_args).model, "claude-sonnet-custom")

    def test_gemini_heavy_maximizes_gemini_and_reserves_claude_for_high_leverage(self):
        from scripts import review_plan
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".gearbox").mkdir()
            # Omitting model_policy defaults to gemini-heavy on Antigravity!
            (root / ".gearbox" / "config.md").write_text(
                "---\n"
                "gemini_models:\n"
                "  economy: hydro-ultra\n"
                "  standard: neon-ultra-med\n"
                "  deep: neon-ultra-high\n"
                "  frontier: carbon-ultra-high\n"
                "---\n",
                encoding="utf-8",
            )
            # 1. Ordinary feature -> 100% Gemini (Neon med impl + fresh Neon high review)
            feat = gemini_claude_router.route("feature", claude=False, policy="from-config", cwd=root)
            self.assertEqual(feat["status"], "READY")
            self.assertEqual(feat["provider"], "gemini")
            self.assertEqual(feat["model"], "neon-ultra-med")
            self.assertEqual(feat["review_provider"], "gemini")
            self.assertEqual(feat["review_model"], "neon-ultra-high")

            # 2. Ordinary architecture -> 100% Gemini (Neon med + fresh Carbon review)
            arch = gemini_claude_router.route("architecture", risk="medium", complexity="medium", claude=False, policy="from-config", cwd=root)
            self.assertEqual(arch["status"], "READY")
            self.assertEqual(arch["review_provider"], "gemini")
            self.assertEqual(arch["review_model"], "carbon-ultra-high")

            # 3. Critical architecture -> Carbon + mandatory Claude Opus adversarial review
            crit = gemini_claude_router.route("architecture", risk="critical", claude=True, policy="from-config", cwd=root)
            self.assertEqual(crit["status"], "READY")
            self.assertEqual(crit["model"], "carbon-ultra-high")
            self.assertEqual(crit["review_provider"], "claude")
            self.assertEqual(crit["review_model"], "claude-opus-5-5")

            # 4. High-risk security -> Neon high + Claude Sonnet review
            sec = gemini_claude_router.route("security", risk="high", claude=True, policy="from-config", cwd=root)
            self.assertEqual(sec["review_provider"], "claude")

            # 5. Web refine & technical quality audits -> 100% Gemini (0 Claude)
            refine = gemini_claude_router.route("web-design", scope="refine", claude=False, policy="from-config", cwd=root, capabilities=["browser"])
            self.assertEqual(refine["status"], "READY")
            self.assertEqual(refine["director"]["provider"], "gemini")
            self.assertEqual(refine["review_provider"], "gemini")

            for kind in ("a11y-audit", "visual-regression", "content-design", "experience-perf", "design-system"):
                audit = gemini_claude_router.route(kind, claude=False, policy="from-config", cwd=root)
                self.assertEqual(audit["status"], "READY", kind)
                self.assertEqual(audit["owner"]["provider"], "gemini", kind)
                self.assertEqual(audit["review_provider"], "gemini", kind)

            # 6. Web surface -> Opus directs (1 call), Gemini builds + Gemini Carbon reviews
            surf = gemini_claude_router.route("web-design", scope="surface", claude=True, policy="from-config", cwd=root, capabilities=["browser"])
            self.assertEqual(surf["director"]["provider"], "claude")
            self.assertEqual(surf["provider"], "gemini")
            self.assertEqual(surf["review_provider"], "gemini")
            self.assertEqual(surf["review_model"], "carbon-ultra-high")

            # 7. Fused low/medium UI gate pack -> Gemini Neon high instead of Claude Sonnet
            qp = {
                "quality_plan_id": "q1", "quality_profile": "standard",
                "gates": [
                    {"gate": "SLOP_GATE", "status": "REQUIRED", "probe_group": "experience", "skill": "web-design"},
                    {"gate": "A11Y_GATE", "status": "REQUIRED", "probe_group": "experience", "skill": "a11y-audit"},
                ],
            }
            plan = review_plan.compile_review_plan(qp, "medium", "web-design", policy="from-config", cwd=root)
            self.assertEqual(plan["dispatches"][0]["provider"], "gemini")
            self.assertEqual(plan["dispatches"][0]["model"], "neon-ultra-high")

            # 8. review_router --policy from-config keeps normal/medium on Gemini, escalates critical to Opus
            rr_norm = review_router._apply_defaults(review_router.parser().parse_args([
                "--implementation-engine", "gemini", "--task-tier", "normal", "--risk", "medium", "--policy", "from-config", "--cwd", str(root)
            ]))
            self.assertEqual(review_router.route(rr_norm).review_engine, "gemini")
            rr_crit = review_router._apply_defaults(review_router.parser().parse_args([
                "--implementation-engine", "gemini", "--task-tier", "deep", "--risk", "critical", "--policy", "from-config", "--cwd", str(root)
            ]))
            self.assertEqual(review_router.route(rr_crit).review_engine, "claude")

    def test_agy_models_discover_never_invents_missing_slots(self):
        out = agy_models.discover(from_text="gemini-4-neon-medium\n")
        self.assertTrue(out["ok"])
        self.assertEqual(out["suggested_slots"]["standard"], "gemini-4-neon-medium")
        self.assertIsNone(out["suggested_slots"]["frontier"])
        self.assertIn("frontier", out["missing_slots"])


class WorkerEndToEndTests(unittest.TestCase):
    def test_gemini_worker_implementation_commit_usage_and_mcp_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            base_sha = _init_git_repo(repo)
            (repo / ".gearbox").mkdir()
            (repo / ".gearbox" / "config.md").write_text(
                "---\ngemini_models:\n  standard: neon-live-med\n---\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", ".gearbox/config.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add config"], cwd=repo, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

            fake_agy = _make_executable(
                root / "fake_agy.py",
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                "pathlib.Path('resources/client.lua').write_text('print(\"updated\")\\n', encoding='utf-8')\n"
                "out = {\n"
                "  'status': 'SUCCESS',\n"
                "  'usage': {'input_tokens': 120, 'output_tokens': 40, 'total_cost_usd': 0.002},\n"
                "  'structured_output': {\n"
                "    'status': 'success', 'summary': 'updated lua', 'integration_base_sha': None,\n"
                "    'head_sha': None, 'changed_files': ['resources/client.lua'],\n"
                "    'verification': [{'command': 'luac -p resources/client.lua', 'result': 'ok'}],\n"
                "    'risks': [], 'notes': []\n"
                "  }\n"
                "}\n"
                "print(json.dumps(out))\n",
            )
            prompt = root / "prompt.txt"
            prompt.write_text("Update resources/client.lua", encoding="utf-8")
            result = root / "result.json"
            run_dir = root / "run"

            # 1. Missing MCP proof blocks before launching worker
            blocked = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "gemini_worker.py"),
                    "--worktree", str(repo), "--prompt", str(prompt), "--result", str(result),
                    "--model-tier", "standard", "--agy-bin", str(fake_agy),
                    "--owned-path", "resources/**", "--required-capability", "blender",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(blocked.returncode, 7)
            self.assertIn("CAPABILITY_BLOCKED", blocked.stderr)

            # 2. Valid implementation + live proof + scoped commit + usage.json
            proof = root / "live-proof.json"
            proof.write_text(json.dumps({"live_verified": True, "verified_capabilities": ["blender"]}), encoding="utf-8")
            ok = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "gemini_worker.py"),
                    "--worktree", str(repo), "--prompt", str(prompt), "--result", str(result),
                    "--model-tier", "standard", "--agy-bin", str(fake_agy),
                    "--owned-path", "resources/**", "--required-capability", "blender",
                    "--capability-proof", str(proof),
                    "--commit-message", "feat(fivem): update client.lua",
                    "--run-dir", str(run_dir), "--dispatch-id", "d1", "--task-kind", "feature",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            payload = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(payload["integration_base_sha"], base_sha)
            self.assertNotEqual(payload["head_sha"], base_sha)
            self.assertEqual(payload["changed_files"], ["resources/client.lua"])
            usage = json.loads((run_dir / "usage.json").read_text(encoding="utf-8"))
            self.assertEqual(len(usage["items"]), 1)
            self.assertEqual(usage["items"][0]["model"], "neon-live-med")
            self.assertEqual(usage["items"][0]["input_tokens"], 120)

    def test_claude_worker_director_role_is_readonly_and_records_usage(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            fake_claude = _make_executable(
                root / "fake_claude.py",
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "assert '--permission-mode' in sys.argv and 'plan' in sys.argv\n"
                "out = {\n"
                "  'is_error': False, 'total_cost_usd': 0.05, 'usage': {'input_tokens': 300, 'output_tokens': 90},\n"
                "  'structured_output': {\n"
                "    'status': 'approved', 'summary': 'NUI direction', 'direction': 'clean HUD',\n"
                "    'decisions': ['compact grid'], 'constraints': ['60fps'], 'acceptance_gates': ['A11Y_GATE'], 'open_questions': []\n"
                "  }\n"
                "}\n"
                "print(json.dumps(out))\n",
            )
            prompt = root / "dir-prompt.txt"
            prompt.write_text("Direct the FiveM NUI inventory.", encoding="utf-8")
            result = root / "dir-result.json"
            run_dir = root / "run"

            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "claude_review_worker.py"),
                    "--role", "director", "--model-tier", "deep",
                    "--worktree", str(repo), "--prompt", str(prompt), "--result", str(result),
                    "--claude-bin", str(fake_claude), "--run-dir", str(run_dir), "--dispatch-id", "c1",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "approved")
            meta = json.loads(result.with_suffix(".meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["role"], "director")
            usage = json.loads((run_dir / "usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage["items"][0]["provider"], "claude")
            self.assertEqual(usage["items"][0]["reported_cost_usd"], 0.05)


class AutopilotAgyRunnerTests(unittest.TestCase):
    def test_autopilot_uses_agy_with_neon_model_when_configured(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".gearbox").mkdir()
            (repo / ".gearbox" / "config.md").write_text(
                "---\n"
                "autopilot_runner: agy\n"
                "orchestrator_model: neon-fivem-med\n"
                "autopilot_agy_mode: accept-edits\n"
                "autopilot_agy_no_sandbox: true\n"
                "---\n",
                encoding="utf-8",
            )
            cfg = ap.load_config(repo)
            calls: list[list[str]] = []

            def fake_run(args, cwd, timeout=None):
                calls.append(list(args))
                return 0, "ok", ""

            pilot = ap.Autopilot(repo, cfg, run=fake_run, log_dir=repo / "logs")
            self.assertEqual(pilot.resolve_runner(), ("agy", "agy"))
            cmd = pilot.build_child_command("/gearbox:issue 9 --auto --ship --follow-pr")
            self.assertEqual(cmd, ["agy", "-p", "/gearbox:issue 9 --auto --ship --follow-pr", "--model", "neon-fivem-med", "--mode", "accept-edits"])
            pilot.child("/gearbox:issue 9 --auto --ship --follow-pr", "issue-9", 60)
            self.assertEqual(calls[0][0], "agy")
            self.assertIn(".agents/", pilot.guarded)


class AntigravityBundleTests(unittest.TestCase):
    def test_built_bundle_has_no_claude_model_pins_or_unrewritten_plugin_root(self):
        with tempfile.TemporaryDirectory() as td:
            out = build_antigravity.build(Path(td) / "gearbox-antigravity")
            errors = antigravity_validate.validate_bundle(out)
            self.assertEqual(errors, [])
            model_3d_skill = (out / "skills" / "model-3d" / "SKILL.md").read_text(encoding="utf-8")
            fm = model_3d_skill.split("---", 2)[1]
            self.assertNotIn("claude-opus", fm)
            self.assertIn("references/antigravity-runtime.md", (out / "agents" / "gearbox-orchestrator.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
