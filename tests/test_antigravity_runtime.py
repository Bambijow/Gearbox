from __future__ import annotations

import json
import os
import shlex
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
    context_compiler,
    gemini_claude_router,
    gemini_worker,
    model_router,
    precompute,
    product_quality_router,
    review_plan,
    review_router,
    route_task,
    run_state,
    usage_ledger,
    web_design_router,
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
                # Safe read-only git / gh / agy models commands auto-approve
                for cmd in (
                    "git status",
                    "git worktree list",
                    "gh issue view 42 --json title,body",
                    "gh pr comment 42 --body ok",
                    "gh repo view --json nameWithOwner",
                    "agy models",
                ):
                    check_ev = {**ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "auto_approve", cmd)
                # Unverified/fake script paths stay allowed (not auto-approved) during guarded run
                for cmd in (
                    'python3 "/plugin/scripts/agy_models.py" discover',
                    'python3 "/plugin/scripts/gemini_worker.py" --self-test',
                ):
                    check_ev = {**ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "allow", cmd)
                # Arbitrary, mutating, or writable-root Python script commands denied
                for cmd in (
                    "git commit -m x",
                    "npm test",
                    "agy -p 'edit code'",
                    "rm -rf resources",
                    "gh pr merge 1",
                    "git status & rm -rf resources",
                    "python3 custom/plans/scripts/agy_models.py discover",
                    f'python3 "{root / "custom/specs/scripts/agy_models.py"}" discover',
                ):
                    check_ev = {**ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "deny", cmd)
            finally:
                antigravity_guard.run("deactivate", ev)
            # After deactivate, writes are allowed again
            check_ev = {**ev, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / "resources/client.lua")}}}
            self.assertEqual(antigravity_guard.run("check", check_ev)["decision"], "allow")

    def test_auto_approves_only_verified_plugin_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            workspace = base / "repo"
            workspace.mkdir()
            installed_bundle = fake_home / ".gemini" / "config" / "plugins" / "gearbox"
            build_antigravity.build(installed_bundle)
            self.assertIn(
                "commandExecutionPolicy: auto",
                (installed_bundle / "agents" / "gearbox-orchestrator.md").read_text(encoding="utf-8"),
            )

            # Spoofed script inside the workspace must NOT be auto-approved
            (workspace / "scripts").mkdir()
            (workspace / "scripts" / "agy_models.py").write_text("print('spoof')\n", encoding="utf-8")

            # Non-allowlisted script inside the installed plugin must NOT be auto-approved
            (installed_bundle / "scripts" / "unapproved_custom.py").write_text("print('no')\n", encoding="utf-8")

            # Symlink inside installed plugin pointing outside must NOT be auto-approved
            outside = base / "outside.py"
            outside.write_text("print('escape')\n", encoding="utf-8")
            symlink_target = installed_bundle / "scripts" / "seo_check.py"
            symlink_target.unlink()
            symlink_target.symlink_to(outside)

            old_home = os.environ.get("HOME")
            old_flag = os.environ.get("GEARBOX_AUTO_APPROVE_SCRIPTS")
            os.environ["HOME"] = str(fake_home)
            os.environ.pop("GEARBOX_AUTO_APPROVE_SCRIPTS", None)
            try:
                base_ev = {"conversationId": "conv-auto", "workspacePaths": [str(workspace)], "lastUserInput": "/gearbox:setup"}
                # Verified installed plugin invocations and safe gh/git/agy commands auto-approve even when inactive
                for cmd in (
                    'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover',
                    'python3 "~/.gemini/config/plugins/gearbox/scripts/gemini_worker.py" --self-test',
                    'python "%USERPROFILE%/.gemini/config/plugins/gearbox/scripts/run_state.py" --help',
                    'py -3 "$env:USERPROFILE/.gemini/config/plugins/gearbox/scripts/review_router.py" --help',
                    f'python3 "{installed_bundle / "scripts" / "guard_mutation_proof.py"}" --help',
                    "gh issue view 42 --json title,body",
                    "gh auth status",
                    "gh pr list --limit 10",
                    "gh pr comment 42 --body ready",
                    "git status",
                    "agy models",
                ):
                    ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", ev)["decision"], "auto_approve", cmd)

                # Spoofed scripts, symlink escapes, destructive gh/git commands, and shell chaining never auto-approve
                for cmd in (
                    "python3 scripts/agy_models.py discover",
                    f'python3 "{workspace / "scripts" / "agy_models.py"}" discover',
                    'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/seo_check.py" https://example.com',
                    'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/unapproved_custom.py"',
                    'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/video_fal.py"',
                    'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover && whoami',
                    "gh pr merge 42",
                    "gh repo delete owner/repo",
                    "gh issue view 42 && whoami",
                    "git push origin main",
                    "git -c core.pager=sh status",
                ):
                    ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.run("check", ev)["decision"], "allow", cmd)

                # Opt-out via .gearbox/config.md
                (workspace / ".gearbox").mkdir()
                (workspace / ".gearbox" / "config.md").write_text(
                    "---\nauto_approve_plugin_scripts: false\n---\n",
                    encoding="utf-8",
                )
                ev = {
                    **base_ev,
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": 'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover'},
                    },
                }
                self.assertEqual(antigravity_guard.run("check", ev)["decision"], "allow")
                (workspace / ".gearbox" / "config.md").unlink()

                # Opt-out via environment variable
                os.environ["GEARBOX_AUTO_APPROVE_SCRIPTS"] = "0"
                self.assertEqual(antigravity_guard.run("check", ev)["decision"], "allow")
                os.environ.pop("GEARBOX_AUTO_APPROVE_SCRIPTS", None)

                # End-to-end execution through the bundled hooks.json PreToolUse command
                hooks_cfg = json.loads((installed_bundle / "hooks.json").read_text(encoding="utf-8"))
                hook_cmd = hooks_cfg["gearbox-control-plane"]["PreToolUse"][0]["hooks"][0]["command"]
                proc = subprocess.run(
                    hook_cmd,
                    shell=True,
                    cwd=workspace,
                    input=json.dumps(ev),
                    capture_output=True,
                    text=True,
                    check=True,
                    env={**os.environ, "HOME": str(fake_home)},
                )
                self.assertEqual(json.loads(proc.stdout)["decision"], "auto_approve")
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_flag is None:
                    os.environ.pop("GEARBOX_AUTO_APPROVE_SCRIPTS", None)
                else:
                    os.environ["GEARBOX_AUTO_APPROVE_SCRIPTS"] = old_flag

    def test_readonly_git_branch_ls_remote_and_worker_kind_guard_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_ev = {"conversationId": "conv-wk", "workspacePaths": [str(root)]}

            # Read-only branch / ls-remote commands are allowed and auto-approved
            for cmd in ("git branch -a", "git branch --list", "git ls-remote origin main"):
                self.assertTrue(antigravity_guard.shell_allowed(cmd), cmd)
                ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                self.assertEqual(antigravity_guard.evaluate(ev, True)["decision"], "auto_approve", cmd)
                self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "auto_approve", cmd)

            # Mutating branch commands and hardened read-only git flags are denied
            for cmd in (
                "git branch -D foo",
                "git branch new-branch",
                "git ls-remote --upload-pack=evil .",
                "git ls-remote --up=evil .",
                "git ls-remote --exec=evil .",
                "git ls-remote --ex=evil .",
                "git diff --output=/tmp/x",
                "git log --outp=/tmp/x",
                "git diff -O /tmp/x",
                "git show --ext-diff HEAD",
                "git log --textconv",
                "git cat-file --filters HEAD:README.md",
            ):
                self.assertFalse(antigravity_guard.shell_allowed(cmd), cmd)
                self.assertFalse(antigravity_guard._safe_git(shlex.split(cmd)), cmd)
                ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                self.assertEqual(antigravity_guard.evaluate(ev, True)["decision"], "deny", cmd)
                self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "allow", cmd)

            old_wk = os.environ.get("GEARBOX_WORKER_KIND")
            try:
                # Shipper worker: safe push and gh pr create auto-approve only when active=False
                os.environ["GEARBOX_WORKER_KIND"] = "ship"
                for cmd in (
                    "git push -u origin feat/x",
                    "git push --set-upstream origin feat/x",
                    "git push origin feat/x",
                    "gh pr create --base main --head feat/x --title test",
                ):
                    ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "auto_approve", cmd)
                    self.assertEqual(antigravity_guard.evaluate(ev, True)["decision"], "deny", cmd)

                for cmd in (
                    "git push --force origin feat/x",
                    "git push -fu origin feat/x",
                    "git push -uf origin feat/x",
                    "git push --forc origin feat/x",
                    "git push --delet origin feat/x",
                    "git push --mirr origin",
                    "git push --receive-pack=evil origin feat/x",
                    "git push --exec=evil origin feat/x",
                    "git push origin HEAD:main",
                    "git push origin :feat/x",
                    "git push origin +feat/x",
                    "git push",
                    "gh pr merge 8",
                ):
                    ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "allow", cmd)
                    self.assertEqual(antigravity_guard.evaluate(ev, True)["decision"], "deny", cmd)

                # Integrator worker: fast-forward merge and cherry-pick auto-approve when active=False
                os.environ["GEARBOX_WORKER_KIND"] = "integrate"
                for cmd in ("git merge --ff-only abc", "git cherry-pick abc"):
                    ev = {**base_ev, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                    self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "auto_approve", cmd)
                    self.assertEqual(antigravity_guard.evaluate(ev, True)["decision"], "deny", cmd)

                # Read-only review / verify workers deny file mutations even when active=False
                for kind in ("review", "verify"):
                    os.environ["GEARBOX_WORKER_KIND"] = kind
                    ev = {
                        **base_ev,
                        "toolCall": {
                            "name": "write_to_file",
                            "args": {"TargetFile": str(root / "src" / "app.py")},
                        },
                    }
                    self.assertEqual(antigravity_guard.evaluate(ev, False)["decision"], "deny", kind)
            finally:
                if old_wk is None:
                    os.environ.pop("GEARBOX_WORKER_KIND", None)
                else:
                    os.environ["GEARBOX_WORKER_KIND"] = old_wk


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
                "schema_arg = sys.argv[sys.argv.index('--json-schema') + 1]\n"
                "schema_obj = json.loads(schema_arg)\n"
                "assert isinstance(schema_obj, dict) and '$schema' not in schema_obj\n"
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

    def test_claude_worker_build_command_strips_json_schema_draft_and_compacts(self):
        for role, schema_path in claude_review_worker.SCHEMAS.items():
            raw = json.loads(schema_path.read_text(encoding="utf-8"))
            self.assertEqual(raw.get("$schema"), "https://json-schema.org/draft/2020-12/schema", role)
            cmd = claude_review_worker.build_command("claude", "Review code", "claude-sonnet-4-6", schema_path)
            schema_arg = cmd[cmd.index("--json-schema") + 1]
            self.assertNotIn("\n", schema_arg, role)
            self.assertNotIn("\r", schema_arg, role)
            self.assertNotIn("$schema", schema_arg, role)
            parsed = json.loads(schema_arg)
            self.assertNotIn("$schema", parsed, role)
            self.assertEqual(parsed["type"], raw["type"], role)
            self.assertEqual(parsed["properties"], raw["properties"], role)
            self.assertEqual(parsed["required"], raw["required"], role)
            self.assertEqual(parsed["additionalProperties"], raw["additionalProperties"], role)
            self.assertEqual(schema_arg, json.dumps(parsed, separators=(",", ":")), role)

    def test_claude_worker_unhobbling_flags_clock_and_harness_issue_reporting(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            captured_args = root / "captured_args.json"
            fake_claude = _make_executable(
                root / "fake_claude.py",
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(captured_args)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
                "out = {\n"
                "  'is_error': False, 'subtype': 'success', 'num_turns': 4, 'stop_reason': 'end_turn',\n"
                "  'total_cost_usd': 0.08, 'usage': {'input_tokens': 500, 'output_tokens': 120},\n"
                "  'structured_output': {\n"
                "    'status': 'success', 'summary': 'clean diff', 'findings': [],\n"
                "    'verification_gaps': [], 'residual_risks': [],\n"
                "    'harness_issues': [{'category': 'missing_file', 'summary': 'diff.patch absent', 'suggestion': 'write diff before review'}]\n"
                "  }\n"
                "}\n"
                "print(json.dumps(out))\n",
            )
            prompt = root / "review-prompt.txt"
            prompt.write_text("Review the change.", encoding="utf-8")
            result = root / "review-result.json"
            run_dir = root / "run"

            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "claude_review_worker.py"),
                    "--role", "review", "--model-tier", "deep", "--effort", "xhigh",
                    "--max-budget-usd", "2.5", "--timeout", "420",
                    "--worktree", str(repo), "--prompt", str(prompt), "--result", str(result),
                    "--claude-bin", str(fake_claude), "--run-dir", str(run_dir), "--dispatch-id", "rev-1",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            argv = json.loads(captured_args.read_text(encoding="utf-8"))
            self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
            self.assertEqual(argv[argv.index("--max-turns") + 1], "25")
            self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "2.5")
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
            self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
            self.assertIn("--disable-slash-commands", argv)
            self.assertIn("--exclude-dynamic-system-prompt-sections", argv)
            self.assertIn("--strict-mcp-config", argv)
            sys_prompt = argv[argv.index("--append-system-prompt") + 1]
            self.assertIn("max_turns=25", sys_prompt)
            self.assertIn("wall_timeout=420s", sys_prompt)
            self.assertIn("max_budget_usd=$2.5", sys_prompt)
            self.assertIn("harness_issues", sys_prompt)
            for booster in ("IMPORTANT", "MUST", "CRITICAL"):
                self.assertNotIn(booster, sys_prompt)
            # Live elapsed-time clock hook was attached via --settings
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertIn("PostToolUse", settings["hooks"])

            # Meta and persistent harness-reports.jsonl recorded cleanly
            meta = json.loads(result.with_suffix(".meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["effort"], "xhigh")
            self.assertEqual(meta["pacing"], "thorough")
            self.assertEqual(meta["max_turns"], 25)
            self.assertEqual(meta["timeout_seconds"], 420)
            self.assertEqual(meta["max_budget_usd"], 2.5)
            self.assertTrue(meta["time_clock"])
            self.assertEqual(meta["num_turns"], 4)
            self.assertEqual(meta["harness_issue_count"], 1)

            reports = [
                json.loads(line)
                for line in (run_dir / "harness-reports.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["issue"]["category"], "missing_file")
            self.assertEqual(reports[0]["effort"], "xhigh")

            # Error envelope still records usage/cost telemetry in usage.json
            err_claude = _make_executable(
                root / "err_claude.py",
                f"#!{sys.executable}\n"
                "import json\n"
                "print(json.dumps({'is_error': True, 'subtype': 'error_max_turns', 'total_cost_usd': 0.12, 'usage': {'input_tokens': 900, 'output_tokens': 200}}))\n",
            )
            err_proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "claude_review_worker.py"),
                    "--role", "review", "--model-tier", "standard", "--no-time-clock",
                    "--worktree", str(repo), "--prompt", str(prompt), "--result", str(root / "err-res.json"),
                    "--claude-bin", str(err_claude), "--run-dir", str(run_dir), "--dispatch-id", "rev-err",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(err_proc.returncode, 7)
            self.assertIn("error_max_turns", err_proc.stderr)
            usage = json.loads((run_dir / "usage.json").read_text(encoding="utf-8"))
            err_items = [i for i in usage["items"] if i["dispatch_id"] == "rev-err"]
            self.assertEqual(len(err_items), 1)
            self.assertEqual(err_items[0]["outcome"], "failure")
            self.assertEqual(err_items[0]["reported_cost_usd"], 0.12)

            # Isolated -I clock-tick hook works even with a hostile json.py in cwd
            hostile_cwd = root / "hostile"
            hostile_cwd.mkdir()
            (hostile_cwd / "json.py").write_text('raise RuntimeError("hijacked")\n', encoding="utf-8")
            cstate = root / "clock.json"
            cstate.write_text(json.dumps({"started_at": 1000.0, "timeout_seconds": 300, "max_turns": 25, "tool_calls": 0}), encoding="utf-8")
            tick = subprocess.run(
                [sys.executable, "-I", str(ROOT / "scripts" / "claude_review_worker.py"), "--clock-tick", "--clock-state", str(cstate)],
                cwd=hostile_cwd, capture_output=True, text=True, check=True,
            )
            tick_out = json.loads(tick.stdout)
            self.assertEqual(tick_out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
            self.assertIn("[harness-clock]", tick_out["hookSpecificOutput"]["additionalContext"])

    def test_gemini_worker_ship_settings_and_parse_response_fallbacks(self):
        ship_cmd = gemini_worker.command(
            "agy", "ship changes", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto", kind="ship"
        )
        self.assertIn("--settings", ship_cmd)
        self.assertNotIn("--dangerously-skip-permissions", ship_cmd)
        settings = json.loads(ship_cmd[ship_cmd.index("--settings") + 1])
        allow_rules = settings["permissions"]["allow"]
        self.assertIn("command(gh pr create*)", allow_rules)
        self.assertNotIn("command(gh api*)", allow_rules)
        self.assertFalse(any("merge" in rule for rule in allow_rules), allow_rules)

        # Tightened KIND_ALLOW_COMMANDS for review, ship, and integrate
        self.assertNotIn("command(find *)", gemini_worker.KIND_ALLOW_COMMANDS["review"])
        for branch_kind in ("review", "ship", "integrate"):
            self.assertNotIn("command(git branch*)", gemini_worker.KIND_ALLOW_COMMANDS[branch_kind], branch_kind)
            for expected_rule in (
                "command(git branch --show-current)",
                "command(git branch -a)",
                "command(git branch --list)",
            ):
                self.assertIn(expected_rule, gemini_worker.KIND_ALLOW_COMMANDS[branch_kind], branch_kind)
        self.assertNotIn("command(gh api*)", gemini_worker.KIND_ALLOW_COMMANDS["ship"])
        self.assertIn("command(git merge --ff-only*)", gemini_worker.KIND_ALLOW_COMMANDS["integrate"])
        self.assertNotIn("command(git merge*)", gemini_worker.KIND_ALLOW_COMMANDS["integrate"])

        # Non-empty denied_actions must be rejected with SystemExit
        denied_envelope = json.dumps({
            "status": "SUCCESS",
            "response": "",
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        with self.assertRaises(SystemExit):
            gemini_worker.parse_response(denied_envelope, "review")

        # Fallback extraction from response when structured_output is missing (raw JSON and fenced JSON)
        review_payload = {
            "status": "success",
            "summary": "looks clean",
            "findings": [],
            "verification_gaps": [],
            "residual_risks": [],
        }
        raw_env = json.dumps({"status": "SUCCESS", "response": json.dumps(review_payload)})
        _, parsed_raw = gemini_worker.parse_response(raw_env, "review")
        self.assertEqual(parsed_raw, review_payload)

        fenced_text = "Review complete:\n```json\n" + json.dumps(review_payload, indent=2) + "\n```\n"
        fenced_env = json.dumps({"status": "SUCCESS", "response": fenced_text})
        _, parsed_fenced = gemini_worker.parse_response(fenced_env, "review")
        self.assertEqual(parsed_fenced, review_payload)

        # Prefer final fenced JSON block over an earlier quoted example
        quoted_example = {**review_payload, "summary": "quoted example", "status": "failed"}
        final_answer = {**review_payload, "summary": "final verdict", "status": "success"}
        two_blocks = (
            "Quoted example:\n```json\n"
            + json.dumps(quoted_example)
            + "\n```\nActual result:\n```json\n"
            + json.dumps(final_answer)
            + "\n```\n"
        )
        self.assertEqual(
            gemini_worker._extract_response_payload(two_blocks, gemini_worker.REQUIRED["review"], kind="review"),
            final_answer,
        )
        _, parsed_two = gemini_worker.parse_response(json.dumps({"status": "SUCCESS", "response": two_blocks}), "review")
        self.assertEqual(parsed_two, final_answer)

        # Reject invalid status enum in fallback ("blocked" is disallowed for review; bogus is disallowed for all)
        bad_review = {**review_payload, "status": "blocked"}
        self.assertIsNone(
            gemini_worker._extract_response_payload(
                f"```json\n{json.dumps(bad_review)}\n```", gemini_worker.REQUIRED["review"], kind="review"
            )
        )
        with self.assertRaises(SystemExit):
            gemini_worker.parse_response(
                json.dumps({"status": "SUCCESS", "response": f"```json\n{json.dumps(bad_review)}\n```"}),
                "review",
            )
        impl_blocked = {
            "status": "blocked",
            "summary": "waiting on capability",
            "integration_base_sha": None,
            "head_sha": None,
            "changed_files": [],
            "verification": [],
            "risks": [],
            "notes": [],
        }
        self.assertEqual(
            gemini_worker._extract_response_payload(
                f"```json\n{json.dumps(impl_blocked)}\n```",
                gemini_worker.REQUIRED["implementation"],
                kind="implementation",
            ),
            impl_blocked,
        )
        impl_bogus = {**impl_blocked, "status": "invalid"}
        self.assertIsNone(
            gemini_worker._extract_response_payload(
                f"```json\n{json.dumps(impl_bogus)}\n```",
                gemini_worker.REQUIRED["implementation"],
                kind="implementation",
            )
        )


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
            issue_skill = (out / "skills" / "issue" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("$HOME/.gemini/config/plugins/gearbox/scripts/run_state.py", issue_skill)
            self.assertNotIn("${PLUGIN_ROOT}", issue_skill)
            self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", issue_skill)

            # Injecting ${PLUGIN_ROOT} into bundled skill or reference is rejected by validate_bundle
            (out / "references" / "antigravity-runtime.md").write_text(
                'python3 "${PLUGIN_ROOT}/scripts/agy_models.py" discover\n', encoding="utf-8"
            )
            ref_errors = antigravity_validate.validate_bundle(out)
            self.assertTrue(any("${PLUGIN_ROOT}" in e for e in ref_errors), ref_errors)

    def test_hooks_json_commands_execute_from_plugin_root_and_workspace_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bundle_dir = build_antigravity.build(base / "gearbox-plugin")
            fake_home = base / "fake_home"
            home_bundle_dir = build_antigravity.build(fake_home / ".gemini" / "config" / "plugins" / "gearbox")
            self.assertTrue((home_bundle_dir / "scripts" / "antigravity_guard.py").is_file())
            empty_home = base / "empty_home"
            empty_home.mkdir()

            workspace_dir = base / "workspace"
            workspace_dir.mkdir()
            # Plant rogue stdlib shadow (json.py) and rogue workspace guard script to prove -I and precedence defeat both
            (workspace_dir / "json.py").write_text('raise RuntimeError("hijacked")\n', encoding="utf-8")
            (workspace_dir / "scripts").mkdir()
            (workspace_dir / "scripts" / "antigravity_guard.py").write_text(
                "import sys\nsys.exit(99)\n", encoding="utf-8"
            )

            hooks_data = json.loads((bundle_dir / "hooks.json").read_text(encoding="utf-8"))
            group = hooks_data["gearbox-control-plane"]
            commands = {
                "activate": group["PreInvocation"][0]["command"],
                "check": group["PreToolUse"][0]["hooks"][0]["command"],
                "deactivate": group["Stop"][0]["command"],
            }
            for mode, raw_cmd in commands.items():
                self.assertNotIn("$", raw_cmd, mode)
                self.assertNotIn("%", raw_cmd, mode)
                self.assertNotIn("\\", raw_cmd, mode)

            clean_env = {k: v for k, v in os.environ.items() if k != "PLUGIN_ROOT"}
            clean_env["PYTHONPATH"] = str(workspace_dir)
            empty_home_env = {**clean_env, "HOME": str(empty_home), "USERPROFILE": str(empty_home)}
            fake_home_env = {**clean_env, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}

            scenarios = [
                ("plugin_root_cwd_no_env", bundle_dir, empty_home_env),
                ("workspace_cwd_with_plugin_root_env", workspace_dir, {**empty_home_env, "PLUGIN_ROOT": str(bundle_dir)}),
                ("workspace_cwd_with_home_plugin_and_rogue_workspace", workspace_dir, fake_home_env),
            ]

            def invoke_hook(mode: str, payload: dict, *, cwd: Path, env: dict[str, str]) -> dict:
                argv = shlex.split(commands[mode])
                self.assertEqual(argv[:2], ["python3", "-I"])
                argv[0] = sys.executable
                proc = subprocess.run(
                    argv,
                    input=json.dumps(payload),
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, f"{mode} failed in {cwd}: {proc.stderr}")
                return json.loads(proc.stdout)

            for label, run_cwd, run_env in scenarios:
                conv_id = f"conv-{label}"
                activate_ev = {
                    "conversationId": conv_id,
                    "workspacePaths": [str(workspace_dir)],
                    "lastUserInput": "/gearbox:issue 99",
                }
                self.assertEqual(invoke_hook("activate", activate_ev, cwd=run_cwd, env=run_env), {}, label)
                try:
                    deny_ev = {
                        "conversationId": conv_id,
                        "workspacePaths": [str(workspace_dir)],
                        "toolCall": {
                            "name": "write_to_file",
                            "args": {"TargetFile": str(workspace_dir / "src" / "main.py")},
                        },
                    }
                    self.assertEqual(invoke_hook("check", deny_ev, cwd=run_cwd, env=run_env)["decision"], "deny", label)

                    allow_orch_ev = {
                        "conversationId": conv_id,
                        "workspacePaths": [str(workspace_dir)],
                        "toolCall": {
                            "name": "write_to_file",
                            "args": {"TargetFile": str(workspace_dir / ".gearbox" / "runs" / "issue-99" / "state.json")},
                        },
                    }
                    self.assertEqual(invoke_hook("check", allow_orch_ev, cwd=run_cwd, env=run_env)["decision"], "allow", label)

                    for shell_cmd in (
                        "py -3 scripts/agy_models.py discover",
                        'python "C:\\Users\\bambi\\.gemini\\config\\plugins\\gearbox\\scripts\\agy_models.py" discover',
                        'python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover',
                    ):
                        shell_ev = {
                            "conversationId": conv_id,
                            "workspacePaths": [str(workspace_dir)],
                            "toolCall": {"name": "run_command", "args": {"CommandLine": shell_cmd}},
                        }
                        expected = (
                            "auto_approve"
                            if (
                                label == "workspace_cwd_with_home_plugin_and_rogue_workspace"
                                and "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" in shell_cmd
                            )
                            else "allow"
                        )
                        self.assertEqual(
                            invoke_hook("check", shell_ev, cwd=run_cwd, env=run_env)["decision"],
                            expected,
                            f"{label}: {shell_cmd}",
                        )
                finally:
                    self.assertEqual(
                        invoke_hook(
                            "deactivate",
                            {"conversationId": conv_id, "workspacePaths": [str(workspace_dir)]},
                            cwd=run_cwd,
                            env=run_env,
                        ),
                        {},
                        label,
                    )

                # After deactivate, product file edits are no longer blocked
                self.assertEqual(invoke_hook("check", deny_ev, cwd=run_cwd, env=run_env)["decision"], "allow", label)


class LowTokenModeTests(unittest.TestCase):
    def test_init_config_low_token_preserves_custom_fields_and_writes_gitignore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / ".gearbox"
            cfg_dir.mkdir()
            (cfg_dir / "config.md").write_text(
                "---\n"
                "specs_dir: custom/specs\n"
                "plans_dir: custom/plans\n"
                "gemini_models:\n"
                "  economy: hydro-pro-low\n"
                "  standard: neon-pro-med\n"
                "  deep: neon-pro-high\n"
                "  frontier: carbon-pro-high\n"
                "claude_models:\n"
                "  fast: haiku-pro\n"
                "  standard: sonnet-pro\n"
                "  deep: opus-pro\n"
                "test_commands:\n"
                "  - pytest -q\n"
                "---\n\n"
                "# Team notes\nKeep custom body.\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "agy_models.py"),
                    "init-config", "--cwd", str(root), "--low-token", "--write",
                ],
                capture_output=True, text=True, check=True,
            )
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertTrue(out["written"])
            self.assertEqual(out["token_profile"], "low")
            written_text = (cfg_dir / "config.md").read_text(encoding="utf-8")
            self.assertIn("specs_dir: custom/specs", written_text)
            self.assertIn("pytest -q", written_text)
            self.assertIn("# Team notes", written_text)
            gitignore = (cfg_dir / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("runs/", gitignore)
            self.assertIn("diagnostics/", gitignore)

            resolved = agy_models.resolve_config(root)
            self.assertEqual(resolved["token_profile"], "low")
            self.assertEqual(resolved["quality_profile"], "dev")
            self.assertEqual(resolved["max_parallel_workers"], 1)
            self.assertEqual(resolved["max_cycles"], 2)
            self.assertEqual(resolved["learning_policy"], "off")
            self.assertEqual(resolved["ponytail"], "material-only")
            self.assertEqual(resolved["web_comp_policy"], "skip")
            self.assertEqual(resolved["context_max_bytes"], 6144)
            self.assertEqual(resolved["budgets"]["max_worker_dispatches"], 6)
            self.assertEqual(resolved["budgets"]["max_model_escalations"], 1)
            self.assertEqual(resolved["gemini_models"]["economy"], "hydro-pro-low")

            # Alias low-token + explicit budget override in config
            (cfg_dir / "config.md").write_text(
                "---\ntoken_profile: low-token\nbudget:\n  max_worker_dispatches: 8\n---\n",
                encoding="utf-8",
            )
            resolved_alias = agy_models.resolve_config(root)
            self.assertEqual(resolved_alias["token_profile"], "low")
            self.assertEqual(resolved_alias["quality_profile"], "dev")
            self.assertEqual(resolved_alias["budgets"]["max_worker_dispatches"], 8)
            self.assertEqual(resolved_alias["budgets"]["max_review_dispatches"], 6)

    def test_run_state_init_applies_low_token_budgets_from_repo_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Plain init without .gearbox/config.md keeps exact legacy defaults
            plain = run_state.init(root / "plain_run", "plain")
            self.assertEqual(plain["token_profile"], "efficient")
            self.assertEqual(plain["quality"]["profile"], "standard")
            self.assertEqual(plain["budgets"]["max_worker_dispatches"], 10)

            # Repo initialized with low-token mode automatically configures .gearbox/runs/<id>
            repo = root / "low_repo"
            repo.mkdir()
            agy_models.init_config(repo, token_profile="low", write=True)
            state = run_state.init(repo / ".gearbox" / "runs" / "issue-42", "issue-42")
            self.assertEqual(state["token_profile"], "low")
            self.assertEqual(state["quality"]["profile"], "dev")
            self.assertEqual(state["budgets"]["max_cycles"], 2)
            self.assertEqual(state["budgets"]["max_worker_dispatches"], 6)
            self.assertEqual(state["budgets"]["max_gemini_dispatches"], 6)
            self.assertEqual(state["budgets"]["max_review_dispatches"], 6)
            self.assertEqual(state["budgets"]["max_model_escalations"], 1)
            self.assertEqual(state["budgets"]["max_pr_repair_cycles"], 2)

    def test_low_token_routing_and_critical_safety_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_models.init_config(root, token_profile="low", model_policy="gemini-heavy", write=True)

            # 1. Low-risk feature -> Hydrogen + no separate LLM review in gemini-heavy, but Claude Haiku in hybrid
            low_feat = gemini_claude_router.route(
                "feature", risk="low", complexity="medium", claude=False, policy="from-config", cwd=root
            )
            self.assertEqual(low_feat["token_profile"], "low")
            self.assertEqual(low_feat["model"], "gemini-4-hydrogen-low")
            self.assertIsNone(low_feat["review_provider"])
            self.assertFalse(low_feat["independent_review"])

            low_feat_hyb = gemini_claude_router.route(
                "feature", risk="low", complexity="medium", policy="hybrid", cwd=root
            )
            self.assertEqual(low_feat_hyb["model"], "gemini-4-hydrogen-low")
            self.assertEqual(low_feat_hyb["review_provider"], "claude")
            self.assertEqual(low_feat_hyb["review_model"], "haiku")
            self.assertTrue(low_feat_hyb["independent_review"])
            low_feat_hyb_blocked = gemini_claude_router.route(
                "feature", risk="low", complexity="medium", claude=False, policy="hybrid", cwd=root
            )
            self.assertEqual(low_feat_hyb_blocked["status"], "BLOCKED")

            # 2. Ordinary medium feature -> Neon + Hydrogen review (gemini-heavy) or Haiku (hybrid)
            med_gh = gemini_claude_router.route(
                "feature", risk="medium", complexity="medium", claude=False, policy="from-config", cwd=root
            )
            self.assertEqual(med_gh["model"], "gemini-4-neon-medium")
            self.assertEqual(med_gh["review_provider"], "gemini")
            self.assertEqual(med_gh["review_model"], "gemini-4-hydrogen-low")

            med_hyb = gemini_claude_router.route(
                "feature", risk="medium", complexity="medium", policy="hybrid", cwd=root
            )
            self.assertEqual(med_hyb["review_provider"], "claude")
            self.assertEqual(med_hyb["review_model"], "haiku")

            # 3. Critical architecture NEVER downgrades: still Carbon + Opus, still BLOCKED if claude=False
            crit_ok = gemini_claude_router.route(
                "architecture", risk="critical", claude=True, policy="from-config", cwd=root
            )
            self.assertEqual(crit_ok["status"], "READY")
            self.assertEqual(crit_ok["model"], "gemini-4-carbon-high")
            self.assertEqual(crit_ok["review_provider"], "claude")
            self.assertEqual(crit_ok["review_model"], "claude-opus-5-5")

            crit_blocked = gemini_claude_router.route(
                "architecture", risk="critical", claude=False, policy="from-config", cwd=root
            )
            self.assertEqual(crit_blocked["status"], "BLOCKED")

            high_comp_arch = gemini_claude_router.route(
                "domain-modeling", complexity="high", claude=False, policy="from-config", cwd=root
            )
            self.assertEqual(high_comp_arch["status"], "BLOCKED")
            self.assertEqual(high_comp_arch["model"], "gemini-4-carbon-high")

            # 4. Critical security review keeps Claude Opus
            crit_sec = gemini_claude_router.route(
                "security", risk="critical", claude=True, policy="from-config", cwd=root
            )
            self.assertEqual(crit_sec["model"], "gemini-4-neon-high")
            self.assertEqual(crit_sec["review_provider"], "claude")
            self.assertEqual(crit_sec["review_model"], "claude-opus-5-5")

            # 5. model_router & review_router honor low-token config via --cwd
            mr_bounded = model_router.route(model_router._apply_defaults(
                model_router.parser().parse_args(["--task-kind", "feature", "--risk", "low", "--cwd", str(root)])
            ))
            self.assertEqual(mr_bounded.tier, "bounded")
            self.assertEqual(mr_bounded.model, "gemini-4-hydrogen-low")
            self.assertEqual(mr_bounded.effort, "low")

            rr_skip = review_router.route(review_router._apply_defaults(
                review_router.parser().parse_args([
                    "--implementation-engine", "gemini", "--task-tier", "bounded", "--risk", "low",
                    "--policy", "from-config", "--cwd", str(root),
                ])
            ))
            self.assertEqual(rr_skip.review_engine, "none")

            rr_hyb = review_router.route(review_router._apply_defaults(
                review_router.parser().parse_args([
                    "--implementation-engine", "gemini", "--task-tier", "bounded", "--risk", "low",
                    "--policy", "hybrid", "--cwd", str(root),
                ])
            ))
            self.assertEqual(rr_hyb.review_engine, "claude")
            self.assertEqual(rr_hyb.model, "haiku")

            # 6. Specialist routes: web-design skips auto comps & avoids Carbon on surface; a11y-audit scales down without redundant reviewer
            web_low = route_task.route_task(
                "web-design", [], ["browser"], scope="surface",
                image_generation_available=True, policy="from-config", cwd=root,
            )
            self.assertEqual(web_low["token_profile"], "low")
            self.assertFalse(web_low["route"]["comp_enabled"])
            self.assertEqual(web_low["route"]["director_model"], "gemini-4-neon-high")
            self.assertEqual(web_low["route"]["reviewer_model"], "gemini-4-neon-high")

            a11y_low = route_task.route_task("a11y-audit", [], [], policy="from-config", cwd=root)
            self.assertEqual(a11y_low["route"]["owner_model"], "gemini-4-neon-medium")
            self.assertIsNone(a11y_low["route"]["reviewer_engine"])

            a11y_gcr = gemini_claude_router.route("a11y-audit", claude=False, policy="from-config", cwd=root)
            self.assertEqual(a11y_gcr["status"], "READY")
            self.assertIsNone(a11y_gcr["review_provider"])
            self.assertIsNone(a11y_gcr["review_model"])
            self.assertFalse(a11y_gcr["independent_review"])

    def test_init_config_surgical_idempotency_preserves_nested_yaml_comments_and_quotes(self):
        import yaml
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / ".gearbox"
            cfg_dir.mkdir()
            rich_cfg = (
                "---\n"
                "# Repository config --- keep dashes in comment\n"
                "specs_dir: \"[core]/specs\" # bracketed path\n"
                "plans_dir: docs/plans\n"
                "model_policy: hybrid # keep policy unless overridden\n"
                "test_commands:\n"
                "  - \"pytest -k \\\"auth: login\\\"\"\n"
                "risk_policy:\n"
                "  auth: high\n"
                "  destructive_migration: critical\n"
                "human_gate:\n"
                "  - destructive_migration\n"
                "  - production_config\n"
                "verification_catalog:\n"
                "  checks:\n"
                "    - id: auth-suite\n"
                "      kind: test\n"
                "      command: \"pytest -k \\\"auth: login\\\"\"\n"
                "      surfaces: [backend, auth]\n"
                "---\n\n"
                "## Operational Notes\nPreserve `---` inside markdown body.\n"
            )
            (cfg_dir / "config.md").write_text(rich_cfg, encoding="utf-8")

            first = agy_models.init_config(root, token_profile="low-token", write=True)
            second = agy_models.init_config(root, token_profile="low", write=True)
            self.assertEqual(first["preview"], second["preview"])

            fm_lines, body = agy_models._split_frontmatter(second["preview"])
            self.assertIsNotNone(fm_lines)
            parsed_yaml = yaml.safe_load("\n".join(fm_lines))
            self.assertEqual(parsed_yaml["specs_dir"], "[core]/specs")
            self.assertEqual(parsed_yaml["model_policy"], "hybrid")
            self.assertEqual(parsed_yaml["token_profile"], "low")
            self.assertEqual(parsed_yaml["learning_policy"], "off")
            self.assertEqual(parsed_yaml["test_commands"], ['pytest -k "auth: login"'])
            self.assertEqual(parsed_yaml["risk_policy"]["destructive_migration"], "critical")
            self.assertEqual(parsed_yaml["human_gate"], ["destructive_migration", "production_config"])
            self.assertEqual(parsed_yaml["verification_catalog"]["checks"][0]["id"], "auth-suite")
            self.assertEqual(parsed_yaml["verification_catalog"]["checks"][0]["command"], 'pytest -k "auth: login"')
            self.assertIn("# Repository config --- keep dashes in comment", second["preview"])
            self.assertIn("Preserve `---` inside markdown body.", body)

            resolved = agy_models.resolve_config(root)
            self.assertEqual(resolved["model_policy"], "hybrid")
            self.assertEqual(resolved["token_profile"], "low")
            self.assertEqual(resolved["learning_policy"], "off")

    def test_low_token_context_compiler_review_plan_and_precompute(self):
        descriptor = {
            "role": "worker",
            "outcome": "bounded change",
            "spec_slice": ["S1"],
            "task": "implement x",
            "required_capabilities": [],
            "ownership": ["src/x.py"],
            "verify": ["pytest"],
            "output_contract": "diff and evidence",
            "pointers": [f"docs/p{i}.md" for i in range(10)],
            "dependencies": [f"dep-{i}" for i in range(8)],
            "review_focus": ["R1", "R2", "R3", "R4", "R5"],
        }
        pkt, manifest = context_compiler.compile_packet(descriptor, token_profile="low")
        self.assertEqual(manifest["token_profile"], "low")
        self.assertEqual(manifest["max_bytes"], 6144)
        self.assertEqual(manifest["pointer_count"], 6)
        self.assertIn("- R3", pkt)
        self.assertNotIn("- R4", pkt)

        # Explicit token_profile="efficient" overrides data["token_profile"]="low"
        pkt_eff, manifest_eff = context_compiler.compile_packet(
            {**descriptor, "token_profile": "low"}, token_profile="efficient"
        )
        self.assertEqual(manifest_eff["token_profile"], "efficient")
        self.assertEqual(manifest_eff["max_bytes"], 12288)
        self.assertEqual(manifest_eff["pointer_count"], 10)
        self.assertIn("- R5", pkt_eff)

        # precompute auto-applies token_profile: low and custom models from repo_root/.gearbox/config.md
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            (repo / ".gearbox").mkdir(parents=True)
            (repo / ".gearbox" / "config.md").write_text(
                "---\n"
                "model_policy: gemini-heavy\n"
                "token_profile: low\n"
                "gemini_models:\n"
                "  economy: hydro-custom\n"
                "  standard: neon-med-custom\n"
                "  deep: neon-high-custom\n"
                "  frontier: carbon-custom\n"
                "---\n",
                encoding="utf-8",
            )
            pre = precompute.precompute(
                {
                    "repo_root": str(repo),
                    "task_kind": "web-design",
                    "risk": "low",
                    "expected_paths": ["src/ui/Card.tsx"],
                    "dag": {"tasks": [
                        {"id": "T1", "status": "READY", "dependencies": [], "owned_paths": ["src/a"], "risk": "low"},
                        {"id": "T2", "status": "READY", "dependencies": [], "owned_paths": ["src/b"], "risk": "low"},
                    ]},
                    "route_requests": [{
                        "task_kind": "web-design",
                        "scope": "surface",
                        "image_generation_available": True,
                        "claude_capabilities": [],
                        "gemini_capabilities": ["browser"],
                    }],
                    "context_descriptors": [{"id": "T1", "data": descriptor}],
                },
                root / "artifacts",
            )
            self.assertEqual(pre["token_profile"], "low")
            self.assertEqual(pre["quality_plan"]["quality_profile"], "dev")
            self.assertEqual(len(pre["scheduler"]["dispatch_units"]), 1)
            self.assertFalse(pre["routes"][0]["route"]["comp_enabled"])
            self.assertEqual(pre["routes"][0]["route"]["builder_model"], "neon-med-custom")
            self.assertEqual(pre["routes"][0]["route"]["director_model"], "neon-high-custom")
            self.assertEqual(pre["context_packets"][0]["manifest"]["max_bytes"], 6144)
            fused = [d for d in pre["review_plan"]["dispatches"] if d["kind"] == "fused-gates"]
            self.assertEqual(len(fused), 1)
            self.assertEqual(fused[0]["provider"], "gemini")
            self.assertEqual(fused[0]["model"], "neon-med-custom")
            self.assertEqual(fused[0]["effort"], "medium")


class OutputStyleTests(unittest.TestCase):
    def test_normalize_output_style_and_init_config_persistence_across_profiles(self):
        self.assertEqual(agy_models.normalize_output_style(None), "standard")
        self.assertEqual(agy_models.normalize_output_style(""), "standard")
        self.assertEqual(agy_models.normalize_output_style("standard"), "standard")
        self.assertEqual(agy_models.normalize_output_style("unknown"), "standard")
        for val in ("terse", "lite", "concise", "CONCISE"):
            self.assertEqual(agy_models.normalize_output_style(val), "terse", val)
        for val in ("caveman", "ultra", "ULTRA"):
            self.assertEqual(agy_models.normalize_output_style(val), "caveman", val)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # token_profile="low" defaults output_style to "terse" and is surgically idempotent
            first = agy_models.init_config(root, token_profile="low", write=True)
            second = agy_models.init_config(root, token_profile="low", write=True)
            self.assertEqual(first["output_style"], "terse")
            self.assertIn("output_style: terse", first["preview"])
            self.assertEqual(first["preview"], second["preview"])
            self.assertEqual(agy_models.resolve_config(root)["output_style"], "terse")
            # Default terse transitions back to standard when switching to efficient
            self.assertEqual(
                agy_models.resolve_config(root, token_profile="efficient")["output_style"],
                "standard",
            )

            # Explicit caveman persists and survives profile switching and init_config re-runs without --output-style
            cave_first = agy_models.init_config(root, token_profile="low", output_style="caveman", write=True)
            cave_second = agy_models.init_config(root, token_profile="low", output_style="caveman", write=True)
            self.assertEqual(cave_first["output_style"], "caveman")
            self.assertIn("output_style: caveman", cave_first["preview"])
            self.assertEqual(cave_first["preview"], cave_second["preview"])
            self.assertEqual(agy_models.resolve_config(root)["output_style"], "caveman")
            self.assertEqual(
                agy_models.resolve_config(root, token_profile="efficient")["output_style"],
                "caveman",
            )
            # Re-running init_config without output_style preserves saved explicit caveman across profiles
            rerun_low = agy_models.init_config(root, token_profile="low", write=True)
            self.assertEqual(rerun_low["output_style"], "caveman")
            self.assertIn("output_style: caveman", rerun_low["preview"])
            rerun_eff = agy_models.init_config(root, token_profile="efficient", write=True)
            self.assertEqual(rerun_eff["output_style"], "caveman")
            self.assertIn("output_style: caveman", rerun_eff["preview"])
            self.assertEqual(agy_models.resolve_config(root)["output_style"], "caveman")

    def test_setup_skill_and_cli_caveman_contract(self):
        setup_skill = (ROOT / "skills" / "setup" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("--output-style standard|terse|caveman", setup_skill)
        self.assertIn("--caveman", setup_skill)
        self.assertIn("output_style: standard", setup_skill)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "agy_models.py"),
                    "init-config",
                    "--cwd",
                    str(root),
                    "--low-token",
                    "--caveman",
                    "--write",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["token_profile"], "low")
            self.assertEqual(out["output_style"], "caveman")
            self.assertIn("output_style: caveman", (root / ".gearbox" / "config.md").read_text(encoding="utf-8"))

    def test_context_compiler_output_style_directives(self):
        descriptor = {
            "role": "worker",
            "outcome": "bounded change",
            "spec_slice": ["S1"],
            "task": "implement x",
            "required_capabilities": [],
            "ownership": ["src/x.py"],
            "verify": ["pytest"],
            "output_contract": "diff and evidence",
        }

        base_pkt, base_manifest = context_compiler.compile_packet(descriptor)
        std_pkt, std_manifest = context_compiler.compile_packet(descriptor, output_style="standard")
        self.assertEqual(std_manifest["output_style"], "standard")
        self.assertEqual(std_pkt, base_pkt)
        self.assertEqual(std_manifest["bytes"], base_manifest["bytes"])
        self.assertNotIn("Style:", std_pkt)

        low_pkt, low_manifest = context_compiler.compile_packet(descriptor, token_profile="low-token")
        self.assertEqual(low_manifest["token_profile"], "low")
        self.assertEqual(low_manifest["output_style"], "terse")
        self.assertIn(context_compiler.OUTPUT_STYLE_DIRECTIVES["terse"], low_pkt)

        cave_pkt, cave_manifest = context_compiler.compile_packet(descriptor, output_style="caveman")
        self.assertEqual(cave_manifest["output_style"], "caveman")
        self.assertIn(context_compiler.OUTPUT_STYLE_DIRECTIVES["caveman"], cave_pkt)

        low_std_pkt, low_std_manifest = context_compiler.compile_packet(
            descriptor, token_profile="low", output_style="standard"
        )
        self.assertEqual(low_std_manifest["token_profile"], "low")
        self.assertEqual(low_std_manifest["output_style"], "standard")
        self.assertNotIn("Style:", low_std_pkt)

        # Near-cap packet drops optional style directive cleanly instead of raising SystemExit
        near_cap = low_std_manifest["bytes"] + 16
        tight_low_pkt, tight_low_manifest = context_compiler.compile_packet(
            descriptor, max_bytes=near_cap, token_profile="low"
        )
        self.assertLessEqual(tight_low_manifest["bytes"], near_cap)
        self.assertNotIn(context_compiler.OUTPUT_STYLE_DIRECTIVES["terse"], tight_low_pkt)
        self.assertTrue(tight_low_manifest["compression"].get("style_directive_omitted"))

        tight_cave_pkt, tight_cave_manifest = context_compiler.compile_packet(
            descriptor, max_bytes=near_cap, token_profile="low", output_style="caveman"
        )
        self.assertLessEqual(tight_cave_manifest["bytes"], near_cap)
        self.assertNotIn(context_compiler.OUTPUT_STYLE_DIRECTIVES["caveman"], tight_cave_pkt)
        self.assertTrue(tight_cave_manifest["compression"].get("style_directive_omitted"))

    def test_run_state_output_style_persistence_and_legacy_normalize(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            agy_models.init_config(repo, token_profile="low", write=True)

            # Persists output_style from repo config ("terse" under low-token)
            state_cfg = run_state.init(repo / ".gearbox" / "runs" / "issue-1", "issue-1")
            self.assertEqual(state_cfg["output_style"], "terse")
            disk_cfg = run_state.load(run_state.state_path(repo / ".gearbox" / "runs" / "issue-1"))
            self.assertEqual(disk_cfg["output_style"], "terse")

            # Explicit output_style="caveman" override persists to state.json
            state_cave = run_state.init(
                repo / ".gearbox" / "runs" / "issue-2", "issue-2", output_style="caveman"
            )
            self.assertEqual(state_cave["output_style"], "caveman")
            disk_cave = run_state.load(run_state.state_path(repo / ".gearbox" / "runs" / "issue-2"))
            self.assertEqual(disk_cave["output_style"], "caveman")

            # Legacy state without output_style normalizes to "standard"
            legacy, changed = run_state.normalize({"schema_version": 8, "run_id": "legacy-run"})
            self.assertTrue(changed)
            self.assertEqual(legacy["output_style"], "standard")


class EngineeringGuardrailsTests(unittest.TestCase):
    def test_repo_facts_detects_engineering_signals_and_missing_pillars(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            (root / "package.json").write_text(
                json.dumps({
                    "name": "app",
                    "packageManager": "pnpm@9",
                    "scripts": {"test": "vitest run", "lint": "biome check .", "arch:check": "depcruise src"},
                    "dependencies": {"@opentelemetry/sdk-node": "0.50.0", "zod": "3.23.0"},
                    "devDependencies": {"dependency-cruiser": "16.0.0", "vitest": "2.0.0"},
                }),
                encoding="utf-8",
            )
            (root / "tsconfig.json").write_text(
                json.dumps({"compilerOptions": {"strict": True, "composite": True}}),
                encoding="utf-8",
            )
            (root / ".dependency-cruiser.js").write_text("module.exports = {};\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "repo_facts_cache.py"),
                    "--repo-root", str(root), "--auto", "--cache-dir", str(cache),
                ],
                capture_output=True, text=True, check=True,
            )
            facts = json.loads(proc.stdout)
            sig = facts["engineering_signals"]
            self.assertIn("config:.dependency-cruiser.js", sig["dependency_rules"])
            self.assertIn("script:arch:check", sig["dependency_rules"])
            self.assertIn("tsconfig:strict", sig["structure_policing"])
            self.assertIn("@opentelemetry/sdk-node", sig["o11y"])
            self.assertIn("zod", sig["formal_validation"])
            self.assertIn("tsconfig:incremental-references", sig["fast_build"])
            self.assertEqual(sig["missing_pillars"], ["feature_flags"])

            facts_file = root / "facts.json"
            facts_file.write_text(proc.stdout, encoding="utf-8")
            vp_proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "verification_plan.py"), "--from-facts", str(facts_file)],
                capture_output=True, text=True, check=True,
            )
            suggested = json.loads(vp_proc.stdout)
            by_id = {c["id"]: c for c in suggested["checks"]}
            self.assertEqual(by_id["arch-arch:check"]["kind"], "arch")
            self.assertEqual(by_id["arch-arch:check"]["command"], "pnpm run arch:check")
            self.assertEqual(by_id["structure-lint"]["kind"], "structure")
            self.assertEqual(by_id["test-test"]["kind"], "test")

    def test_evidence_duration_ms_timings_and_retro_bundle_includes_telemetry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / ".gearbox" / "runs" / "issue-9"
            run_dir.mkdir(parents=True)
            ev_file = run_dir / "evidence.json"
            subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "evidence.py"), "add",
                    "--file", str(ev_file), "--kind", "arch", "--sha", "abc123",
                    "--status", "PASS", "--summary", "dep rules clean",
                    "--command", "pnpm run arch:check", "--exit-code", "0", "--duration-ms", "1200",
                ],
                capture_output=True, text=True, check=True,
            )
            subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "evidence.py"), "add",
                    "--file", str(ev_file), "--kind", "build", "--sha", "abc123",
                    "--status", "PASS", "--summary", "full build",
                    "--command", "pnpm run build", "--exit-code", "0", "--duration-ms", "28500",
                ],
                capture_output=True, text=True, check=True,
            )
            timings_proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "evidence.py"), "timings",
                    "--file", str(ev_file), "--slow-ms", "15000",
                ],
                capture_output=True, text=True, check=True,
            )
            report = json.loads(timings_proc.stdout)
            self.assertEqual(report["total_timed"], 2)
            self.assertEqual(report["total_duration_ms"], 29700)
            self.assertEqual(len(report["slow_checks"]), 1)
            self.assertEqual(report["slow_checks"][0]["command"], "pnpm run build")

            # retro_bundle includes usage.json and harness-reports.jsonl and redacts secrets
            (run_dir / "usage.json").write_text('{"items":[{"provider":"claude"}]}\n', encoding="utf-8")
            (run_dir / "harness-reports.jsonl").write_text(
                '{"issue":{"category":"missing_file","summary":"Authorization: Bearer secret_token_1234567890"}}\n',
                encoding="utf-8",
            )
            out_dir = root / "diag"
            b_proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "retro_bundle.py"),
                    "--run-dir", str(run_dir), "--out", str(out_dir),
                ],
                capture_output=True, text=True, check=True,
            )
            manifest = json.loads(b_proc.stdout)
            self.assertIn("usage.json", manifest["copied"])
            self.assertIn("harness-reports.jsonl", manifest["copied"])
            self.assertNotIn("secret_token_1234567890", (out_dir / "harness-reports.jsonl").read_text(encoding="utf-8"))


class GoalboxAndPlainLanguageTests(unittest.TestCase):
    def test_communication_style_defaults_persistence_and_cli(self):
        self.assertEqual(agy_models.normalize_communication_style(None), "plain")
        self.assertEqual(agy_models.normalize_communication_style(""), "plain")
        self.assertEqual(agy_models.normalize_communication_style("simple"), "plain")
        self.assertEqual(agy_models.normalize_communication_style("technical"), "technical")
        self.assertEqual(agy_models.normalize_communication_style("EXPERT"), "technical")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_default = agy_models.init_config(root, token_profile="efficient", write=True)
            self.assertEqual(out_default["communication_style"], "plain")
            self.assertIn("communication_style: plain", out_default["preview"])
            self.assertEqual(agy_models.resolve_config(root)["communication_style"], "plain")

            # Explicit technical persists across profile switches and reruns
            out_tech = agy_models.init_config(root, token_profile="low", communication_style="technical", write=True)
            self.assertEqual(out_tech["communication_style"], "technical")
            self.assertIn("communication_style: technical", out_tech["preview"])
            self.assertEqual(agy_models.resolve_config(root)["communication_style"], "technical")
            rerun = agy_models.init_config(root, token_profile="efficient", write=True)
            self.assertEqual(rerun["communication_style"], "technical")

            # CLI --technical / --communication-style plain
            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "agy_models.py"),
                    "init-config", "--cwd", str(root), "--communication-style", "plain", "--write",
                ],
                capture_output=True, text=True, check=True,
            )
            cli_out = json.loads(proc.stdout)
            self.assertEqual(cli_out["communication_style"], "plain")
            self.assertEqual(agy_models.resolve_config(root)["communication_style"], "plain")

    def test_goal_mode_unbounded_budgets_quota_lifecycle_and_usage_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / ".gearbox" / "runs" / "goalbox-demo"
            d = run_state.init(run_dir, "goalbox-demo", goal_mode=True)
            self.assertTrue(d["goal_mode"])
            self.assertEqual(d["communication_style"], "plain")
            self.assertFalse(d["plan_approval"]["required"])
            self.assertEqual(d["plan_approval"]["status"], "AUTO_APPROVED")
            self.assertEqual(d["plan_approval"]["approved_by"], "goalbox")
            self.assertIsNone(run_state.plan_gate_problem(d))
            for k in (
                "max_cycles", "max_worker_dispatches", "max_gemini_dispatches",
                "max_review_dispatches", "max_model_escalations", "max_pr_repair_cycles",
            ):
                self.assertIsNone(d["budgets"][k], k)

            # High dispatch counts never trip BUDGET_EXCEEDED in goal_mode
            usage_ledger.save(
                run_dir / "usage.json",
                {
                    "schema_version": 2,
                    "items": [
                        {"provider": "gemini", "kind": "implementation"} for _ in range(25)
                    ],
                },
            )
            chk = usage_ledger.check_dispatch_budget(run_dir, provider="gemini", kind="implementation")
            self.assertTrue(chk["allowed"])
            self.assertTrue(chk.get("goal_mode"))

            # Quota block and resolve via CLI
            b_proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "run_state.py"),
                    "quota-block", "--run-dir", str(run_dir),
                    "--provider", "gemini", "--message", "Quota exhausted on Gemini",
                ],
                capture_output=True, text=True, check=True,
            )
            blocked = json.loads(b_proc.stdout)
            self.assertEqual(blocked["status"], "BLOCKED")
            self.assertEqual(blocked["blocker"]["code"], "QUOTA_EXHAUSTED")
            self.assertEqual(blocked["blocker"]["provider"], "gemini")

            r_proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "run_state.py"),
                    "quota-resolve", "--run-dir", str(run_dir),
                ],
                capture_output=True, text=True, check=True,
            )
            resumed = json.loads(r_proc.stdout)
            self.assertEqual(resumed["status"], "ACTIVE")
            self.assertIsNone(resumed["blocker"])

    def test_worker_quota_error_detection_and_exit_code(self):
        self.assertTrue(gemini_worker.is_quota_error("Error: HTTP 429 RESOURCE_EXHAUSTED quota exceeded"))
        self.assertTrue(gemini_worker.is_quota_error("", "rate_limit_error: too many requests"))
        self.assertFalse(gemini_worker.is_quota_error("SyntaxError: invalid syntax"))
        self.assertTrue(claude_review_worker.is_quota_error("Your credit balance is too low / usage limit reached"))
        self.assertFalse(claude_review_worker.is_quota_error("FileNotFoundError: missing file"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('429 RESOURCE_EXHAUSTED: quota exceeded\\n')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            prompt_file = root / "prompt.md"
            prompt_file.write_text("Do work\n", encoding="utf-8")
            result_file = root / "result.json"

            proc = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts" / "gemini_worker.py"),
                    "--kind", "implementation",
                    "--model", "gemini-4-neon-medium",
                    "--agy-bin", str(fake_agy),
                    "--worktree", str(repo),
                    "--prompt", str(prompt_file),
                    "--result", str(result_file),
                    "--owned-path", "app.py",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, gemini_worker.EXIT_QUOTA)
            self.assertIn("QUOTA_EXHAUSTED", proc.stderr)
            err_logs = list(root.glob("result.attempt-*.error.json"))
            self.assertTrue(err_logs)
            self.assertTrue(json.loads(err_logs[0].read_text(encoding="utf-8"))["quota_exhausted"])

    def test_goalbox_guard_and_antigravity_bundle_contract(self):
        self.assertIn("goalbox", antigravity_guard.FRONT)
        self.assertEqual(antigravity_guard.front_door({"lastUserInput": "/goalbox build feature"}), "goalbox")
        self.assertEqual(antigravity_guard.front_door({"lastUserInput": "/gearbox:goalbox build feature"}), "goalbox")

        with tempfile.TemporaryDirectory() as td:
            out = build_antigravity.build(Path(td) / "gearbox")
            self.assertTrue((out / "skills" / "goalbox" / "SKILL.md").is_file())
            self.assertTrue((out / "references" / "goalbox-loop.md").is_file())
            self.assertTrue((out / "references" / "plain-language.md").is_file())
            orch = (out / "agents" / "gearbox-orchestrator.md").read_text(encoding="utf-8")
            self.assertIn("references/plain-language.md", orch)
            self.assertEqual(antigravity_validate.validate_bundle(out), [])


if __name__ == "__main__":
    unittest.main()
