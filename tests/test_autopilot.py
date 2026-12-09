from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts import autopilot as ap


def issue(n, state="OPEN", labels=("autopilot",), body=""):
    return {"number": n, "title": f"Issue {n}", "state": state, "labels": [{"name": l} for l in labels], "body": body}


def pr(n, closes=(), labels=()):
    return {"number": n, "labels": [{"name": l} for l in labels], "closingIssuesReferences": [{"number": c} for c in closes]}


class FakeGitHub:
    """Just enough of gh/git/claude for the autopilot loop; `claude` opens a PR closing the issue unless told not to."""

    def __init__(self, issues, prs=(), checks=("pass",), files=("src/a.ts",), child_opens_pr=True, on_claude=None):
        self.issues, self.prs = list(issues), list(prs)
        self.checks, self.files, self.child_opens_pr = list(checks), list(files), child_opens_pr
        self.on_claude = on_claude
        self.calls: list[list[str]] = []
        self.next_pr = 100

    def __call__(self, args, cwd, timeout=None):
        self.calls.append(list(args))
        if args[0] == "claude":
            if self.on_claude is not None:
                return self.on_claude(self, args, cwd, timeout)
            n = int(args[2].split()[1]) if args[2].startswith("/gearbox:issue") else None
            if n and self.child_opens_pr:
                self.prs.append(pr(self.next_pr, closes=[n]))
                self.next_pr += 1
            return 0, "done", ""
        if args[:3] == ["gh", "issue", "list"]:
            return 0, json.dumps(self.issues), ""
        if args[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps(self.prs), ""
        if args[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps({"state": "OPEN", "isDraft": False, "headRefOid": "abc123",
                                  "files": [{"path": f} for f in self.files]}), ""
        if args[:3] == ["gh", "pr", "checks"]:
            bucket = self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]
            return (0, "[]", "") if bucket is None else (0, json.dumps([{"name": "verify", "bucket": bucket}]), "")
        if args[:3] == ["gh", "pr", "merge"]:
            n = int(args[3])
            merged = next(p for p in self.prs if p["number"] == n)
            self.prs.remove(merged)
            for i in self.issues:
                if i["number"] in {c["number"] for c in merged["closingIssuesReferences"]}:
                    i["state"] = "CLOSED"
            return 0, "", ""
        if args[:2] == ["gh", "issue"] or args[:2] == ["gh", "pr"]:
            if args[2] == "edit":
                for item in self.issues if args[1] == "issue" else self.prs:
                    if item["number"] == int(args[3]):
                        if "--remove-label" in args:
                            lbl = args[args.index("--remove-label") + 1]
                            item["labels"] = [l for l in item["labels"] if l["name"] != lbl]
                        else:
                            lbl = args[args.index("--add-label") + 1] if "--add-label" in args else ap.NEEDS_HUMAN
                            if lbl not in {l["name"] for l in item["labels"]}:
                                item["labels"].append({"name": lbl})
            return 0, "", ""
        return 0, "", ""  # git, sh

    def merges(self):
        return [c for c in self.calls if c[:3] == ["gh", "pr", "merge"]]


class ParsingTests(unittest.TestCase):
    def test_dependency_lines_in_french_and_english(self):
        body = "## Dépendances\nDépend de #2\nDepends on #3, #4\nBlocked by #5\nVoir aussi #9"
        self.assertEqual(ap.parse_deps(body), [2, 3, 4, 5])
        self.assertEqual(ap.parse_deps(None), [])

    def test_targets(self):
        for t in ("owner/name", "https://github.com/owner/name", "https://github.com/owner/name.git", "git@github.com:owner/name.git"):
            self.assertEqual(ap.parse_target(t), ("owner", "name"), t)
        self.assertIsNone(ap.parse_target("not a repo"))

    def test_config_overrides_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".gearbox").mkdir()
            (Path(d) / ".gearbox" / "config.md").write_text("```yaml\nautopilot_label: ready\nautopilot_deploy: npm run deploy\nother: x\n```\n")
            cfg = ap.load_config(Path(d))
        self.assertEqual(cfg["autopilot_label"], "ready")
        self.assertEqual(cfg["autopilot_deploy"], "npm run deploy")
        self.assertEqual(cfg["base_branch"], "main")
        self.assertNotIn("other", cfg)

    def test_guarded_paths_match_dirs_and_files(self):
        guarded = [".github/", ".gearbox/config.md"]
        self.assertEqual(ap.guarded_hits([".github/workflows/x.yml", ".gearbox/config.md", ".githubx", "src/a"], guarded),
                         [".github/workflows/x.yml", ".gearbox/config.md"])


class SelectionTests(unittest.TestCase):
    def test_next_ready_respects_dependencies_humans_and_open_prs(self):
        issues = [issue(1, state="CLOSED"), issue(2, body="Dépend de #1"), issue(3, body="Dépend de #4"),
                  issue(4), issue(5, labels=("autopilot", "needs-human")), issue(6, labels=())]
        self.assertEqual(ap.next_ready(issues, [], "autopilot")["number"], 2)
        self.assertEqual(ap.next_ready(issues, [pr(10, closes=[2])], "autopilot")["number"], 4)
        self.assertIsNone(ap.next_ready([issue(7, body="Dépend de #99")], [], "autopilot"), "unknown dependency is not closed")

    def test_pending_pr_skips_prs_flagged_for_a_human(self):
        issues = [issue(1), issue(2)]
        self.assertEqual(ap.pending_pr(issues, [pr(10, closes=[1], labels=("needs-human",)), pr(11, closes=[2])], "autopilot")[0]["number"], 11)
        self.assertIsNone(ap.pending_pr(issues, [pr(12, closes=[42])], "autopilot"))


class MergeGateTests(unittest.TestCase):
    repo = Path(".")

    def test_guarded_path_blocks_without_merging(self):
        gh = FakeGitHub([issue(1)], [pr(10, closes=[1])], files=(".github/workflows/verify.yml",))
        verdict = ap.merge_gate(self.repo, 10, [".github/"], 60, gh, lambda s: None)
        self.assertEqual(verdict["status"], "BLOCKED")
        self.assertEqual(gh.merges(), [])

    def test_failed_check_blocks(self):
        gh = FakeGitHub([issue(1)], [pr(10, closes=[1])], checks=("fail",))
        verdict = ap.merge_gate(self.repo, 10, [], 60, gh, lambda s: None)
        self.assertTrue(verdict["checks_failed"])
        self.assertEqual(gh.merges(), [])

    def test_waits_for_pending_then_merges_on_exact_head(self):
        gh = FakeGitHub([issue(1)], [pr(10, closes=[1])], checks=("pending", "pass"))
        verdict = ap.merge_gate(self.repo, 10, [], 60, gh, lambda s: None)
        self.assertEqual(verdict["status"], "MERGED")
        self.assertIn("--match-head-commit", gh.merges()[0])
        self.assertEqual(gh.merges()[0][-1], "abc123")

    def test_no_checks_is_never_green(self):
        gh = FakeGitHub([issue(1)], [pr(10, closes=[1])], checks=(None,))
        self.assertEqual(ap.merge_gate(self.repo, 10, [], 0, gh, lambda s: None)["status"], "BLOCKED")
        self.assertEqual(gh.merges(), [])


class DrainTests(unittest.TestCase):
    def pilot(self, gh):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return ap.Autopilot(Path(tmp.name), dict(ap.DEFAULTS), gh, lambda s: None, Path(tmp.name) / "logs")

    def test_drains_backlog_in_dependency_order_with_one_child_per_issue(self):
        gh = FakeGitHub([issue(1), issue(2, body="Dépend de #1"), issue(3, body="Dépend de #2")])
        stop = self.pilot(gh).drain(max_merges=10, max_hours=1)
        self.assertEqual(stop, "backlog empty")
        children = [c[2] for c in gh.calls if c[0] == "claude"]
        self.assertEqual(children, [f"/gearbox:issue {n} --auto --ship --follow-pr" for n in (1, 2, 3)])
        self.assertEqual(len(gh.merges()), 3)

    def test_issue_without_pr_is_flagged_and_dependents_wait(self):
        gh = FakeGitHub([issue(1), issue(2, body="Dépend de #1")], child_opens_pr=False)
        stop = self.pilot(gh).drain(max_merges=10, max_hours=1)
        self.assertTrue(stop.startswith("backlog blocked"), stop)
        self.assertIn(ap.NEEDS_HUMAN, ap.labels_of(gh.issues[0]))
        self.assertEqual(gh.merges(), [])

    def test_red_pr_gets_one_repair_then_a_human(self):
        gh = FakeGitHub([issue(1)], checks=("fail",))
        stop = self.pilot(gh).drain(max_merges=10, max_hours=1)
        self.assertTrue(any(c[0] == "claude" and c[2].startswith("/gearbox:continue-pr") for c in gh.calls))
        self.assertTrue(stop.startswith("backlog blocked"), stop)
        self.assertEqual(gh.merges(), [])

    def test_pause_issue_stops_before_any_work(self):
        gh = FakeGitHub([issue(1), issue(2, labels=(ap.PAUSE,))])
        self.assertEqual(self.pilot(gh).drain(max_merges=10, max_hours=1), "paused by an open autopilot-pause issue")
        self.assertFalse(any(c[0] == "claude" for c in gh.calls))

    def test_flag_failure_does_not_loop_on_the_same_pr(self):
        gh = FakeGitHub([issue(1)], checks=("fail",))
        real = gh.__call__
        gh_no_labels = lambda args, cwd, timeout=None: (1, "", "label not found") if args[2:3] == ["edit"] else real(args, cwd, timeout)
        stop = self.pilot(gh_no_labels).drain(max_merges=10, max_hours=1)
        repairs = [c for c in gh.calls if c[0] == "claude" and c[2].startswith("/gearbox:continue-pr")]
        self.assertEqual(len(repairs), 1)
        self.assertTrue(stop.startswith("backlog"), stop)

    def test_merge_budget(self):
        gh = FakeGitHub([issue(1), issue(2)])
        self.assertEqual(self.pilot(gh).drain(max_merges=1, max_hours=1), "merge budget reached")
        self.assertEqual(len(gh.merges()), 1)

    def test_low_token_forwards_flag_to_issue_repair_and_resume(self):
        gh = FakeGitHub([issue(1)], checks=("fail", "pass"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        (repo / ".gearbox").mkdir()
        (repo / ".gearbox" / "config.md").write_text("---\ntoken_profile: low-token\n---\n", encoding="utf-8")
        cfg = ap.load_config(repo)
        self.assertEqual(cfg["token_profile"], "low-token")
        pilot = ap.Autopilot(repo, cfg, gh, lambda s: None, repo / "logs")
        stop = pilot.drain(max_merges=10, max_hours=1)
        self.assertEqual(stop, "backlog empty")
        children = [c[2] for c in gh.calls if c[0] == "claude"]
        self.assertEqual(
            children,
            [
                "/gearbox:issue 1 --auto --ship --follow-pr --token-profile low",
                "/gearbox:continue-pr 100 --auto --token-profile low",
            ],
        )
        resumed = ap.build_resume_prompt(7, {"q": "yes"}, approve_plan=True, token_profile="low-token")
        self.assertTrue(
            resumed.splitlines()[0].endswith("--approve-plan --token-profile low"),
            resumed.splitlines()[0],
        )
        default_resumed = ap.build_resume_prompt(7, {"q": "yes"}, approve_plan=True, token_profile="efficient")
        self.assertNotIn("--token-profile", default_resumed.splitlines()[0])

        # Explicit --token-profile efficient or strict overrides token_profile: low in .gearbox/config.md
        for explicit_tp in ("efficient", "strict"):
            gh_ov = FakeGitHub([issue(1)], checks=("fail", "pass"))
            cfg_ov = ap.load_config(repo)
            cfg_ov["token_profile"] = explicit_tp
            cfg_ov["token_profile_explicit"] = "true"
            pilot_ov = ap.Autopilot(repo, cfg_ov, gh_ov, lambda s: None, repo / f"logs-{explicit_tp}")
            self.assertEqual(pilot_ov.drain(max_merges=10, max_hours=1), "backlog empty")
            children_ov = [c[2] for c in gh_ov.calls if c[0] == "claude"]
            self.assertEqual(
                children_ov,
                [
                    f"/gearbox:issue 1 --auto --ship --follow-pr --token-profile {explicit_tp}",
                    f"/gearbox:continue-pr 100 --auto --token-profile {explicit_tp}",
                ],
            )
            resumed_ov = ap.build_resume_prompt(
                7, {"q": "yes"}, approve_plan=True, token_profile=explicit_tp, explicit_token_profile=True
            )
            self.assertTrue(resumed_ov.splitlines()[0].endswith(f"--approve-plan --token-profile {explicit_tp}"))




def _write_spec_blocked(repo: Path, issue_num: int, questions: list[dict]) -> Path:
    run_dir = repo / ".gearbox" / "runs" / f"issue-{issue_num}"
    run_dir.mkdir(parents=True, exist_ok=True)
    clar = {"status": "NEEDS_INPUT", "round": 1, "questions": questions, "answers": {}, "assumptions": []}
    state = {
        "run_id": f"issue-{issue_num}",
        "status": "BLOCKED",
        "phase": "SPEC",
        "blocker": {"code": "SPEC_BLOCKED", "message": "Need product decision"},
        "clarification": clar,
        "pending": [f"clarification:{q['id']}" for q in questions],
    }
    (run_dir / "spec-clarification.json").write_text(json.dumps(clar), encoding="utf-8")
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return run_dir


class EscalationTests(unittest.TestCase):
    def pilot(self, gh):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return ap.Autopilot(Path(tmp.name), dict(ap.DEFAULTS), gh, lambda s: None, Path(tmp.name) / "logs")

    def test_spec_blocked_child_escalates_without_labelling_or_merging(self):
        questions = [{"id": "pk-cooldown", "decision": "Cooldown origin?", "options": [{"id": "a", "label": "Creation"}]}]

        def on_claude(gh, args, cwd, timeout):
            _write_spec_blocked(cwd, 1, questions)
            return 0, "Need answer for pk-cooldown", ""

        gh = FakeGitHub([issue(1), issue(2, body="Dépend de #1")], on_claude=on_claude)
        pilot = self.pilot(gh)
        stop = pilot.drain(max_merges=10, max_hours=1)
        self.assertEqual(stop, "needs_human")
        self.assertIsNotNone(pilot.pending_human)
        self.assertEqual(pilot.pending_human["issue"], 1)
        self.assertEqual(pilot.pending_human["questions"], questions)
        self.assertNotIn(ap.NEEDS_HUMAN, ap.labels_of(gh.issues[0]))
        self.assertEqual(gh.merges(), [])

    def test_human_input_and_awaiting_approval_escalate(self):
        for status, blocker, hi in (
            ("BLOCKED", {"code": "HUMAN_INPUT_REQUIRED", "message": "Approve UI"}, {"status": "NEEDS_INPUT", "questions": [{"id": "ui", "decision": "OK?"}]}),
            ("AWAITING_APPROVAL", {"code": "PLAN_APPROVAL_REQUIRED", "message": "Approve plan"}, {"status": "UNSET", "questions": []}),
        ):
            def on_claude(gh, args, cwd, timeout, _s=status, _b=blocker, _h=hi):
                run_dir = cwd / ".gearbox" / "runs" / "issue-1"
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "state.json").write_text(json.dumps({
                    "run_id": "issue-1", "status": _s, "phase": "SPEC", "blocker": _b, "human_input": _h,
                }), encoding="utf-8")
                return 0, "waiting", ""

            gh = FakeGitHub([issue(1)], on_claude=on_claude)
            pilot = self.pilot(gh)
            self.assertEqual(pilot.drain(max_merges=10, max_hours=1), "needs_human")
            self.assertEqual(pilot.pending_human["blocker"]["code"], blocker["code"])

    def test_resume_issue_applies_answers_merges_and_continues_queue(self):
        questions = [{"id": "pk-cooldown", "decision": "Cooldown origin?"}]

        def on_claude(gh, args, cwd, timeout):
            prompt = args[2]
            if prompt.startswith("/gearbox:issue 1 "):
                _write_spec_blocked(cwd, 1, questions)
                return 0, "SPEC_BLOCKED", ""
            if prompt.startswith("/gearbox:resume issue-1 "):
                resp = json.loads((cwd / ".gearbox" / "runs" / "issue-1" / "human-response.json").read_text(encoding="utf-8"))
                self.assertEqual(resp["answers"], {"pk-cooldown": "between-steps"})
                gh.prs.append(pr(gh.next_pr, closes=[1]))
                gh.next_pr += 1
                return 0, "resumed and shipped", ""
            if prompt.startswith("/gearbox:issue 2 "):
                gh.prs.append(pr(gh.next_pr, closes=[2]))
                gh.next_pr += 1
                return 0, "done 2", ""
            return 0, "", ""

        gh = FakeGitHub([issue(1, labels=("autopilot", "needs-human")), issue(2, body="Dépend de #1")], on_claude=on_claude)
        pilot = self.pilot(gh)
        _write_spec_blocked(pilot.repo, 1, questions)
        (pilot.repo / ".gearbox" / "runs" / "issue-1" / ".lock").write_text("{}", encoding="utf-8")

        stop = pilot.drain(max_merges=10, max_hours=1, resume_issue=1, answers={"pk-cooldown": "between-steps"})
        self.assertEqual(stop, "backlog empty")
        self.assertEqual(len(gh.merges()), 2)
        self.assertNotIn(ap.NEEDS_HUMAN, ap.labels_of(gh.issues[0]))
        state = json.loads((pilot.repo / ".gearbox" / "runs" / "issue-1" / "state.json").read_text(encoding="utf-8"))
        clar = json.loads((pilot.repo / ".gearbox" / "runs" / "issue-1" / "spec-clarification.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "ACTIVE")
        self.assertEqual(state["clarification"]["status"], "ANSWERED")
        self.assertIsNone(state["blocker"])
        self.assertEqual(clar["status"], "ANSWERED")
        self.assertFalse((pilot.repo / ".gearbox" / "runs" / "issue-1" / ".lock").exists())

    def test_resumed_run_hitting_second_checkpoint_escalates_again(self):
        questions = [{"id": "pk-cooldown", "decision": "Cooldown origin?"}]

        def on_claude(gh, args, cwd, timeout):
            run_dir = cwd / ".gearbox" / "runs" / "issue-1"
            (run_dir / "state.json").write_text(json.dumps({
                "run_id": "issue-1",
                "status": "BLOCKED",
                "phase": "IMPLEMENT",
                "blocker": {"code": "UI_APPROVAL_REQUIRED", "message": "Approve mockups"},
                "human_input": {"status": "NEEDS_INPUT", "questions": [{"id": "mockup", "decision": "Approve 4 screens?"}]},
            }), encoding="utf-8")
            return 0, "Need mockup approval", ""

        gh = FakeGitHub([issue(1)], on_claude=on_claude)
        pilot = self.pilot(gh)
        _write_spec_blocked(pilot.repo, 1, questions)
        stop = pilot.drain(max_merges=10, max_hours=1, resume_issue=1, answers={"pk-cooldown": "between-steps"})
        self.assertEqual(stop, "needs_human")
        self.assertEqual(pilot.pending_human["blocker"]["code"], "UI_APPROVAL_REQUIRED")
        self.assertEqual(pilot.pending_human["questions"][0]["id"], "mockup")

    def test_no_escalate_flags_github_with_questions_and_continues(self):
        questions = [{"id": "pk-cooldown", "decision": "Cooldown origin?", "options": [{"id": "a", "label": "Creation"}]}]

        def on_claude(gh, args, cwd, timeout):
            if args[2].startswith("/gearbox:issue 1 "):
                _write_spec_blocked(cwd, 1, questions)
                return 0, "SPEC_BLOCKED", ""
            gh.prs.append(pr(gh.next_pr, closes=[2]))
            gh.next_pr += 1
            return 0, "done", ""

        gh = FakeGitHub([issue(1), issue(2)], on_claude=on_claude)
        pilot = self.pilot(gh)
        stop = pilot.drain(max_merges=10, max_hours=1, escalate_questions=False)
        self.assertTrue(stop.startswith("backlog blocked"), stop)
        self.assertIn(ap.NEEDS_HUMAN, ap.labels_of(gh.issues[0]))
        self.assertEqual(len(gh.merges()), 1)
        comments = [c for c in gh.calls if c[:3] == ["gh", "issue", "comment"]]
        self.assertTrue(any("pk-cooldown" in c[c.index("--body") + 1] for c in comments))

    def test_existing_local_spec_blocked_escalates_without_launching_child(self):
        gh = FakeGitHub([issue(1, labels=("autopilot", "needs-human")), issue(2, body="Dépend de #1")])
        pilot = self.pilot(gh)
        _write_spec_blocked(pilot.repo, 1, [{"id": "pk-cooldown", "decision": "Cooldown?"}])
        stop = pilot.drain(max_merges=10, max_hours=1)
        self.assertEqual(stop, "needs_human")
        self.assertEqual(pilot.pending_human["issue"], 1)
        self.assertFalse(any(c[0] == "claude" for c in gh.calls))

    def test_parse_answer_args(self):
        with tempfile.TemporaryDirectory() as td:
            af = Path(td) / "answers.json"
            af.write_text(json.dumps({"answers": {"q1": "from-file"}, "response": "file note"}), encoding="utf-8")
            ans, resp = ap.parse_answer_args(["q2=a=b=c"], af, "")
            self.assertEqual(ans, {"q1": "from-file", "q2": "a=b=c"})
            self.assertEqual(resp, "file note")

    def test_claude_child_command_forwards_effort_budget_cache_and_resource_signals(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            cfg = dict(ap.DEFAULTS)
            cfg.update({
                "autopilot_runner": "claude",
                "autopilot_model": "claude-opus-5-5",
                "autopilot_effort": "high",
                "autopilot_max_budget_usd": "4.5",
            })
            pilot = ap.Autopilot(repo, cfg, lambda a, c, t=None: (0, "", ""), lambda s: None, repo / "logs")
            cmd = pilot.build_child_command("/gearbox:issue 7 --auto --ship --follow-pr", timeout=1800)
            self.assertEqual(cmd[:3], ["claude", "-p", "/gearbox:issue 7 --auto --ship --follow-pr"])
            self.assertIn("--exclude-dynamic-system-prompt-sections", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-5")
            self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
            self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "4.5")
            sys_prompt = cmd[cmd.index("--append-system-prompt") + 1]
            self.assertIn("wall_timeout=1800s", sys_prompt)
            self.assertIn("max_budget_usd=$4.5", sys_prompt)
            self.assertIn("effort=high", sys_prompt)


if __name__ == "__main__":
    unittest.main()
