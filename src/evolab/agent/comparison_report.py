"""Read-only comparisons by request count, cumulative tokens and wall budget."""
import json
from pathlib import Path

from evolab.agent import journey, comparison_prefix
from evolab.contracts import digest
from evolab.evidence import read_json, write_once


def _metrics(route,record,slot,plan,window=None):
    nodes={n["id"]:n for n in route["nodes"]}
    steps=route["steps"]
    choice=journey.route_summary(route,record["events"])
    curves=[]
    selected=route["selected"]
    chain=[]
    while selected is not None:
        chain.append(selected)
        selected=nodes[selected]["parent_id"]
    first=None
    spent=0
    all_charged=True
    start=record["result"]["setup_ns"]
    if window is not None:
        start=window[0]
    elif steps:
        # The handoff precedes opening, remaining-budget and pre-send ticks.
        # A previous route can end on a later tick than its final decision.
        first_event=steps[0]["model_event"]
        ticks=record["events"][first_event-4:first_event]
        if len(ticks)!=4 or any(e["kind"]!="clock" for e in ticks):
            raise ValueError("unknown comparison clock prefix")
        start=ticks[0]["value"][0]
    visible={"n0": nodes["n0"]}
    best="n0"
    for step,card,dispatch in zip(steps,choice["steps"],slot["dispatch_ids"],strict=True):
        if window is not None:
            comparison_prefix.explain(card,step,nodes,visible,best,plan)
        top=step["best_after"]
        best=top
        used=step["used"]
        if card["charge_upper_micro_cny"] is None:
            all_charged=False
        else:
            spent+=card["charge_upper_micro_cny"]
        point=dict(turn=step["turn"],tokens=used["tokens"],best=top,
                   G=nodes[top]["feedback"].get("G",1.0),
                   upper_micro_cny=spent if all_charged else None,
                   dispatch_id=dispatch,seconds=(step["ended_ns"]-start+record["result"]["setup_ns"])/1e9)
        curves.append(point)
        if window is not None:
            point["elapsed_ns"]=step["ended_ns"]-start+record["result"]["setup_ns"]
            if not all_charged:
                point["tokens"]=None
        if first is None and top!="n0":
            first=point
    def checkpoint(key,cap):
        if route["decision"]=="inconclusive":
            return None
        return next((p["G"] for p in reversed(curves) if p[key] is not None and p[key]<=cap),1.0)
    created=route["nodes"][1:]
    errors=[i for i,s in enumerate(steps) if s["outcome"] in
            {"invalid_source","invalid_action","invalid_parent","wrong_answer","input_mutated",
             "runtime_error","invalid_type","timeout","invalid_length","repeated_hypothesis"}]
    opportunities=[i for i in errors if i+1<len(steps)]
    def repaired(i):
        s=steps[i+1]
        return nodes.get(s.get("node"),{}).get("gate",{}).get("status")=="eligible"
    after=choice["selected_G"]
    feedback=window is None or slot["strategy"]!="D"
    if window is not None and (route["selected"]!=slot["selected"]
                               or (route["selected"] is not None and route["selected"]!=best)):
        raise ValueError("comparison selection mismatch")
    initial=choice["steps"][0]["G"] if steps else None
    return dict(**slot,selected_G=after,first_qualified=first,chain=chain[::-1],
                valid_sources=len(created),distinct_sources=len({n["sha256"] for n in created}),
                evaluated=sum("gate" in n for n in created),branched=choice["branched"],returns=choice["returns"],
                errors=len(errors),repair_opportunities=len(opportunities) if feedback else None,
                next_gate_passes=sum(repaired(i) for i in opportunities) if feedback else None,
                initial_G=initial,improvement=after/initial-1 if initial and after else None,
                curve=curves,requests=[checkpoint("turn",k) for k in range(1,7)],
                tokens=[checkpoint("tokens",k) for k in plan["token_checkpoints"]],
                seconds=[checkpoint("seconds",k) for k in plan["time_seconds"]],
                upper_micro_cny=spent if all_charged else None,decisions=choice["steps"],
                elapsed_ns=(route["elapsed_ns"] if window is None else window[1]-start)
                           +record["result"]["setup_ns"])


def analyze(root,summary,*,version="v2"):
    if version not in ("v1","v2"):
        raise ValueError("unknown comparison report version")
    records={}
    windows={}
    for meta,expected in zip(summary["controls"],summary["archives"],strict=True):
        r=read_json(root/meta["id"]/"search.json")
        if digest(r)!=expected:
            raise ValueError("comparison changed during export")
        records[meta["id"]]=r
        if version=="v2":
            windows[meta["id"]]=comparison_prefix.windows(r)
    rows=[]
    for slot in summary["slots"]:
        if slot["status"]=="not_started":
            rows.append(slot)
        else:
            record=records[slot["run_id"]]
            idx=slot["position"]-1
            route=record["result"]["runs"][idx]
            window=windows[slot["run_id"]][idx] if version=="v2" else None
            rows.append(_metrics(route,record,slot,summary["design"],window))
    bill=summary["billing"]
    if (len(rows)!=27 or sum(len(r["dispatch_ids"]) for r in rows)!=bill["dispatches"]
            or not bill["held_micro_cny"] and sum(r.get("upper_micro_cny",0) for r in rows)
            !=bill["settled_upper_micro_cny"]):
        raise ValueError("inconsistent comparison totals")
    report=dict(schema="development-comparison-report-"+version,summary_sha256=digest(summary),rows=rows,
                billing=bill,controls=summary["controls"],tokens=summary["design"]["token_checkpoints"],
                seconds=summary["design"]["time_seconds"],requests=list(range(1,7)))
    if version=="v2":
        report["prefixes"]=comparison_prefix.totals(rows,report["requests"])
        report["repairs"]=comparison_prefix.repairs(rows)
    return report


def export(root,summary,out,*,version="v2"):
    if out.resolve().is_relative_to(root.resolve()):
        raise ValueError("separate report directory required")
    report=analyze(root,summary,version=version)
    name="comparison.html" if version=="v1" else "budget.html"
    template=(Path(__file__).parents[1]/"web/static"/name).read_text("utf8")
    payload=json.dumps(report,ensure_ascii=False,allow_nan=False,separators=(",",":")).replace("<",r"\u003c")
    out.mkdir(parents=True,exist_ok=False)
    write_once(out/"metrics.json",report)
    with (out/"index.html").open("x",encoding="utf8",newline="\n") as page:
        page.write(template.replace("EVOLAB_COMPARISON_PAYLOAD",payload))
