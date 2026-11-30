#!/usr/bin/env python3
"""CI gate: no executable invocation, imported package or CLI arg may target legacy Codex."""
from __future__ import annotations
import argparse
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
RUNTIME=[
 "scripts/agy_models.py", "scripts/gemini_worker.py", "scripts/claude_review_worker.py",
 "scripts/model_router.py", "scripts/review_router.py", "scripts/route_task.py",
 "scripts/game_asset_router.py", "scripts/web_design_router.py", "scripts/capabilities.py",
 "scripts/run_state.py", "scripts/behavior_eval.py", "scripts/orchestrator_guard.py",
 "scripts/antigravity_guard.py", "scripts/gemini_claude_router.py", "orchestration-registry.json",
]
FORBIDDEN_MARKERS = ("codex", "gpt-6")


def _has_forbidden(text: str) -> str | None:
    low = text.lower()
    for marker in FORBIDDEN_MARKERS:
        if marker in low:
            return marker
    return None


def check(root):
    errors=[]
    if (root/"scripts"/"codex_worker.py").exists():
        errors.append("legacy provider runner still exists")
    for relative in RUNTIME:
        path=root/relative
        if not path.is_file():
            errors.append(f"missing runtime {relative}")
        else:
            hit = _has_forbidden(path.read_text(encoding="utf-8"))
            if hit:
                errors.append(f"legacy provider string ({hit}) in executable route {relative}")
    # User-facing instructions must not route back to the retired engine.
    for folder in ("skills", "agents", "references"):
        for path in (root/folder).rglob("*.md"):
            hit = _has_forbidden(path.read_text(encoding="utf-8"))
            if hit:
                errors.append(f"legacy provider instruction ({hit}): {path.relative_to(root)}")
    for file in ("README.md", "GEMINI.md", "rules/AGENTS.md"):
        path=root/file
        if path.is_file():
            hit = _has_forbidden(path.read_text(encoding="utf-8"))
            if hit:
                errors.append(f"legacy provider instruction ({hit}): {file}")
    # Sweep committed fixtures and tests too: migration must not keep hidden
    # references to retired providers in active validation contracts.
    for folder in ("evals", "tests", "benchmarks", ".claude-plugin", ".antigravity-plugin"):
        for path in (root/folder).rglob("*"):
            if path.is_file() and path.suffix in (".md", ".py", ".json", ".yaml", ".yml"):
                hit = _has_forbidden(path.read_text(encoding="utf-8"))
                if hit:
                    errors.append(f"legacy provider fixture ({hit}): {path.relative_to(root)}")
    return errors

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--self-test",action="store_true")
    args=parser.parse_args()
    errors=check(ROOT)
    for error in errors: print("FAIL:",error)
    if errors:raise SystemExit(1)
    print("PASS: no legacy provider executable route")

if __name__=="__main__":
    main()
