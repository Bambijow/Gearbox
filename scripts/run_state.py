#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from . import agy_models, usage_ledger
except ImportError:
    import agy_models
    import usage_ledger

SCHEMA_VERSION=9
DEFAULT_BUDGETS={
    "max_cycles":3,
    "max_worker_dispatches":10,
    "max_gemini_dispatches":12,
    "max_review_dispatches":14,
    "max_model_escalations":3,
    "max_pr_repair_cycles":3,
    "max_total_tokens":None,
    "max_reported_cost_usd":None,
}

def load(p): return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
def save(p,d):
    p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d,indent=2,sort_keys=True)+"\n",encoding="utf-8")
    os.replace(tmp,p)
def state_path(run): return Path(run)/"state.json"
def die(msg,code=2):
    print("run-state:",msg,file=sys.stderr)
    raise SystemExit(code)

def default_plan_approval(required=True):
    return {
        "required":required,
        "status":"UNSET",
        "plan_path":None,
        "plan_resolved":None,
        "plan_sha256":None,
        "approved_sha256":None,
        "requested_at":None,
        "approved_at":None,
        "approved_by":None,
    }

def normalize(d):
    changed=False
    if d.get("schema_version",1)<SCHEMA_VERSION:
        d["schema_version"]=SCHEMA_VERSION; changed=True
    if "clarification" not in d:
        d["clarification"]={"status":"UNSET","round":0,"questions":[],"answers":{}}; changed=True
    hi_defaults={"status":"UNSET","code":None,"message":None,"questions":[],"answers":{},"response":""}
    if "human_input" not in d:
        d["human_input"]=hi_defaults.copy(); changed=True
    else:
        for k,v in hi_defaults.items():
            if k not in d["human_input"]:
                d["human_input"][k]=v; changed=True
    if "plan_approval" not in d:
        beyond_plan=d.get("phase") in {"IMPLEMENT","INTEGRATE","SIMPLIFY","REVIEW","VERIFY","LEARN","SHIP","POST_PR","DONE"} or bool(d.get("github",{}).get("pr"))
        d["plan_approval"]=default_plan_approval(required=not beyond_plan)
        if beyond_plan:
            d["plan_approval"]["status"]="LEGACY_NOT_REQUIRED"
        changed=True
    else:
        defaults=default_plan_approval(required=d["plan_approval"].get("required",True))
        for k,v in defaults.items():
            if k not in d["plan_approval"]:
                d["plan_approval"][k]=v; changed=True
    if "blocker" not in d:
        d["blocker"]=None; changed=True
    if "issue_preflight" not in d:
        d["issue_preflight"]=None; changed=True
    if "orchestration" not in d:
        d["orchestration"]={"mode":"delegated-control-plane","product_writes":"workers-only"}; changed=True
    if "repair_findings" not in d:
        d["repair_findings"]={"policy":{"same_strategy_limit":2,"max_attempts_per_finding":5},"items":{}}; changed=True
    if "quality" not in d:
        d["quality"]={"profile":"standard","plan_path":None,"plan_id":None,"gate_results":{},"experience_bundles":[]}; changed=True
    else:
        q=d["quality"]
        defaults={"profile":"standard","plan_path":None,"plan_id":None,"gate_results":{},"experience_bundles":[]}
        for k,v in defaults.items():
            if k not in q:
                q[k]=v; changed=True
    if "context_packets" not in d:
        d["context_packets"]={}; changed=True
    if "runtime_plans" not in d:
        d["runtime_plans"]={"scheduler":None,"verification":None,"coverage":None,"probe":None,"review":None,"quality_depth":None,"readonly_packs":None,"precompute":None,"repo_facts":None,"routing_advice":{}}; changed=True
    else:
        rp=d["runtime_plans"]
        for k,v in {"scheduler":None,"verification":None,"coverage":None,"probe":None,"review":None,"quality_depth":None,"readonly_packs":None,"precompute":None,"repo_facts":None,"routing_advice":{}}.items():
            if k not in rp:
                rp[k]=v; changed=True
    if "cache" not in d:
        d["cache"]={"hits":0,"misses":0,"items":[]}; changed=True
    if "token_profile" not in d:
        d["token_profile"]="efficient"; changed=True
    if "output_style" not in d:
        d["output_style"]="standard"; changed=True
    if "communication_style" not in d:
        d["communication_style"]="plain"; changed=True
    if "goal_mode" not in d:
        d["goal_mode"]=False; changed=True
    d.setdefault("budgets",{})
    for k,v in DEFAULT_BUDGETS.items():
        if k not in d["budgets"]:
            d["budgets"][k]=None if d.get("goal_mode") else v; changed=True
    d.setdefault("usage",{})
    for k in ["worker_dispatches","gemini_dispatches","review_dispatches","model_escalations","pr_repair_cycles"]:
        if k not in d["usage"]:
            d["usage"][k]=0; changed=True
    return d,changed

def _locate_config(run, cwd=None, config_path=None) -> Path | None:
    if config_path is not None:
        cp = Path(config_path)
        if not cp.is_file():
            die(f"config file missing: {config_path}", 5)
        return cp
    if cwd is not None:
        cp = Path(cwd) / ".gearbox" / "config.md"
        if cp.is_file():
            return cp
    for candidate_run in (Path(run).absolute(), Path(run).resolve()):
        for anc in candidate_run.parents:
            if anc.name == ".gearbox" and (anc / "config.md").is_file():
                return anc / "config.md"
    return None

def init(run, run_id, *, cwd=None, config_path=None, token_profile=None, output_style=None, communication_style=None, goal_mode=False):
    p=state_path(run)
    if p.exists():
        d=load(p); d,changed=normalize(d)
        if goal_mode and not d.get("goal_mode"):
            d["goal_mode"]=True
            for k in ("max_cycles","max_worker_dispatches","max_gemini_dispatches","max_review_dispatches","max_model_escalations","max_pr_repair_cycles"):
                d["budgets"][k]=None
            d["plan_approval"]["required"]=False
            if d["plan_approval"].get("status") in {"UNSET","PENDING"}:
                d["plan_approval"]["status"]="AUTO_APPROVED"
                d["plan_approval"]["approved_by"]="goalbox"
            changed=True
        if changed:
            d["updated_at"]=int(time.time()); save(p,d)
        return d
    found_cfg = _locate_config(run, cwd=cwd, config_path=config_path)
    explicit_tp = token_profile if (token_profile and token_profile != "from-config") else None
    explicit_os = output_style if (output_style and output_style != "from-config") else None
    explicit_cs = communication_style if (communication_style and communication_style != "from-config") else None
    if found_cfg is not None or explicit_tp is not None or explicit_os is not None or explicit_cs is not None:
        sentinel = found_cfg if found_cfg is not None else (Path(run).absolute() / "__no_gearbox_config__.md")
        cfg = agy_models.resolve_config(
            cwd=Path(cwd) if (cwd and found_cfg is not None) else None,
            config_path=sentinel,
            token_profile=explicit_tp,
            output_style=explicit_os,
            communication_style=explicit_cs,
        )
        effective_tp = cfg["token_profile"]
        effective_os = cfg["output_style"]
        effective_cs = cfg["communication_style"]
        budgets = {**DEFAULT_BUDGETS, **cfg["budgets"]}
        quality_profile = cfg["quality_profile"]
    else:
        effective_tp = "efficient"
        effective_os = "standard"
        effective_cs = "plain"
        budgets = DEFAULT_BUDGETS.copy()
        quality_profile = "standard"
    if goal_mode:
        for k in ("max_cycles","max_worker_dispatches","max_gemini_dispatches","max_review_dispatches","max_model_escalations","max_pr_repair_cycles"):
            budgets[k]=None
    pa = default_plan_approval(required=not goal_mode)
    if goal_mode:
        pa["status"]="AUTO_APPROVED"
        pa["approved_by"]="goalbox"
        pa["approved_at"]=int(time.time())
    d={
        "schema_version":SCHEMA_VERSION,
        "run_id":run_id,
        "goal_mode":bool(goal_mode),
        "token_profile":effective_tp,
        "output_style":effective_os,
        "communication_style":effective_cs,
        "status":"ACTIVE",
        "phase":"INTAKE",
        "cycle":0,
        "source":{},
        "git":{"base_sha":None,"head_sha":None,"branch":None},
        "github":{"issue":None,"pr":None,"technical_comment_id":None},
        "completed":{},
        "pending":[],
        "worktrees":[],
        "budgets":budgets,
        "usage":{"worker_dispatches":0,"gemini_dispatches":0,"review_dispatches":0,"model_escalations":0,"pr_repair_cycles":0},
        "model_policy":{},
        "model_assignments":{},
        "orchestration":{"mode":"delegated-control-plane","product_writes":"workers-only"},
        "repair_findings":{"policy":{"same_strategy_limit":2,"max_attempts_per_finding":5},"items":{}},
        "quality":{"profile":quality_profile,"plan_path":None,"plan_id":None,"gate_results":{},"experience_bundles":[]},
        "context_packets":{},
        "runtime_plans":{"scheduler":None,"verification":None,"coverage":None,"probe":None,"review":None,"quality_depth":None,"readonly_packs":None,"precompute":None,"repo_facts":None,"routing_advice":{}},
        "cache":{"hits":0,"misses":0,"items":[]},
        "clarification":{"status":"UNSET","round":0,"questions":[],"answers":{}},
        "human_input":{"status":"UNSET","code":None,"message":None,"questions":[],"answers":{},"response":""},
        "plan_approval":pa,
        "blocker":None,
        "issue_preflight":None,
        "learning":{},
        "last_error":None,
        "updated_at":int(time.time()),
    }
    save(p,d)
    return d

def read_json_file(path):
    try: return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e: die(f"cannot read JSON file {path}: {e}")

def plan_file(path_value):
    p=Path(path_value)
    if not p.is_absolute():
        p=(Path.cwd()/p).resolve()
    return p

def digest_file(path_value):
    p=plan_file(path_value)
    if not p.is_file():
        die(f"plan file missing: {p}",5)
    return hashlib.sha256(p.read_bytes()).hexdigest(),p

def plan_gate_problem(d):
    preflight=d.get("issue_preflight")
    if preflight and preflight.get("status") != "PASS":
        return "GitHub issue prerequisites have not passed preflight"
    pa=d.get("plan_approval") or {}
    if not pa.get("required"):
        return None
    if pa.get("status")!="APPROVED":
        return "plan approval is required before implementation"
    resolved=pa.get("plan_resolved") or pa.get("plan_path")
    if not resolved:
        return "approved plan has no recorded path"
    p=Path(resolved)
    if not p.is_file():
        return f"approved plan file is missing: {p}"
    current=hashlib.sha256(p.read_bytes()).hexdigest()
    if current!=pa.get("approved_sha256"):
        return "approved plan changed after approval"
    return None

def mark_plan_stale(d,reason):
    pa=d.setdefault("plan_approval",default_plan_approval(required=True))
    pa["status"]="PENDING"
    pa["approved_at"]=None
    pa["approved_by"]=None
    pa["approved_sha256"]=None
    d["phase"]="PLAN"
    d["status"]="AWAITING_APPROVAL"
    d["blocker"]={"code":"PLAN_APPROVAL_REQUIRED","message":reason}
    d["pending"]=[x for x in d.get("pending",[]) if x!="plan-approval"]+["plan-approval"]

def set_plan_approval(d,plan,auto=False):
    digest,resolved=digest_file(plan)
    now=int(time.time())
    pa=default_plan_approval(required=not auto)
    pa.update({
        "required":not auto,
        "status":"AUTO_APPROVED" if auto else "PENDING",
        "plan_path":str(plan),
        "plan_resolved":str(resolved),
        "plan_sha256":digest,
        "approved_sha256":digest if auto else None,
        "requested_at":now,
        "approved_at":now if auto else None,
        "approved_by":"auto" if auto else None,
    })
    d["plan_approval"]=pa
    if auto:
        if (d.get("blocker") or {}).get("code")=="PLAN_APPROVAL_REQUIRED":
            d["blocker"]=None
        d["pending"]=[x for x in d.get("pending",[]) if x!="plan-approval"]
        d["status"]="ACTIVE"
        d["phase"]="IMPLEMENT"
    else:
        d["status"]="AWAITING_APPROVAL"
        d["phase"]="PLAN"
        d["blocker"]={
            "code":"PLAN_APPROVAL_REQUIRED",
            "message":"Review and approve the exact persisted plan before implementation dispatch",
        }
        d["pending"]=[x for x in d.get("pending",[]) if x!="plan-approval"]+["plan-approval"]
    return pa

def approve_plan(d,approved_by="user"):
    pa=d.get("plan_approval") or {}
    if not pa.get("required"):
        if pa.get("status")=="AUTO_APPROVED":
            return pa
        die("this run does not require plan approval",5)
    if not pa.get("plan_resolved"):
        die("no persisted plan is awaiting approval",5)
    p=Path(pa["plan_resolved"])
    if not p.is_file():
        mark_plan_stale(d,"Persisted plan is missing; regenerate and present it again")
        die(f"plan file missing: {p}",5)
    current=hashlib.sha256(p.read_bytes()).hexdigest()
    if pa.get("status")=="APPROVED" and current==pa.get("approved_sha256"):
        return pa
    if current!=pa.get("plan_sha256"):
        mark_plan_stale(d,"Plan changed after it was presented; present the updated plan and request approval again")
        die("plan changed after approval was requested; call plan-await again after presenting the new plan",5)
    pa["status"]="APPROVED"
    pa["approved_sha256"]=current
    pa["approved_at"]=int(time.time())
    pa["approved_by"]=approved_by
    d["plan_approval"]=pa
    if (d.get("blocker") or {}).get("code")=="PLAN_APPROVAL_REQUIRED":
        d["blocker"]=None
    d["pending"]=[x for x in d.get("pending",[]) if x!="plan-approval"]
    d["status"]="ACTIVE"
    d["phase"]="IMPLEMENT"
    return pa

def human_block(d, code, message, questions=None):
    qlist=list(questions or [])
    d["status"]="BLOCKED"
    d["blocker"]={"code":code,"message":message}
    d["human_input"]={
        "status":"NEEDS_INPUT",
        "code":code,
        "message":message,
        "questions":qlist,
        "answers":{},
        "response":"",
    }
    d["pending"]=[f"human:{q.get('id','unknown')}" for q in qlist] if qlist else [f"human:{code.lower()}"]
    return d["human_input"]

def human_resolve(d, answers=None, response=""):
    hi=d.setdefault("human_input",{"status":"UNSET","code":None,"message":None,"questions":[],"answers":{},"response":""})
    if d.get("status") not in {"BLOCKED","AWAITING_APPROVAL"} and hi.get("status")!="NEEDS_INPUT":
        die("run is not waiting for human input")
    merged=dict(hi.get("answers") or {})
    if answers:
        merged.update(answers)
    hi["answers"]=merged
    hi["response"]=response or hi.get("response","")
    hi["status"]="ANSWERED"
    d["human_input"]=hi
    d["blocker"]=None
    d["status"]="ACTIVE"
    d["pending"]=[x for x in d.get("pending",[]) if not str(x).startswith("human:")]
    return hi

def quota_block(d, provider, message):
    d["status"]="BLOCKED"
    d["blocker"]={"code":"QUOTA_EXHAUSTED","provider":provider or "unknown","message":message}
    d["last_error"]=message
    d["pending"]=[x for x in d.get("pending",[]) if not str(x).startswith("quota:")]+[f"quota:{provider or 'unknown'}"]
    return d["blocker"]

def quota_resolve(d):
    if (d.get("blocker") or {}).get("code")!="QUOTA_EXHAUSTED":
        die("run is not QUOTA_EXHAUSTED")
    d["blocker"]=None
    d["status"]="ACTIVE"
    d["pending"]=[x for x in d.get("pending",[]) if not str(x).startswith("quota:")]
    return d

def sync_usage_from_ledger(run, d):
    up = Path(run) / "usage.json"
    if not up.is_file():
        return False
    counts = usage_ledger.dispatch_counts(usage_ledger.load(up))
    usage = d.setdefault("usage", {})
    changed = False
    for k, v in counts.items():
        cur = int(usage.get(k, 0) or 0)
        if v > cur:
            usage[k] = v
            changed = True
    return changed


def self_test():
    with tempfile.TemporaryDirectory() as td:
        root=Path(td)
        run=root/"run"
        plan=root/"dag.yaml"
        plan.write_text("tasks: [A]\n",encoding="utf-8")
        d=init(run,"test")
        assert d["output_style"]=="standard"
        assert d["plan_approval"]["required"] is True
        assert d["human_input"]["status"]=="UNSET"
        assert d["quality"]["profile"]=="standard" and d["quality"]["gate_results"]=={}
        assert d["context_packets"]=={}
        assert d["runtime_plans"]["scheduler"] is None and d["runtime_plans"]["review"] is None and d["runtime_plans"]["precompute"] is None and d["cache"]["hits"]==0
        assert plan_gate_problem(d)
        set_plan_approval(d,str(plan),auto=False)
        assert d["status"]=="AWAITING_APPROVAL"
        assert d["plan_approval"]["status"]=="PENDING"
        assert plan_gate_problem(d)
        approve_plan(d,"test-user")
        assert d["status"]=="ACTIVE"
        assert d["plan_approval"]["status"]=="APPROVED"
        assert plan_gate_problem(d) is None
        plan.write_text("tasks: [A, B]\n",encoding="utf-8")
        assert plan_gate_problem(d)=="approved plan changed after approval"
        mark_plan_stale(d,"changed")
        assert d["status"]=="AWAITING_APPROVAL"
        set_plan_approval(d,str(plan),auto=True)
        assert d["plan_approval"]["status"]=="AUTO_APPROVED"
        assert plan_gate_problem(d) is None
        human_block(d,"UI_APPROVAL_REQUIRED","Approve screen mockups",[{"id":"mockup-ok","decision":"Approve UI?"}])
        assert d["status"]=="BLOCKED" and d["blocker"]["code"]=="UI_APPROVAL_REQUIRED"
        assert d["human_input"]["status"]=="NEEDS_INPUT" and d["pending"]==["human:mockup-ok"]
        human_resolve(d,{"mockup-ok":"yes"},"Looks good")
        assert d["status"]=="ACTIVE" and d["blocker"] is None
        assert d["human_input"]["status"]=="ANSWERED" and d["human_input"]["answers"]=={"mockup-ok":"yes"}
        assert d["human_input"]["response"]=="Looks good" and d["pending"]==[]

        repo=root/"repo_low"
        (repo/".gearbox").mkdir(parents=True)
        (repo/".gearbox"/"config.md").write_text("---\ntoken_profile: low\n---\n",encoding="utf-8")
        d_low=init(repo/".gearbox"/"runs"/"issue-9","issue-9")
        assert d_low["token_profile"]=="low"
        assert d_low["output_style"]=="terse"
        assert d_low["quality"]["profile"]=="dev"
        assert d_low["budgets"]["max_cycles"]==2 and d_low["budgets"]["max_worker_dispatches"]==6
        assert d_low["budgets"]["max_model_escalations"]==1
        d_cave=init(repo/".gearbox"/"runs"/"issue-10","issue-10",output_style="caveman")
        assert d_cave["token_profile"]=="low" and d_cave["output_style"]=="caveman"
        legacy={"schema_version":8,"run_id":"legacy"}
        legacy,changed=normalize(legacy)
        assert changed and legacy["output_style"]=="standard"
        usage_ledger.save(run/"usage.json",{"schema_version":2,"items":[{"provider":"gemini","kind":"implementation"},{"provider":"claude","kind":"review"}]})
        assert sync_usage_from_ledger(run,d)
        assert d["usage"]["gemini_dispatches"]==1 and d["usage"]["worker_dispatches"]==1 and d["usage"]["review_dispatches"]==1
    print("PASS: run-state plan approval self-test")
    return 0

def main():
    ap=argparse.ArgumentParser()
    sp=ap.add_subparsers(dest="cmd",required=True)
    a=sp.add_parser("init"); a.add_argument("--run-dir",required=True); a.add_argument("--run-id",required=True); a.add_argument("--cwd",type=Path); a.add_argument("--config",type=Path); a.add_argument("--token-profile",choices=["low","low-token","efficient","strict","from-config"]); a.add_argument("--low-token",action="store_true"); a.add_argument("--output-style",choices=["standard","terse","caveman","from-config"],default=None); a.add_argument("--caveman",action="store_true"); a.add_argument("--communication-style",choices=["plain","technical","from-config"],default=None); a.add_argument("--goal-mode",action="store_true")
    a=sp.add_parser("show"); a.add_argument("--run-dir",required=True)
    a=sp.add_parser("transition"); a.add_argument("--run-dir",required=True); a.add_argument("--phase",required=True); a.add_argument("--status"); a.add_argument("--cycle",type=int); a.add_argument("--require-evidence",action="store_true")
    a=sp.add_parser("sync-usage"); a.add_argument("--run-dir",required=True)
    a=sp.add_parser("set"); a.add_argument("--run-dir",required=True); a.add_argument("--key",required=True); a.add_argument("--json",required=True)
    a=sp.add_parser("consume"); a.add_argument("--run-dir",required=True); a.add_argument("--kind",choices=["worker","gemini","review","model-escalation","pr-repair"],required=True); a.add_argument("--count",type=int,default=1)
    a=sp.add_parser("lock"); a.add_argument("--run-dir",required=True); a.add_argument("--break-stale",action="store_true"); a.add_argument("--stale-seconds",type=int,default=21600)
    a=sp.add_parser("unlock"); a.add_argument("--run-dir",required=True)
    a=sp.add_parser("cleanup-worktrees"); a.add_argument("--run-dir",required=True); a.add_argument("--repo",default=".")
    a=sp.add_parser("spec-block"); a.add_argument("--run-dir",required=True); a.add_argument("--clarification-file",required=True); a.add_argument("--message",default="Material product decisions are required before planning")
    a=sp.add_parser("spec-resolve"); a.add_argument("--run-dir",required=True); a.add_argument("--answers-file",required=True)
    a=sp.add_parser("human-block"); a.add_argument("--run-dir",required=True); a.add_argument("--code",default="HUMAN_INPUT_REQUIRED"); a.add_argument("--message",required=True); a.add_argument("--questions-file")
    a=sp.add_parser("human-resolve"); a.add_argument("--run-dir",required=True); a.add_argument("--answers-file"); a.add_argument("--response",default="")
    a=sp.add_parser("quota-block"); a.add_argument("--run-dir",required=True); a.add_argument("--provider",default="unknown"); a.add_argument("--message",default="Provider token or API quota exhausted")
    a=sp.add_parser("quota-resolve"); a.add_argument("--run-dir",required=True)
    a=sp.add_parser("issue-preflight"); a.add_argument("--run-dir",required=True); a.add_argument("--report",required=True)
    a=sp.add_parser("plan-await"); a.add_argument("--run-dir",required=True); a.add_argument("--plan",required=True); a.add_argument("--auto",action="store_true")
    a=sp.add_parser("plan-approve"); a.add_argument("--run-dir",required=True); a.add_argument("--approved-by",default="user")
    a=sp.add_parser("plan-check"); a.add_argument("--run-dir",required=True)
    sp.add_parser("self-test")

    args=ap.parse_args()
    if args.cmd=="self-test":
        return self_test()

    run=Path(args.run_dir)
    p=state_path(run)
    if args.cmd=="init":
        tp_arg="low" if args.low_token else args.token_profile
        os_arg="caveman" if args.caveman else args.output_style
        d=init(run,args.run_id,cwd=args.cwd,config_path=args.config,token_profile=tp_arg,output_style=os_arg,communication_style=args.communication_style,goal_mode=args.goal_mode)
        print(json.dumps(d,indent=2))
        return 0
    if not p.exists():
        die("state.json missing; run init first")

    d=load(p)
    d,changed=normalize(d)
    if changed:
        d["updated_at"]=int(time.time()); save(p,d)

    if args.cmd=="show":
        print(json.dumps(d,indent=2,sort_keys=True)); return 0

    if args.cmd=="lock":
        lp=run/".lock"; run.mkdir(parents=True,exist_ok=True)
        if lp.exists():
            try:
                old=json.loads(lp.read_text()); age=time.time()-old.get("created_at",time.time())
            except Exception:
                old={}; age=0
            owner_alive=False
            if old.get("host")==socket.gethostname() and isinstance(old.get("pid"),int):
                try: os.kill(old["pid"],0); owner_alive=True
                except (ProcessLookupError,PermissionError): owner_alive=False
            if not (args.break_stale and age>args.stale_seconds and not owner_alive):
                die(f"lock exists: {old}",3)
            lp.unlink()
        fd=os.open(lp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        meta={"pid":os.getpid(),"host":socket.gethostname(),"created_at":time.time()}
        os.write(fd,json.dumps(meta).encode()); os.close(fd)
        print(json.dumps(meta)); return 0

    if args.cmd=="unlock":
        (run/".lock").unlink(missing_ok=True); return 0

    if args.cmd=="cleanup-worktrees":
        repo=Path(args.repo).resolve(); kept=[]; removed=[]
        for wt in d.get("worktrees",[]):
            path=Path(wt.get("path",""))
            if not path.exists(): continue
            integrated=bool(wt.get("integrated"))
            clean=subprocess.run(["git","-C",str(path),"status","--porcelain"],capture_output=True,text=True,check=False).stdout.strip()==""
            if not (integrated or clean):
                kept.append(wt); continue
            proc=subprocess.run(["git","-C",str(repo),"worktree","remove","--force",str(path)],capture_output=True,text=True,check=False)
            if proc.returncode==0: removed.append(str(path))
            else: kept.append(wt)
        d["worktrees"]=kept
        d["updated_at"]=int(time.time())
        save(p,d)
        print(json.dumps({"removed":removed,"kept":kept},indent=2))
        return 0

    if args.cmd=="spec-block":
        clarification=read_json_file(args.clarification_file)
        questions=clarification.get("questions",[])
        if not questions:
            die("spec-block requires at least one unresolved question")
        clarification["status"]="NEEDS_INPUT"
        clarification["round"]=max(int(clarification.get("round",0)),int(d.get("clarification",{}).get("round",0))+1)
        clarification.setdefault("answers",{})
        d["phase"]="SPEC"; d["status"]="BLOCKED"; d["clarification"]=clarification
        d["blocker"]={"code":"SPEC_BLOCKED","message":args.message}
        d["pending"]=[f"clarification:{q.get('id','unknown')}" for q in questions]

    elif args.cmd=="spec-resolve":
        if (d.get("blocker") or {}).get("code")!="SPEC_BLOCKED":
            die("run is not SPEC_BLOCKED")
        answers=read_json_file(args.answers_file)
        current=d.get("clarification",{})
        qids={q.get("id") for q in current.get("questions",[]) if q.get("id")}
        missing=sorted(qids-set(answers))
        if missing:
            die(f"missing answers for: {missing}")
        current["answers"]=answers; current["status"]="ANSWERED"
        d["clarification"]=current; d["blocker"]=None; d["status"]="ACTIVE"; d["phase"]="SPEC"; d["pending"]=[]

    elif args.cmd=="human-block":
        questions=[]
        if args.questions_file:
            raw=read_json_file(args.questions_file)
            questions=raw if isinstance(raw,list) else raw.get("questions",[]) if isinstance(raw,dict) else []
        human_block(d,args.code,args.message,questions)

    elif args.cmd=="human-resolve":
        answers={}
        response=args.response
        if args.answers_file:
            raw=read_json_file(args.answers_file)
            if isinstance(raw,dict):
                if isinstance(raw.get("answers"),dict):
                    answers=raw["answers"]
                    if not response and isinstance(raw.get("response"),str):
                        response=raw["response"]
                else:
                    answers=raw
        human_resolve(d,answers,response)

    elif args.cmd=="quota-block":
        quota_block(d,args.provider,args.message)

    elif args.cmd=="quota-resolve":
        quota_resolve(d)

    elif args.cmd=="issue-preflight":
        report=read_json_file(args.report)
        if report.get("status") not in {"PASS","BLOCKED"}:
            die("invalid issue preflight status",5)
        d["issue_preflight"]=report
        if report["status"]=="BLOCKED":
            d["phase"]="INTAKE"; d["status"]="BLOCKED"
            d["blocker"]={
                "code":"ISSUE_DEPENDENCY_BLOCKED",
                "message":"Unmet GitHub issue prerequisites or invalid referenced specifications",
            }
            d["pending"]=["issue-preflight"]
        elif (d.get("blocker") or {}).get("code")=="ISSUE_DEPENDENCY_BLOCKED":
            d["blocker"]=None
            d["pending"]=[p for p in d.get("pending",[]) if p!="issue-preflight"]
            d["status"]="ACTIVE"; d["phase"]="INTAKE"

    elif args.cmd=="plan-await":
        if (d.get("blocker") or {}).get("code") in {"SPEC_BLOCKED","ISSUE_DEPENDENCY_BLOCKED"}:
            die("cannot approve a plan while an intake/spec preflight is blocked",5)
        if d.get("issue_preflight") and d["issue_preflight"].get("status")!="PASS":
            die("issue preflight has not passed",5)
        set_plan_approval(d,args.plan,args.auto)

    elif args.cmd=="plan-approve":
        try:
            approve_plan(d,args.approved_by)
        except SystemExit:
            d["updated_at"]=int(time.time()); save(p,d)
            raise

    elif args.cmd=="plan-check":
        problem=plan_gate_problem(d)
        if problem:
            if d.get("plan_approval",{}).get("status")=="APPROVED":
                mark_plan_stale(d,problem)
                d["updated_at"]=int(time.time()); save(p,d)
            print(json.dumps({"approved":False,"reason":problem,"plan_approval":d.get("plan_approval")},indent=2))
            return 5
        print(json.dumps({"approved":True,"plan_approval":d.get("plan_approval")},indent=2))
        return 0

    elif args.cmd=="transition":
        sync_usage_from_ledger(run,d)
        if args.require_evidence and args.phase=="SHIP" and not (run/"evidence.json").is_file():
            die("cannot transition to SHIP without evidence.json",5)
        d["phase"]=args.phase
        if args.status: d["status"]=args.status
        if args.cycle is not None: d["cycle"]=args.cycle

    elif args.cmd=="sync-usage":
        sync_usage_from_ledger(run,d)
        d["updated_at"]=int(time.time())
        save(p,d)
        print(json.dumps({"usage":d["usage"],"budgets":d["budgets"],"evidence_present":(run/"evidence.json").is_file()},indent=2))
        return 0

    elif args.cmd=="set":
        cur=d; parts=args.key.split(".")
        for k in parts[:-1]:
            cur=cur.setdefault(k,{})
        cur[parts[-1]]=json.loads(args.json)

    elif args.cmd=="consume":
        sync_usage_from_ledger(run,d)
        if d.get("status")=="BLOCKED" and (d.get("blocker") or {}).get("code")=="SPEC_BLOCKED" and args.kind in ("worker","gemini","review","model-escalation"):
            die("cannot consume implementation/model/review budget while SPEC_BLOCKED",5)
        if args.kind in ("worker","gemini","review","model-escalation"):
            problem=plan_gate_problem(d)
            if problem:
                if d.get("plan_approval",{}).get("status")=="APPROVED":
                    mark_plan_stale(d,problem)
                    d["updated_at"]=int(time.time()); save(p,d)
                die(f"cannot consume {args.kind} budget: {problem}",5)
        mapping={
            "worker":("worker_dispatches","max_worker_dispatches"),
            "gemini":("gemini_dispatches","max_gemini_dispatches"),
            "review":("review_dispatches","max_review_dispatches"),
            "model-escalation":("model_escalations","max_model_escalations"),
            "pr-repair":("pr_repair_cycles","max_pr_repair_cycles"),
        }
        uk,bk=mapping[args.kind]
        new=d["usage"].get(uk,0)+args.count
        limit=d["budgets"].get(bk)
        if limit is not None and new>limit:
            die(f"budget exceeded: {uk} {new}>{limit}",4)
        d["usage"][uk]=new

    d["updated_at"]=int(time.time())
    save(p,d)
    print(json.dumps(d,indent=2))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
