#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fnmatch
import json
from pathlib import Path

COST_RANK={"low":0,"medium":1,"high":2}
PROFILE_RANK={"dev":0,"standard":1,"release":2,"critical":3}

def matches_check(check:dict,paths:list[str],surfaces:set[str],profile:str)->bool:
    profiles=check.get("profiles")
    if profiles and profile not in profiles:
        return False
    if check.get("always"):
        return True
    if surfaces.intersection(check.get("surfaces",[])):
        return True
    for pattern in check.get("path_globs",[]):
        if any(fnmatch.fnmatch(p,pattern) for p in paths):
            return True
    return False

def compile_plan(catalog:dict,paths:list[str],surfaces:list[str],profile:str)->dict:
    selected=[]
    surface_set=set(surfaces)
    for check in catalog.get("checks",[]):
        if matches_check(check,paths,surface_set,profile):
            selected.append(dict(check))

    # Within one coverage_group, prefer the narrowest/cheapest passing candidate
    # unless a broader check explicitly requires release/critical.
    by_group={}
    ungroupped=[]
    for check in selected:
        group=check.get("coverage_group")
        if not group:
            ungroupped.append(check); continue
        by_group.setdefault(group,[]).append(check)

    collapsed=[]
    for group,items in sorted(by_group.items()):
        forced=[x for x in items if x.get("required_profiles") and profile in x["required_profiles"]]
        if forced:
            collapsed.extend(forced); continue
        items.sort(key=lambda x:(COST_RANK.get(x.get("cost","medium"),1),0 if x.get("scope")=="narrow" else 1,x.get("id","")))
        collapsed.append(items[0])
    final=ungroupped+collapsed
    final.sort(key=lambda x:(COST_RANK.get(x.get("cost","medium"),1),x.get("id","")))
    return {
        "schema_version":1,
        "profile":profile,
        "surfaces":sorted(surface_set),
        "paths":paths,
        "checks":[
            {
                "id":x.get("id"),
                "kind":x.get("kind"),
                "command":x.get("command"),
                "cost":x.get("cost","medium"),
                "coverage_group":x.get("coverage_group"),
                **({"max_duration_ms":x["max_duration_ms"]} if isinstance(x.get("max_duration_ms"),int) else {}),
                "reason":"trigger matched changed path/surface/profile"
            } for x in final
        ]
    }


def suggest_catalog_from_facts(facts_payload:dict)->dict:
    """Build a starter verification_catalog from repo_facts_cache output (arch/structure/typecheck/tests)."""
    checks:list[dict]=[]
    seen:set[str]=set()

    def _add(cid:str,kind:str,command:str,cost:str="low",always:bool=True,**extra)->None:
        if cid in seen or not command:
            return
        seen.add(cid)
        checks.append({"id":cid,"kind":kind,"command":command,"cost":cost,"always":always,**extra})

    for entry in facts_payload.get("files",[]):
        facts=entry.get("facts") if isinstance(entry.get("facts"),dict) else {}
        kind=facts.get("kind")
        if kind=="package-json":
            pm="npm"
            pm_raw=str(facts.get("package_manager") or "").lower()
            for candidate in ("pnpm","yarn","bun"):
                if pm_raw.startswith(candidate):
                    pm=candidate; break
            run_prefix=f"{pm} run " if pm in {"npm","pnpm"} else f"{pm} "
            scripts=facts.get("scripts") or {}
            for sname,scmd in sorted(scripts.items()):
                low=f"{sname} {scmd}".lower()
                if any(tok in low for tok in ("depcruise","dependency-cruiser","arch")):
                    _add(f"arch-{sname}","arch",f"{run_prefix}{sname}",cost="low")
                elif sname in {"lint","check","typecheck","types"} or any(tok in low for tok in ("eslint","biome","knip","tsc --noemit")):
                    ck_kind="typecheck" if ("type" in sname.lower() or "tsc" in low) else "structure"
                    _add(f"{ck_kind}-{sname}",ck_kind,f"{run_prefix}{sname}",cost="low")
                elif sname in {"test","test:unit"}:
                    _add(f"test-{sname}","test",f"{run_prefix}{sname}",cost="medium",coverage_group="unit-tests",scope="narrow")
        elif kind=="arch-config":
            name=facts.get("config_name") or ""
            if name in {".importlinter","importlinter.toml"}:
                _add("arch-import-linter","arch","lint-imports",cost="low")
            elif name=="tach.toml":
                _add("arch-tach","arch","tach check",cost="low")
            elif name=="deny.toml":
                _add("arch-cargo-deny","arch","cargo deny check",cost="low")
        elif kind=="pyproject-toml":
            tools=set(facts.get("tool_sections") or [])
            if "importlinter" in tools:
                _add("arch-import-linter","arch","lint-imports",cost="low")
            if "ruff" in tools:
                _add("structure-ruff","structure","ruff check .",cost="low")
            if "mypy" in tools:
                _add("typecheck-mypy","typecheck","mypy .",cost="medium")
    return {"schema_version":1,"checks":checks}


def self_test():
    catalog={"checks":[
        {"id":"unit-ui","kind":"test","command":"pytest ui","cost":"low","surfaces":["user_ui"],"coverage_group":"ui-tests","scope":"narrow","max_duration_ms":10000},
        {"id":"all-tests","kind":"test","command":"pytest","cost":"high","surfaces":["user_ui"],"coverage_group":"ui-tests","scope":"broad","required_profiles":["critical"]},
        {"id":"typecheck","kind":"typecheck","command":"npm run typecheck","cost":"medium","path_globs":["src/*.ts","src/*.tsx","src/**/*.ts","src/**/*.tsx"]},
        {"id":"arch-deps","kind":"arch","command":"npm run arch:check","cost":"low","always":True},
        {"id":"docs","kind":"lint","command":"markdownlint .","cost":"low","surfaces":["docs"]}
    ]}
    p=compile_plan(catalog,["src/x.ts"],["user_ui"],"standard")
    ids=[x["id"] for x in p["checks"]]
    assert "unit-ui" in ids and "all-tests" not in ids and "typecheck" in ids and "arch-deps" in ids
    assert [x for x in p["checks"] if x["id"]=="unit-ui"][0]["max_duration_ms"]==10000
    p2=compile_plan(catalog,["src/x.ts"],["user_ui"],"critical")
    ids2=[x["id"] for x in p2["checks"]]
    assert "all-tests" in ids2
    suggested=suggest_catalog_from_facts({"files":[
        {"path":"package.json","facts":{"kind":"package-json","package_manager":"pnpm@9","scripts":{"arch:deps":"depcruise src","lint":"biome check .","test":"vitest"}}},
        {"path":".importlinter","facts":{"kind":"arch-config","config_name":".importlinter"}},
    ]})
    sids={c["id"] for c in suggested["checks"]}
    assert {"arch-arch:deps","structure-lint","test-test","arch-import-linter"}<=sids,sids
    print("PASS: verification-plan self-test")

def main():
    ap=argparse.ArgumentParser(description="Compile targeted repository-native checks for changed Gearbox consequence surfaces.")
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--catalog")
    ap.add_argument("--from-facts",help="Generate a starter verification catalog JSON from repo_facts_cache output.")
    ap.add_argument("--path",action="append",default=[])
    ap.add_argument("--surface",action="append",default=[])
    ap.add_argument("--profile",choices=sorted(PROFILE_RANK),default="standard")
    ap.add_argument("--output")
    args=ap.parse_args()
    if args.self_test:
        self_test(); return 0
    if args.from_facts:
        facts=json.loads(Path(args.from_facts).read_text(encoding="utf-8"))
        result=suggest_catalog_from_facts(facts)
    else:
        if not args.catalog: ap.error("--catalog or --from-facts is required")
        catalog=json.loads(Path(args.catalog).read_text(encoding="utf-8"))
        result=compile_plan(catalog,args.path,args.surface,args.profile)
    text=json.dumps(result,indent=2)+"\n"
    if args.output: Path(args.output).write_text(text,encoding="utf-8")
    print(text,end=""); return 0

if __name__=="__main__":
    raise SystemExit(main())
