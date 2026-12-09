#!/usr/bin/env python3
"""Drain a repository's labelled GitHub issue backlog without a human in the loop.

Each issue runs in its own fresh `agy -p` or `claude -p` process for
`/gearbox:issue N --auto --ship --follow-pr`, so every issue starts from a fresh context.
The only way a PR reaches the base branch is `merge_gate`: every check green on the exact
head commit and no guarded path touched. Anything else is labelled `needs-human`, explained
in a comment, and skipped.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

try:
    from . import agy_models
except ImportError:
    import agy_models

NEEDS_HUMAN = "needs-human"
PAUSE = "autopilot-pause"
HUMAN_BLOCKER_CODES = {"SPEC_BLOCKED", "PLAN_APPROVAL_REQUIRED", "HUMAN_INPUT_REQUIRED", "UI_APPROVAL_REQUIRED"}
DEFAULTS = {
    "base_branch": "main",
    "autopilot_label": "autopilot",
    "autopilot_max_merges": "10",
    "autopilot_max_hours": "8",
    "autopilot_guarded_paths": ".github/,.claude/,.agents/,.gearbox/config.md",
    "autopilot_deploy": "",
    "autopilot_permission_mode": "auto",
    "autopilot_check_timeout_min": "30",
    "autopilot_escalate_questions": "true",
    "autopilot_runner": "auto",
    "autopilot_model": "",
    "autopilot_effort": "",
    "autopilot_max_budget_usd": "",
    "autopilot_agy_mode": "auto",
    "autopilot_agy_no_sandbox": "false",
    "gemini_bin": "agy",
    "orchestrator_model": "",
    "token_profile": "",
}
MAX_CONSECUTIVE_FAILURES = 3
DEP_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:d[ée]pend(?:\s+de|ances?)|depend(?:s\s+on|enc(?:y|ies))|blocked\s+by|requires)(?::)?(?:\*\*)?(?:\s*:|\s|$)",
    re.I,
)
GITHUB_SLUG = re.compile(r"^(?:https://github\.com/|git@github\.com:)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")

# (args, cwd, timeout) -> (returncode, stdout, stderr); injectable for tests.
Runner = Callable[[list, Path, "float | None"], "tuple[int, str, str]"]


def default_runner(args: list, cwd: Path, timeout: float | None = None) -> tuple[int, str, str]:
    try:
        env = os.environ.copy()
        if args and Path(str(args[0])).name.lower() in {"claude", "claude.exe"}:
            env.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0")
        p = subprocess.run(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def parse_deps(body: str | None) -> list[int]:
    """Issue numbers named on a dependency line ("Dépend de #2", "Depends on #3, #4", "Blocked by #5")."""
    deps: set[int] = set()
    for line in (body or "").splitlines():
        if DEP_LINE.search(line):
            deps.update(int(n) for n in re.findall(r"#(\d+)", line))
    return sorted(deps)


def load_config(repo: Path) -> dict[str, str]:
    """Flat `key: value` lines from .gearbox/config.md over DEFAULTS (the file is YAML-ish markdown)."""
    cfg = dict(DEFAULTS)
    path = repo / ".gearbox" / "config.md"
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^([a-z_]+):\s*(.*?)\s*$", line)
            if m and m.group(1) in cfg:
                cfg[m.group(1)] = agy_models._strip_inline_comment(m.group(2)).strip("'\"")
    return cfg


def parse_target(target: str) -> tuple[str, str] | None:
    m = GITHUB_SLUG.match(target.strip())
    return (m.group(1), m.group(2)) if m else None


def resolve_target(target: str, workspace: Path, run: Runner = default_runner) -> Path:
    """A local clone path for a directory, an owner/name slug, or a GitHub URL (cloned if missing)."""
    local = Path(target).expanduser()
    if local.is_dir():
        return local.resolve()
    slug = parse_target(target)
    if not slug:
        raise SystemExit(f"autopilot: not a directory nor a GitHub repository: {target}")
    dest = workspace.expanduser() / slug[0] / slug[1]
    if (dest / ".git").is_dir():
        run(["git", "fetch", "--quiet"], dest, 300)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        code, _, err = run(["gh", "repo", "clone", f"{slug[0]}/{slug[1]}", str(dest)], dest.parent, 600)
        if code:
            raise SystemExit(f"autopilot: clone failed: {err.strip()}")
    return dest


def labels_of(item: dict) -> set[str]:
    return {label["name"] for label in item.get("labels", [])}


def closing_numbers(pr: dict) -> set[int]:
    return {ref["number"] for ref in pr.get("closingIssuesReferences", [])}


def next_ready(issues: list[dict], open_prs: list[dict], label: str) -> dict | None:
    """Lowest-numbered open labelled issue with every dependency closed and no open PR already on it."""
    state = {i["number"]: i["state"] for i in issues}
    taken = set().union(*(closing_numbers(p) for p in open_prs)) if open_prs else set()
    for issue in sorted(issues, key=lambda i: i["number"]):
        tags = labels_of(issue)
        if issue["state"] != "OPEN" or label not in tags or NEEDS_HUMAN in tags or issue["number"] in taken:
            continue
        if all(state.get(dep) == "CLOSED" for dep in parse_deps(issue.get("body"))):
            return issue
    return None


def pending_pr(issues: list[dict], open_prs: list[dict], label: str) -> tuple[dict, int] | None:
    """An open PR (not flagged for a human) that closes an open labelled issue: finish it before new work."""
    ours = {i["number"] for i in issues if i["state"] == "OPEN" and label in labels_of(i)}
    for pr in sorted(open_prs, key=lambda p: p["number"]):
        hit = closing_numbers(pr) & ours
        if hit and NEEDS_HUMAN not in labels_of(pr):
            return pr, min(hit)
    return None


def guarded_hits(paths: list[str], guarded: list[str]) -> list[str]:
    return [p for p in paths if any(p == g or (g.endswith("/") and p.startswith(g)) for g in guarded)]


def merge_gate(repo: Path, pr: int, guarded: list[str], check_timeout: float,
               run: Runner = default_runner, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Merge only when the PR is open, touches no guarded path, and every check passed on the exact head."""
    code, out, err = run(["gh", "pr", "view", str(pr), "--json", "state,isDraft,headRefOid,files"], repo, 60)
    if code:
        return {"status": "BLOCKED", "reason": f"cannot read PR: {err.strip()}"}
    view = json.loads(out)
    if view["state"] != "OPEN" or view["isDraft"]:
        return {"status": "BLOCKED", "reason": "PR is not open or is a draft"}
    hits = guarded_hits([f["path"] for f in view.get("files", [])], guarded)
    if hits:
        return {"status": "BLOCKED", "reason": f"guarded paths changed: {', '.join(hits)}"}
    head = view["headRefOid"]
    deadline = time.monotonic() + check_timeout
    while True:
        # `gh pr checks` exits non-zero while checks are pending or failed; the JSON is what matters.
        _, out, _ = run(["gh", "pr", "checks", str(pr), "--json", "name,bucket"], repo, 60)
        checks = json.loads(out) if out.strip().startswith("[") else []
        buckets = {c["bucket"] for c in checks}
        if checks and buckets & {"fail", "cancel"}:
            failed = [c["name"] for c in checks if c["bucket"] in {"fail", "cancel"}]
            return {"status": "BLOCKED", "reason": f"checks failed: {', '.join(failed)}", "checks_failed": True}
        if checks and buckets <= {"pass", "skipping"} and "pass" in buckets:
            break
        if time.monotonic() > deadline:
            return {"status": "BLOCKED", "reason": "no checks reported" if not checks else "checks still pending at timeout"}
        sleep(30)
    # --match-head-commit refuses the merge if anything was pushed after the checks ran.
    code, _, err = run(["gh", "pr", "merge", str(pr), "--squash", "--delete-branch", "--match-head-commit", head], repo, 120)
    if code:
        return {"status": "BLOCKED", "reason": f"merge refused: {err.strip()}"}
    return {"status": "MERGED", "head": head}


def read_human_handoff(repo: Path, issue_num: int, log_path: Path | None = None) -> dict | None:
    """Return structured human-input handoff metadata if issue-<N> is paused waiting on a human."""
    run_dir = repo / ".gearbox" / "runs" / f"issue-{issue_num}"
    state_path = run_dir / "state.json"
    clar_path = run_dir / "spec-clarification.json"
    state = _read_json(state_path) or {}
    clar = _read_json(clar_path) or {}
    if not state and not clar:
        return None
    blocker = state.get("blocker") or {}
    state_clar = state.get("clarification") or {}
    human_input = state.get("human_input") or {}
    hi_questions = human_input.get("questions") or []
    clar_questions = (
        (state_clar.get("questions") if state_clar.get("status") != "ANSWERED" else None)
        or (clar.get("questions") if clar.get("status") != "ANSWERED" else None)
        or []
    )
    if blocker.get("code") == "SPEC_BLOCKED":
        questions = clar_questions or hi_questions
    else:
        questions = hi_questions or clar_questions
    assumptions = state_clar.get("assumptions") or clar.get("assumptions") or []
    status = state.get("status")
    waiting = False
    if status in {"BLOCKED", "AWAITING_APPROVAL"}:
        if (
            state_clar.get("status") == "NEEDS_INPUT"
            or human_input.get("status") == "NEEDS_INPUT"
            or bool(questions)
            or blocker.get("code") in HUMAN_BLOCKER_CODES
            or status == "AWAITING_APPROVAL"
        ):
            waiting = True
    elif not state and clar.get("status") == "NEEDS_INPUT" and bool(questions):
        waiting = True
    if not waiting:
        return None
    summary = ""
    if log_path and log_path.is_file():
        summary = log_path.read_text(encoding="utf-8", errors="replace")[-4000:].strip()
    return {
        "issue": issue_num,
        "run_id": state.get("run_id") or f"issue-{issue_num}",
        "run_dir": str(run_dir),
        "state_path": str(state_path) if state_path.is_file() else None,
        "clarification_path": str(clar_path) if clar_path.is_file() else None,
        "log_path": str(log_path) if (log_path and log_path.is_file()) else None,
        "phase": state.get("phase"),
        "status": status or ("BLOCKED" if clar else None),
        "blocker": blocker or None,
        "questions": questions,
        "assumptions": assumptions,
        "summary": summary,
    }


def format_questions_comment(handoff: dict) -> str:
    """Format blocker details and questions for a GitHub issue comment."""
    blocker = handoff.get("blocker") or {}
    lines = [blocker.get("message") or blocker.get("code") or "Human input required."]
    questions = handoff.get("questions") or []
    if questions:
        lines.append("")
        for idx, q in enumerate(questions, 1):
            qid = q.get("id") or f"q{idx}"
            lines.append(f"{idx}. `{qid}`: {q.get('decision') or q.get('question') or ''}".rstrip())
            for opt in q.get("options") or []:
                lines.append(f"   - `{opt.get('id', '')}`: {opt.get('label', '')}".rstrip())
    return "\n".join(lines)


def parse_answer_args(raw_answers: list[str], answers_file: Path | None = None,
                      response: str = "") -> tuple[dict[str, str], str]:
    """Parse --answers-file and repeated --answer KEY=VALUE flags into (answers_dict, response_text)."""
    answers: dict[str, str] = {}
    file_response = ""
    if answers_file:
        data = json.loads(Path(answers_file).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SystemExit(f"autopilot: answers file must be a JSON object: {answers_file}")
        if "answers" in data and isinstance(data["answers"], dict):
            answers.update({str(k): str(v) for k, v in data["answers"].items()})
            if isinstance(data.get("response"), str):
                file_response = data["response"]
        else:
            answers.update({str(k): str(v) for k, v in data.items()})
    for item in raw_answers:
        if "=" not in item:
            raise SystemExit(f"autopilot: --answer must be KEY=VALUE (got {item!r})")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise SystemExit(f"autopilot: --answer key cannot be empty (got {item!r})")
        answers[key] = value
    combined_response = response.strip() or file_response.strip()
    return answers, combined_response


def apply_human_answers(repo: Path, issue_num: int, answers: dict[str, str],
                        response: str = "", approve_plan: bool = False) -> Path:
    """Persist human answers/response into issue-<N>'s run artifacts and clear the active blocker."""
    run_dir = repo / ".gearbox" / "runs" / f"issue-{issue_num}"
    run_dir.mkdir(parents=True, exist_ok=True)
    response_path = run_dir / "human-response.json"
    _write_json(response_path, {
        "issue": issue_num,
        "answers": answers,
        "response": response,
        "approve_plan": approve_plan,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    clar_path = run_dir / "spec-clarification.json"
    clar = _read_json(clar_path)
    if clar is not None and answers:
        clar_answers = dict(clar.get("answers") or {})
        clar_answers.update(answers)
        clar["answers"] = clar_answers
        qids = {q.get("id") for q in clar.get("questions") or [] if isinstance(q, dict) and q.get("id")}
        if qids <= set(clar_answers):
            clar["status"] = "ANSWERED"
        _write_json(clar_path, clar)
    state_path = run_dir / "state.json"
    state = _read_json(state_path)
    if state is not None:
        blocker_code = (state.get("blocker") or {}).get("code")
        hi = state.get("human_input") or {}
        if blocker_code == "SPEC_BLOCKED":
            sc = state.setdefault("clarification", {"status": "UNSET", "round": 0, "questions": [], "answers": {}})
            sc_answers = dict(sc.get("answers") or {})
            sc_answers.update(answers)
            sc["answers"] = sc_answers
            qids = {q.get("id") for q in sc.get("questions") or [] if isinstance(q, dict) and q.get("id")}
            if (qids and qids <= set(sc_answers)) or (not qids and (answers or response)):
                sc["status"] = "ANSWERED"
                state["blocker"] = None
                state["status"] = "ACTIVE"
                state["phase"] = "SPEC"
                state["pending"] = []
        elif blocker_code in {"HUMAN_INPUT_REQUIRED", "UI_APPROVAL_REQUIRED"} or hi.get("status") == "NEEDS_INPUT":
            hi_answers = dict(hi.get("answers") or {})
            hi_answers.update(answers)
            hi["answers"] = hi_answers
            hi["response"] = response or hi.get("response", "")
            hi["status"] = "ANSWERED"
            state["human_input"] = hi
            state["blocker"] = None
            state["status"] = "ACTIVE"
            state["pending"] = [x for x in state.get("pending") or [] if not str(x).startswith("human:")]
        state["updated_at"] = int(time.time())
        _write_json(state_path, state)
    (run_dir / ".lock").unlink(missing_ok=True)
    return response_path


def _format_token_profile_flag(token_profile: str | None, *, explicit: bool = False) -> str:
    raw = (token_profile or "").strip()
    if not raw and not explicit:
        return ""
    tp = agy_models.normalize_token_profile(raw)
    if tp in {"low", "strict"} or explicit:
        return f" --token-profile {tp}"
    return ""


def build_resume_prompt(issue_num: int, answers: dict[str, str],
                        response: str = "", approve_plan: bool = False,
                        token_profile: str = "", *,
                        explicit_token_profile: bool = False) -> str:
    """Build the /gearbox:resume command prompt carrying the human's answers back into the child run."""
    cmd = f"/gearbox:resume issue-{issue_num} --auto --ship --follow-pr"
    if approve_plan:
        cmd += " --approve-plan"
    cmd += _format_token_profile_flag(token_profile, explicit=explicit_token_profile)
    parts = [cmd]
    if answers:
        formatted = "\n".join(f"- {k}: {v}" for k, v in answers.items())
        parts.append(f"Human answers:\n{formatted}")
    if response:
        parts.append(f"Human response:\n{response}")
    parts.append(
        "Incorporate these human answers into the spec/run state (already persisted in "
        f".gearbox/runs/issue-{issue_num}/human-response.json), do not re-ask answered questions, "
        "and continue through PR creation and shipping. If a later human approval or clarification "
        "is required, persist the blocker/questions in state.json and stop cleanly."
    )
    return "\n\n".join(parts)


class Autopilot:
    def __init__(self, repo: Path, cfg: dict[str, str], run: Runner = default_runner,
                 sleep: Callable[[float], None] = time.sleep, log_dir: Path | None = None):
        self.repo, self.cfg, self.run, self.sleep = repo, cfg, run, sleep
        self.label = cfg["autopilot_label"]
        self.guarded = [g.strip() for g in cfg["autopilot_guarded_paths"].split(",") if g.strip()]
        self.log_dir = log_dir or repo / ".gearbox" / "runs" / f"autopilot-{time.strftime('%Y%m%d-%H%M%S')}"
        self.events: list[dict] = []
        self.given_up: set[int] = set()  # issues/PRs flagged this run, never retried even if labelling failed
        self.pending_human: dict | None = None

    def gh_json(self, *args: str) -> list | dict:
        code, out, err = self.run(["gh", *args], self.repo, 120)
        if code:
            raise RuntimeError(f"gh {' '.join(args[:2])} failed: {err.strip()}")
        return json.loads(out)

    def note(self, **event) -> None:
        event["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.events.append(event)
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def flag(self, number: int, kind: str, reason: str) -> None:
        self.given_up.add(number)
        self.run(["gh", kind, "edit", str(number), "--add-label", NEEDS_HUMAN], self.repo, 60)
        self.run(["gh", kind, "comment", str(number), "--body",
                  f"Autopilot stopped here and needs a human.\n\nReason: {reason}"], self.repo, 60)

    def resolve_runner(self) -> tuple[str, str]:
        requested = (self.cfg.get("autopilot_runner") or "auto").strip().lower()
        agy_bin = (self.cfg.get("gemini_bin") or "agy").strip() or "agy"
        if requested == "agy":
            return "agy", agy_bin
        if requested == "claude":
            return "claude", "claude"
        if shutil.which(agy_bin) and (not shutil.which("claude") or bool((self.cfg.get("orchestrator_model") or "").strip())):
            return "agy", agy_bin
        return "claude", "claude"

    def build_child_command(self, prompt: str, timeout: float | None = None) -> list[str]:
        kind, binary = self.resolve_runner()
        if kind == "agy":
            resolved_cfg = agy_models.resolve_config(self.repo)
            model = (
                (self.cfg.get("autopilot_model") or "").strip()
                or (self.cfg.get("orchestrator_model") or "").strip()
                or resolved_cfg["orchestrator_model"]
            )
            mode = (self.cfg.get("autopilot_agy_mode") or "auto").strip() or "auto"
            cmd = [binary, "-p", prompt, "--model", model]
            if mode and mode != "default":
                cmd += ["--mode", mode]
            no_sandbox = (self.cfg.get("autopilot_agy_no_sandbox") or "false").strip().lower() in {"1", "true", "yes", "on"}
            if mode in {"auto", "accept-edits", "default"} and not no_sandbox:
                cmd.append("--sandbox")
            return cmd
        cmd = [
            binary,
            "-p", prompt,
            "--permission-mode", self.cfg["autopilot_permission_mode"],
            "--exclude-dynamic-system-prompt-sections",
        ]
        model = (self.cfg.get("autopilot_model") or "").strip()
        if model:
            cmd += ["--model", model]
        effort = (self.cfg.get("autopilot_effort") or "").strip().lower()
        if effort in {"low", "medium", "high", "xhigh", "max"}:
            cmd += ["--effort", effort]
        budget_raw = (self.cfg.get("autopilot_max_budget_usd") or "").strip()
        budget_val: float | None = None
        if budget_raw:
            try:
                parsed = float(budget_raw)
                if parsed > 0:
                    budget_val = parsed
                    cmd += ["--max-budget-usd", f"{parsed:.4f}".rstrip("0").rstrip(".")]
            except ValueError:
                pass
        signals: list[str] = []
        if timeout is not None and timeout > 0:
            signals.append(f"wall_timeout={int(timeout)}s (~{max(1, int(round(timeout / 60)))}m)")
        if budget_val is not None:
            signals.append(f"max_budget_usd=${budget_val:g}")
        if effort in {"low", "medium", "high", "xhigh", "max"}:
            signals.append(f"effort={effort}")
        if signals:
            cmd += [
                "--append-system-prompt",
                (
                    "Unattended Gearbox autopilot child run. "
                    f"Real resource limits: {', '.join(signals)}. "
                    "Plan around these limits, keep required human/merge approvals intact, "
                    "do not stop early while work remains inside the budget, and record any "
                    "missing file, broken credential, or failing harness tool clearly."
                ),
            ]
        return cmd

    def child(self, prompt: str, name: str, timeout: float) -> int:
        """One fresh orchestrator process per unit of work; its transcript goes to the run log."""
        self.log_dir.mkdir(parents=True, exist_ok=True)
        code, out, err = self.run(self.build_child_command(prompt, timeout=timeout), self.repo, timeout)
        (self.log_dir / f"{name}.log").write_text(out + ("\n--- stderr ---\n" + err if err else ""), encoding="utf-8")
        return code

    def sync_base(self) -> None:
        base = self.cfg["base_branch"]
        self.run(["git", "switch", "--quiet", base], self.repo, 60)
        self.run(["git", "pull", "--quiet", "--ff-only"], self.repo, 300)

    def _explicit_token_profile(self) -> bool:
        return (self.cfg.get("token_profile_explicit") or "").strip().lower() in {"1", "true", "yes", "on"}

    def _token_profile_suffix(self) -> str:
        return _format_token_profile_flag(self.cfg.get("token_profile"), explicit=self._explicit_token_profile())

    def finish_pr(self, pr: int, issue: int, remaining: float) -> bool:
        timeout = float(self.cfg["autopilot_check_timeout_min"]) * 60
        verdict = merge_gate(self.repo, pr, self.guarded, timeout, self.run, self.sleep)
        if verdict.get("checks_failed"):
            self.note(event="repair", pr=pr, reason=verdict["reason"])
            self.child(f"/gearbox:continue-pr {pr} --auto{self._token_profile_suffix()}", f"pr-{pr}-repair", remaining)
            verdict = merge_gate(self.repo, pr, self.guarded, timeout, self.run, self.sleep)
        if verdict["status"] != "MERGED":
            self.flag(pr, "pr", verdict["reason"])
            self.flag(issue, "issue", f"PR #{pr} blocked: {verdict['reason']}")
            self.note(event="blocked", issue=issue, pr=pr, reason=verdict["reason"])
            return False
        self.note(event="merged", issue=issue, pr=pr, head=verdict["head"])
        self.sync_base()
        deploy = self.cfg["autopilot_deploy"]
        if deploy:
            shell_cmd = ["sh", "-c", deploy] if (os.name != "nt" or shutil.which("sh")) else ["cmd", "/c", deploy]
            code, out, err = self.run(shell_cmd, self.repo, 1800)
            self.note(event="deploy", ok=code == 0, output=(out or err).strip()[-500:])
        return True

    def _escalate_handoff(self, issue_num: int, title: str, handoff: dict) -> str:
        handoff["title"] = title
        self.pending_human = handoff
        self.note(
            event="needs_human",
            issue=issue_num,
            title=title,
            blocker=handoff.get("blocker"),
            questions=handoff.get("questions"),
            run_dir=handoff.get("run_dir"),
            log_path=handoff.get("log_path"),
        )
        return "needs_human"

    def _handle_child_outcome(self, n: int, title: str, log_name: str, end: float, escalate: bool) -> tuple[str, bool]:
        prs = self.gh_json("pr", "list", "--state", "open", "--json", "number,labels,closingIssuesReferences")
        pr = next((p for p in prs if n in closing_numbers(p)), None)
        if pr:
            ok = self.finish_pr(pr["number"], n, end - time.monotonic())
            return ("merged" if ok else "failed"), ok
        handoff = read_human_handoff(self.repo, n, self.log_dir / f"{log_name}.log")
        if handoff and escalate:
            self._escalate_handoff(n, title, handoff)
            return "escalate", False
        self.sync_base()
        if handoff:
            self.flag(n, "issue", format_questions_comment(handoff))
            self.note(
                event="blocked",
                issue=n,
                reason=(handoff.get("blocker") or {}).get("code") or "needs_human",
                questions=handoff.get("questions"),
            )
            return "blocked", False
        self.flag(n, "issue", f"the Gearbox run produced no open PR closing #{n}; see {self.log_dir}/{log_name}.log")
        self.note(event="blocked", issue=n, reason="no PR")
        return "blocked", False

    def drain(self, max_merges: int, max_hours: float, *, resume_issue: int | None = None,
              answers: dict[str, str] | None = None, response: str = "",
              approve_plan: bool = False, escalate_questions: bool | None = None) -> str:
        escalate = (
            escalate_questions
            if escalate_questions is not None
            else self.cfg.get("autopilot_escalate_questions", "true").lower() not in {"0", "false", "no", "off"}
        )
        code, out, _ = self.run(["git", "status", "--porcelain", "--untracked-files=no"], self.repo, 60)
        if code or out.strip():
            return "dirty working tree: commit or stash local changes first"
        for name, color in ((NEEDS_HUMAN, "D93F0B"), (PAUSE, "FBCA04"), (self.label, "2347D8")):
            self.run(["gh", "label", "create", name, "--color", color], self.repo, 60)  # fails harmlessly if it exists
        if resume_issue is None:
            self.sync_base()
        end = time.monotonic() + max_hours * 3600
        merged = failures = 0
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return "time budget reached"
            if merged >= max_merges:
                return "merge budget reached"
            if failures >= MAX_CONSECUTIVE_FAILURES:
                return f"{failures} consecutive failures"
            issues = self.gh_json("issue", "list", "--state", "all", "--limit", "1000",
                                  "--json", "number,title,state,labels,body")
            if any(i["state"] == "OPEN" and PAUSE in labels_of(i) for i in issues):
                return "paused by an open autopilot-pause issue"
            if resume_issue is not None:
                n = resume_issue
                resume_issue = None
                target_issue = next((i for i in issues if i["number"] == n), None)
                title = target_issue["title"] if target_issue else f"Issue #{n}"
                if answers or response or approve_plan:
                    apply_human_answers(self.repo, n, answers or {}, response, approve_plan)
                self.run(["gh", "issue", "edit", str(n), "--remove-label", NEEDS_HUMAN], self.repo, 60)
                self.note(event="resume", issue=n, title=title)
                self.child(
                    build_resume_prompt(
                        n,
                        answers or {},
                        response,
                        approve_plan,
                        token_profile=self.cfg.get("token_profile", ""),
                        explicit_token_profile=self._explicit_token_profile(),
                    ),
                    f"issue-{n}-resume",
                    remaining,
                )
                outcome, ok = self._handle_child_outcome(n, title, f"issue-{n}-resume", end, escalate)
                if outcome == "escalate":
                    return "needs_human"
                merged, failures = (merged + 1, 0) if ok else (merged, failures + 1)
                continue
            prs = self.gh_json("pr", "list", "--state", "open", "--json", "number,labels,closingIssuesReferences")
            prs = [p for p in prs if p["number"] not in self.given_up]
            left = [i["number"] for i in issues if i["state"] == "OPEN" and self.label in labels_of(i)]
            issues = [i for i in issues if i["number"] not in self.given_up or i["state"] != "OPEN"]
            pending = pending_pr(issues, prs, self.label)
            if pending:
                ok = self.finish_pr(pending[0]["number"], pending[1], remaining)
                merged, failures = (merged + 1, 0) if ok else (merged, failures + 1)
                continue
            issue = next_ready(issues, prs, self.label)
            if not issue:
                if left and escalate:
                    for open_issue in sorted((i for i in issues if i["state"] == "OPEN" and self.label in labels_of(i)), key=lambda i: i["number"]):
                        handoff = read_human_handoff(self.repo, open_issue["number"])
                        if handoff:
                            return self._escalate_handoff(open_issue["number"], open_issue["title"], handoff)
                return f"backlog blocked, waiting on a human: {left}" if left else "backlog empty"
            n = issue["number"]
            self.note(event="start", issue=n, title=issue["title"])
            self.child(f"/gearbox:issue {n} --auto --ship --follow-pr{self._token_profile_suffix()}", f"issue-{n}", remaining)
            outcome, ok = self._handle_child_outcome(n, issue["title"], f"issue-{n}", end, escalate)
            if outcome == "escalate":
                return "needs_human"
            merged, failures = (merged + 1, 0) if ok else (merged, failures + 1)


def acquire_lock(repo: Path) -> Path | None:
    # Inside .git so the lock never shows up as a working-tree change.
    lock = repo / ".git" / "gearbox-autopilot.lock"
    if lock.exists():
        try:
            os.kill(int(lock.read_text().strip()), 0)
            return None  # a live autopilot already owns this repository
        except (ValueError, OSError):
            pass  # stale lock from a dead process
    lock.write_text(str(os.getpid()), encoding="utf-8")
    return lock


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("action", choices=["run", "queue"])
    p.add_argument("target", help="local clone, owner/name, or GitHub URL")
    p.add_argument("--workspace", default="~/gearbox-autopilot", help="where owner/name targets are cloned")
    p.add_argument("--max-merges", type=int)
    p.add_argument("--max-hours", type=float)
    p.add_argument("--runner", choices=["auto", "agy", "claude"], help="Override autopilot_runner from .gearbox/config.md")
    p.add_argument("--model", help="Override autopilot_model (e.g. configured Neon slug for agy)")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="Override autopilot_effort for Claude child runs")
    p.add_argument("--max-budget-usd", type=float, help="Optional hard USD budget backstop per Claude child run")
    p.add_argument("--low-token", action="store_true", help="Run child Gearbox issues in low-token mode")
    p.add_argument("--token-profile", choices=["low", "low-token", "efficient", "strict"], help="Override token_profile from .gearbox/config.md")
    p.add_argument("--no-escalate", action="store_true", help="flag needs-human on GitHub instead of pausing for orchestrator answers")
    p.add_argument("--resume-issue", type=int, help="resume a paused issue run with human answers before draining the queue")
    p.add_argument("--answer", action="append", default=[], help="human answer in KEY=VALUE form (repeatable)")
    p.add_argument("--response", default="", help="free-form human response or decision text for --resume-issue")
    p.add_argument("--answers-file", type=Path, help="JSON file containing human answers for --resume-issue")
    p.add_argument("--approve-plan", action="store_true", help="approve a pending plan/checkpoint when resuming")
    a = p.parse_args(argv)
    if default_runner(["gh", "auth", "status"], Path.cwd(), 30)[0]:
        print(json.dumps({"stop": "preflight failed: `gh auth status` must succeed"}))
        return 1
    answers, response = parse_answer_args(a.answer, a.answers_file, a.response)
    repo = resolve_target(a.target, Path(a.workspace))
    cfg = load_config(repo)
    if a.runner:
        cfg["autopilot_runner"] = a.runner
    if a.model:
        cfg["autopilot_model"] = a.model
    if a.effort:
        cfg["autopilot_effort"] = a.effort
    if a.max_budget_usd is not None and a.max_budget_usd > 0:
        cfg["autopilot_max_budget_usd"] = str(a.max_budget_usd)
    if a.low_token:
        cfg["token_profile"] = "low"
        cfg["token_profile_explicit"] = "true"
    elif a.token_profile:
        cfg["token_profile"] = a.token_profile
        cfg["token_profile_explicit"] = "true"
    pilot = Autopilot(repo, cfg)
    runner_kind, runner_bin = pilot.resolve_runner()
    if not shutil.which(runner_bin):
        print(json.dumps({"stop": f"preflight failed: `{runner_bin}` ({runner_kind}) must be on PATH"}))
        return 1
    if a.action == "queue":
        issues = pilot.gh_json("issue", "list", "--state", "all", "--limit", "1000", "--json", "number,title,state,labels,body")
        prs = pilot.gh_json("pr", "list", "--state", "open", "--json", "number,labels,closingIssuesReferences")
        pending, nxt = pending_pr(issues, prs, pilot.label), next_ready(issues, prs, pilot.label)
        print(json.dumps({"repo": str(repo), "label": pilot.label,
                          "pending_pr": pending[0]["number"] if pending else None,
                          "next_issue": nxt["number"] if nxt else None,
                          "open_labelled": [i["number"] for i in issues if i["state"] == "OPEN" and pilot.label in labels_of(i)]}))
        return 0
    lock = acquire_lock(repo)
    if not lock:
        print(json.dumps({"stop": "another autopilot run holds the lock", "repo": str(repo)}))
        return 1
    try:
        stop = pilot.drain(
            a.max_merges or int(cfg["autopilot_max_merges"]),
            a.max_hours or float(cfg["autopilot_max_hours"]),
            resume_issue=a.resume_issue,
            answers=answers,
            response=response,
            approve_plan=a.approve_plan,
            escalate_questions=False if a.no_escalate else None,
        )
    finally:
        lock.unlink(missing_ok=True)
    pilot.log_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {"repo": str(repo), "stop": stop, "events": pilot.events}
    summary: dict = {"stop": stop, "report": str(pilot.log_dir / "report.json")}
    if pilot.pending_human is not None:
        report["pending_human"] = pilot.pending_human
        summary["pending_human"] = pilot.pending_human
    (pilot.log_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
