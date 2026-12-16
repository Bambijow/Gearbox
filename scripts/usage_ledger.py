#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

def load(path:Path)->dict:
    if not path.exists():return {"schema_version":2,"items":[]}
    d=json.loads(path.read_text(encoding="utf-8"));d["schema_version"]=max(int(d.get("schema_version",1)),2);return d

def save(path:Path,data:dict)->None:
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix(".tmp");tmp.write_text(json.dumps(data,indent=2,sort_keys=True)+"\n",encoding="utf-8");os.replace(tmp,path)

def totals(data:dict)->dict:
    out={"input_tokens":0,"output_tokens":0,"cached_input_tokens":0,"reported_cost_usd":0.0,"items":len(data.get("items",[]))};cost_known=False
    for item in data.get("items",[]):
        for k in ("input_tokens","output_tokens","cached_input_tokens"):
            if isinstance(item.get(k),int):out[k]+=item[k]
        if isinstance(item.get("reported_cost_usd"),(int,float)):
            out["reported_cost_usd"]+=float(item["reported_cost_usd"]);cost_known=True
    out["total_tokens"]=out["input_tokens"]+out["output_tokens"]
    out["reported_cost_usd"]=round(out["reported_cost_usd"],6) if cost_known else None
    return out

def read_budgets(run:Path)->dict:
    p=run/"state.json"
    if not p.exists():return {}
    try:return json.loads(p.read_text(encoding="utf-8")).get("budgets",{})
    except Exception:return {}

def is_goal_mode(run:Path)->bool:
    p=run/"state.json"
    if not p.exists():return False
    try:return bool(json.loads(p.read_text(encoding="utf-8")).get("goal_mode",False))
    except Exception:return False

import tempfile

WORKER_KINDS={"implementation","simplify","integrate","verify","ship","director"}

def dispatch_counts(data:dict)->dict:
    counts={"gemini_dispatches":0,"worker_dispatches":0,"review_dispatches":0}
    for item in data.get("items",[]):
        if item.get("provider")=="gemini":counts["gemini_dispatches"]+=1
        kind=item.get("kind")
        if kind=="review":counts["review_dispatches"]+=1
        elif kind in WORKER_KINDS:counts["worker_dispatches"]+=1
    return counts

def reconcile_state(run_dir:Path)->dict|None:
    sp=run_dir/"state.json"
    if not sp.is_file():return None
    try:state=json.loads(sp.read_text(encoding="utf-8"))
    except Exception:return None
    counts=dispatch_counts(load(run_dir/"usage.json"))
    usage=state.setdefault("usage",{})
    changed=False
    for k,v in counts.items():
        cur=int(usage.get(k,0) or 0)
        if v>cur:
            usage[k]=v;changed=True
    if changed:
        state["updated_at"]=int(time.time())
        save(sp,state)
    return {k:int(usage.get(k,0) or 0) for k in ("gemini_dispatches","worker_dispatches","review_dispatches")}

def check_dispatch_budget(run_dir:Path,*,provider:str,kind:str)->dict:
    budgets=read_budgets(run_dir)
    goal_mode=is_goal_mode(run_dir)
    reconciled=reconcile_state(run_dir) or dispatch_counts(load(run_dir/"usage.json"))
    projected=dict(reconciled)
    if goal_mode:
        if provider=="gemini": projected["gemini_dispatches"]+=1
        if kind=="review": projected["review_dispatches"]+=1
        elif kind in WORKER_KINDS: projected["worker_dispatches"]+=1
        return {"allowed":True,"goal_mode":True,"reasons":[],"current":reconciled,"projected":projected,"budgets":budgets}
    reasons=[]
    if provider=="gemini":
        projected["gemini_dispatches"]+=1
        lim=budgets.get("max_gemini_dispatches")
        if isinstance(lim,int) and projected["gemini_dispatches"]>lim:
            reasons.append(f"gemini_dispatches budget {projected['gemini_dispatches']}>{lim}")
    if kind=="review":
        projected["review_dispatches"]+=1
        lim=budgets.get("max_review_dispatches")
        if isinstance(lim,int) and projected["review_dispatches"]>lim:
            reasons.append(f"review_dispatches budget {projected['review_dispatches']}>{lim}")
    elif kind in WORKER_KINDS:
        projected["worker_dispatches"]+=1
        lim=budgets.get("max_worker_dispatches")
        if isinstance(lim,int) and projected["worker_dispatches"]>lim:
            reasons.append(f"worker_dispatches budget {projected['worker_dispatches']}>{lim}")
    return {"allowed":not reasons,"reasons":reasons,"current":reconciled,"projected":projected,"budgets":budgets}

def self_test():
    d={"schema_version":2,"items":[{"input_tokens":10,"output_tokens":3,"cached_input_tokens":4,"reported_cost_usd":0.1,"provider":"gemini","kind":"implementation","task_kind":"feature","effort":"medium","outcome":"success"},{"input_tokens":5,"output_tokens":2,"provider":"claude","kind":"review"}]}
    t=totals(d);assert t["total_tokens"]==20 and t["reported_cost_usd"]==0.1
    c=dispatch_counts(d);assert c=={"gemini_dispatches":1,"worker_dispatches":1,"review_dispatches":1}
    with tempfile.TemporaryDirectory() as td:
        rd=Path(td)
        save(rd/"usage.json",d)
        save(rd/"state.json",{"budgets":{"max_gemini_dispatches":1,"max_worker_dispatches":5,"max_review_dispatches":5},"usage":{"gemini_dispatches":0,"worker_dispatches":0,"review_dispatches":0}})
        rec=reconcile_state(rd);assert rec=={"gemini_dispatches":1,"worker_dispatches":1,"review_dispatches":1}
        chk=check_dispatch_budget(rd,provider="gemini",kind="implementation")
        assert not chk["allowed"] and any("gemini_dispatches" in r for r in chk["reasons"])
        chk_ok=check_dispatch_budget(rd,provider="claude",kind="review")
        assert chk_ok["allowed"]
    print("PASS: usage-ledger self-test")

def main():
    ap=argparse.ArgumentParser(description="Record provider-reported Gearbox usage and optional route outcomes without hard-coded pricing.")
    ap.add_argument("--self-test",action="store_true");sub=ap.add_subparsers(dest="cmd")
    a=sub.add_parser("add");a.add_argument("--run-dir",type=Path,required=True);a.add_argument("--dispatch-id",required=True);a.add_argument("--kind",required=True);a.add_argument("--provider",required=True);a.add_argument("--model");a.add_argument("--effort");a.add_argument("--task-kind");a.add_argument("--outcome",choices=("success","failure","blocked","cancelled"));a.add_argument("--input-tokens",type=int);a.add_argument("--output-tokens",type=int);a.add_argument("--cached-input-tokens",type=int);a.add_argument("--reported-cost-usd",type=float);a.add_argument("--estimated",action="store_true")
    a=sub.add_parser("summary");a.add_argument("--run-dir",type=Path,required=True)
    a=sub.add_parser("reconcile");a.add_argument("--run-dir",type=Path,required=True)
    a=sub.add_parser("check");a.add_argument("--run-dir",type=Path,required=True);a.add_argument("--next-tokens",type=int,default=0);a.add_argument("--next-reported-cost-usd",type=float,default=0.0)
    args=ap.parse_args()
    if args.self_test:self_test();return 0
    if not args.cmd:ap.error("command required")
    p=args.run_dir/"usage.json";data=load(p)
    if args.cmd=="add":
        if any(x.get("dispatch_id")==args.dispatch_id for x in data["items"]):raise SystemExit(f"dispatch already recorded: {args.dispatch_id}")
        item={"dispatch_id":args.dispatch_id,"kind":args.kind,"provider":args.provider,"model":args.model,"effort":args.effort,"task_kind":args.task_kind,"outcome":args.outcome,"recorded_at":int(time.time()),"estimated":bool(args.estimated)}
        for k in ("input_tokens","output_tokens","cached_input_tokens","reported_cost_usd"):
            v=getattr(args,k)
            if v is not None:
                if v<0:raise SystemExit(f"{k} must be non-negative")
                item[k]=v
        data["items"].append(item);save(p,data);reconcile_state(args.run_dir);payload={"added":item,"totals":totals(data),"dispatches":dispatch_counts(data)}
    elif args.cmd=="summary":payload={**totals(data),"dispatches":dispatch_counts(data)}
    elif args.cmd=="reconcile":
        rec=reconcile_state(args.run_dir)
        payload={"reconciled":rec is not None,"usage":rec or dispatch_counts(data),"evidence_present":(args.run_dir/"evidence.json").is_file()}
    else:
        t=totals(data);budgets=read_budgets(args.run_dir);dispatches=reconcile_state(args.run_dir) or dispatch_counts(data);projected_tokens=t["total_tokens"]+args.next_tokens;current_cost=t["reported_cost_usd"] or 0.0;projected_cost=current_cost+args.next_reported_cost_usd;reasons=[]
        mt=budgets.get("max_total_tokens");mc=budgets.get("max_reported_cost_usd")
        if isinstance(mt,int) and projected_tokens>mt:reasons.append(f"token budget {projected_tokens}>{mt}")
        if isinstance(mc,(int,float)) and projected_cost>float(mc):reasons.append(f"reported-cost budget {projected_cost:.6f}>{float(mc):.6f}")
        for uk,bk in (("gemini_dispatches","max_gemini_dispatches"),("worker_dispatches","max_worker_dispatches"),("review_dispatches","max_review_dispatches")):
            lim=budgets.get(bk)
            if isinstance(lim,int) and dispatches.get(uk,0)>lim:reasons.append(f"{uk} budget {dispatches[uk]}>{lim}")
        payload={"allowed":not reasons,"reasons":reasons,"current":t,"dispatches":dispatches,"projected_total_tokens":projected_tokens,"projected_reported_cost_usd":round(projected_cost,6),"budgets":{"max_total_tokens":mt,"max_reported_cost_usd":mc,"max_gemini_dispatches":budgets.get("max_gemini_dispatches"),"max_worker_dispatches":budgets.get("max_worker_dispatches"),"max_review_dispatches":budgets.get("max_review_dispatches")}}
        print(json.dumps(payload,indent=2));return 0 if not reasons else 6
    print(json.dumps(payload,indent=2));return 0

if __name__=="__main__":
    raise SystemExit(main())
