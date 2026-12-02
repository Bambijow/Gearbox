#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

try:
    from . import agy_models
except ImportError:
    import agy_models

SECTIONS=[
    ("ROLE","role"),
    ("ISSUE / OUTCOME","outcome"),
    ("SPEC SLICE","spec_slice"),
    ("GLOBAL CONSTRAINTS","global_constraints"),
    ("YOUR TASK","task"),
    ("DEPENDENCIES ALREADY TRUE","dependencies"),
    ("INTERFACES","interfaces"),
    ("REQUIRED CAPABILITIES","required_capabilities"),
    ("OWNERSHIP","ownership"),
    ("CRITICAL POINTERS","critical_pointers"),
    ("CRITICAL DEPENDENCIES","critical_dependencies"),
    ("CONTEXT POINTERS","pointers"),
    ("VERIFY","verify"),
    ("REVIEW FOCUS","review_focus"),
    ("OUTPUT CONTRACT","output_contract"),
]
COMPRESSIBLE={
    "pointers":{"initial_cap":12,"min_keep":4},
    "dependencies":{"initial_cap":8,"min_keep":3},
}
HARD_KEYS={"role","outcome","spec_slice","task","required_capabilities","ownership","verify","output_contract"}

PACKET_KINDS={"implementation", "review", "investigation"}

def validate_packet(data:dict,max_bytes:int)->set[str]:
    """Validate required content, not just the byte size of whatever was supplied."""
    if not isinstance(data,dict):
        raise ValueError("context descriptor must be an object")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    kind=data.get("packet_kind","implementation")
    if not isinstance(kind,str) or kind not in PACKET_KINDS:
        raise ValueError("packet_kind must be implementation, review or investigation")
    required=HARD_KEYS-({"spec_slice"} if kind=="investigation" else set())
    for key in sorted(required-{"required_capabilities"}):
        value=data.get(key)
        if not isinstance(value,(str,list,dict)) or not value or not _lines(value):
            raise ValueError(f"{kind} context requires non-empty {key}")
        if isinstance(value,list) and any(x is None or isinstance(x,bool) for x in value):
            raise ValueError(f"{key} contains an invalid item")
    capabilities=data.get("required_capabilities")
    if not isinstance(capabilities,list) or not all(isinstance(x,str) and x.strip() for x in capabilities):
        raise ValueError("required_capabilities must be an explicit list of non-empty strings; [] is valid")
    for key in ("critical_pointers","critical_dependencies"):
        if key in data and (not isinstance(data[key],list) or not all(isinstance(x,str) and x.strip() for x in data[key])):
            raise ValueError(f"{key} must be a list of non-empty strings")
    return required

def _lines(value)->list[str]:
    if value is None:return []
    if isinstance(value,str):return [value.strip()] if value.strip() else []
    if isinstance(value,list):
        seen=set();out=[]
        for x in value:
            s=json.dumps(x,sort_keys=True,ensure_ascii=False) if isinstance(x,(dict,list)) else str(x).strip()
            if s and s not in seen:
                seen.add(s);out.append(s)
        return out
    if isinstance(value,dict):return [json.dumps(value,sort_keys=True,ensure_ascii=False)]
    return [str(value)]

DEFAULT_MAX_BYTES={"low":6144,"efficient":12288,"strict":16384}
OUTPUT_STYLE_DIRECTIVES={
    "terse":"Style: terse telegraphic prose in summary/notes/findings (file:line - cause -> fix); never compress code, diffs, specs, PR text, or critical-risk rationale.",
    "caveman":"Style: caveman (drop articles/filler; short fragments like 'Redis dead. OOM. Fix applied.') in summary/notes/findings only; never compress code, diffs, specs, PR text, or critical-risk rationale.",
}

def _normalize_token_profile(value:str|None)->str:
    if not value:
        return "efficient"
    norm=str(value).strip().lower()
    if norm in {"low","low-token","low_token"}:
        return "low"
    if norm=="strict":
        return "strict"
    return "efficient"

def _section_lines(data:dict,key:str,tp:str="efficient")->list[str]:
    if key=="required_capabilities" and key in data and data[key]==[]:return ["[]"]
    vals=_lines(data.get(key))
    if key=="review_focus": vals=vals[:3 if tp=="low" else 5]
    return vals

def _render(section_values:dict[str,list[str]],omitted:dict[str,int])->str:
    blocks=[]
    for title,key in SECTIONS:
        vals=section_values.get(key,[])
        if not vals and not omitted.get(key): continue
        shown=list(vals)
        if omitted.get(key):
            shown.append(f"[{omitted[key]} additional {key.replace('_',' ')} omitted; consult structured context descriptor if needed]")
        if len(shown)==1 and key in {"role","outcome","task","output_contract"}:
            body=shown[0]
        else:
            body="\n".join(f"- {v}" for v in shown)
        blocks.append(f"{title}\n{body}")
    return "\n\n".join(blocks).rstrip()+"\n"

def compile_packet(
    data:dict,
    max_bytes:int|None=None,
    *,
    token_profile:str|None=None,
    output_style:str|None=None,
    cwd:Path|None=None,
    config_path:Path|None=None,
)->tuple[str,dict]:
    tp_override=token_profile if (token_profile is not None and str(token_profile).strip() and token_profile!="from-config") else (data.get("token_profile") if isinstance(data,dict) and data.get("token_profile") and data.get("token_profile")!="from-config" else None)
    cfg=agy_models.resolve_config(cwd,config_path,token_profile=tp_override) if (cwd is not None or config_path is not None) else None
    if token_profile is not None and str(token_profile).strip() and token_profile!="from-config":
        tp=_normalize_token_profile(token_profile)
        default_cap=DEFAULT_MAX_BYTES[tp]
    elif isinstance(data,dict) and data.get("token_profile") and data.get("token_profile")!="from-config":
        tp=_normalize_token_profile(data.get("token_profile"))
        default_cap=DEFAULT_MAX_BYTES[tp]
    elif cfg is not None:
        tp=cfg["token_profile"]
        default_cap=cfg["context_max_bytes"]
    else:
        tp="efficient"
        default_cap=DEFAULT_MAX_BYTES["efficient"]

    if output_style is not None and str(output_style).strip() and output_style!="from-config":
        effective_style=agy_models.normalize_output_style(output_style)
    elif isinstance(data,dict) and data.get("output_style") and str(data.get("output_style")).strip() and data.get("output_style")!="from-config":
        effective_style=agy_models.normalize_output_style(data.get("output_style"))
    elif cfg is not None:
        effective_style=agy_models.normalize_output_style(cfg.get("output_style"))
    else:
        effective_style=agy_models.normalize_output_style("terse" if tp=="low" else "standard")

    effective_max=default_cap if max_bytes is None else max_bytes
    required=validate_packet(data,effective_max)
    values={key:_section_lines(data,key,tp) for _title,key in SECTIONS}
    style_directive_added=None
    style_directive_omitted=False
    if effective_style in OUTPUT_STYLE_DIRECTIVES:
        directive=OUTPUT_STYLE_DIRECTIVES[effective_style]
        if directive not in values["output_contract"]:
            values["output_contract"].append(directive)
            style_directive_added=directive
    omitted={}
    low_caps={"pointers":6,"dependencies":4}
    for key,policy in COMPRESSIBLE.items():
        vals=values[key]
        cap=low_caps[key] if tp=="low" else policy["initial_cap"]
        if len(vals)>cap:
            omitted[key]=len(vals)-cap
            values[key]=vals[:cap]

    packet=_render(values,omitted)
    order=["pointers","dependencies"]
    while len(packet.encode("utf-8"))>effective_max:
        changed=False
        for key in order:
            min_keep=COMPRESSIBLE[key]["min_keep"]
            if len(values[key])>min_keep:
                values[key].pop()
                omitted[key]=omitted.get(key,0)+1
                changed=True
                packet=_render(values,omitted)
                break
        if not changed:
            if style_directive_added is not None and style_directive_added in values["output_contract"]:
                values["output_contract"].remove(style_directive_added)
                style_directive_added=None
                style_directive_omitted=True
                packet=_render(values,omitted)
                continue
            hard_bytes=len(_render({k:v for k,v in values.items() if k not in COMPRESSIBLE},{}).encode("utf-8"))
            raise SystemExit(f"context packet exceeds budget after safe compression: {len(packet.encode('utf-8'))}>{effective_max}; non-compressible bytes={hard_bytes}")

    b=packet.encode("utf-8")
    digest=hashlib.sha256(b).hexdigest()
    compression={"omitted":omitted,"compressed":bool(omitted) or style_directive_omitted}
    if style_directive_omitted:
        compression["style_directive_omitted"]=True
    manifest={
        "schema_version":2,"sha256":digest,"bytes":len(b),"max_bytes":effective_max,
        "token_profile":tp,"output_style":effective_style,
        "sections":[title for title,key in SECTIONS if values.get(key) or omitted.get(key)],
        "pointer_count":len(values.get("pointers",[])),
        "compression":compression,
        "hard_keys":sorted(required),"packet_kind":data.get("packet_kind","implementation"),
    }
    return packet,manifest

def self_test():
    data={
        "role":"isolated worker","outcome":"ship x","spec_slice":["A","A","B"],"task":"implement",
        "required_capabilities":[],"ownership":["src/x.ts"],"verify":["pytest x"],
        "output_contract":"diff, evidence and remaining uncertainty",
        "pointers":[f"docs/{i}.md" for i in range(30)],
        "dependencies":[f"D{i}" for i in range(10)],
        "review_focus":["F1","F2","F3","F4","F5"],
    }
    packet,manifest=compile_packet(data,1200)
    assert packet.count("- A")==1
    assert "REQUIRED CAPABILITIES\n- []" in packet
    assert "OWNERSHIP\n- src/x.ts" in packet and "VERIFY\n- pytest x" in packet
    assert manifest["compression"]["compressed"] is True and manifest["bytes"]<=1200
    assert manifest["token_profile"]=="efficient"
    assert manifest["output_style"]=="standard" and "Style:" not in packet
    std_packet,std_manifest=compile_packet(data,1200,output_style="standard")
    assert std_packet==packet and std_manifest["sha256"]==manifest["sha256"]
    low_packet,low_manifest=compile_packet(data,token_profile="low-token")
    assert low_manifest["token_profile"]=="low" and low_manifest["max_bytes"]==6144
    assert low_manifest["output_style"]=="terse" and OUTPUT_STYLE_DIRECTIVES["terse"] in low_packet
    assert low_manifest["pointer_count"]==6 and "- F4" not in low_packet and "- F3" in low_packet
    cave_packet,cave_manifest=compile_packet(data,token_profile="low-token",output_style="caveman")
    assert cave_manifest["output_style"]=="caveman" and OUTPUT_STYLE_DIRECTIVES["caveman"] in cave_packet
    low_std_packet,low_std_manifest=compile_packet(data,token_profile="low-token",output_style="standard")
    assert low_std_manifest["output_style"]=="standard" and "Style:" not in low_std_packet
    eff_packet,eff_manifest=compile_packet({**data,"token_profile":"low"},token_profile="efficient")
    assert eff_manifest["token_profile"]=="efficient" and eff_manifest["output_style"]=="standard" and eff_manifest["max_bytes"]==12288 and "- F5" in eff_packet
    # Near-cap packet drops optional style directive instead of failing hard
    tight_data={k:v for k,v in data.items() if k not in ("pointers","dependencies")}
    tight_std_pkt,tight_std_manifest=compile_packet(tight_data,token_profile="low-token",output_style="standard")
    tight_cap=tight_std_manifest["bytes"]+10
    tight_low_pkt,tight_low_manifest=compile_packet(tight_data,max_bytes=tight_cap,token_profile="low-token")
    assert tight_low_manifest["bytes"]<=tight_cap
    assert OUTPUT_STYLE_DIRECTIVES["terse"] not in tight_low_pkt
    assert tight_low_manifest["compression"].get("style_directive_omitted") is True
    try:
        compile_packet({**data,"task":"y"*1000},100)
        raise AssertionError("hard overflow should fail")
    except SystemExit:pass
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/"task.json";p.write_text(json.dumps(data));assert json.loads(p.read_text())["task"]=="implement"
    print("PASS: context-compiler self-test")

def main():
    ap=argparse.ArgumentParser(description="Compile a bounded, hashable worker context packet with safe low-priority compression.")
    ap.add_argument("--self-test",action="store_true");ap.add_argument("--input");ap.add_argument("--output");ap.add_argument("--manifest");ap.add_argument("--max-bytes",type=int,default=None);ap.add_argument("--token-profile",choices=["low","low-token","efficient","strict","from-config"],default=None);ap.add_argument("--low-token",action="store_true");ap.add_argument("--output-style",choices=["standard","terse","caveman","from-config"],default=None);ap.add_argument("--caveman",action="store_true");ap.add_argument("--cwd",type=Path);ap.add_argument("--config",type=Path)
    args=ap.parse_args()
    if args.self_test:self_test();return 0
    if not args.input:ap.error("--input is required")
    tp_arg="low" if args.low_token else args.token_profile
    os_arg="caveman" if args.caveman else args.output_style
    data=json.loads(Path(args.input).read_text(encoding="utf-8"));packet,manifest=compile_packet(data,args.max_bytes,token_profile=tp_arg,output_style=os_arg,cwd=args.cwd,config_path=args.config)
    if args.output:
        Path(args.output).parent.mkdir(parents=True,exist_ok=True);Path(args.output).write_text(packet,encoding="utf-8")
    if args.manifest:
        Path(args.manifest).parent.mkdir(parents=True,exist_ok=True);Path(args.manifest).write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(manifest,indent=2));return 0

if __name__=="__main__":
    raise SystemExit(main())