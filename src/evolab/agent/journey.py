"""Explain checked pilot decisions from their observed prefixes. No provider calls."""
from collections import Counter, defaultdict
from pathlib import Path
import json

from evolab.agent import deepseek
from evolab.contracts import digest
from evolab.evidence import read_json


def route_summary(route,events):
    nodes={n["id"]:n for n in route["nodes"]}
    choices,children=[],defaultdict(set)
    latest="n0"
    for step in route["steps"]:
        node=nodes.get(step.get("node"))
        parent=node["parent_id"] if node else None
        ctx=step["request"]["context"]
        pool=ctx["legal_parents"]
        if parent and parent not in pool:
            raise ValueError("selected unavailable parent")
        # Ignore duplicates, rejected actions and unstarted gates. Opening siblings
        # count as branching but not as voluntary returns to a previous node.
        gate=node.get("gate") if node else None
        evaluated=bool(gate and gate["status"] not in ("runner_unavailable","not_started"))
        returned=bool(evaluated and route["strategy"]=="C" and len(pool)>1 and parent!=latest)
        if evaluated:
            children[parent].add(node["sha256"])
        feedback=node["feedback"] if node else {}
        usage=events[step["model_event"]]["value"]["usage"]
        cost=(usage["input_tokens"]*deepseek.INPUT + usage["output_tokens"]*deepseek.OUTPUT
              if usage is not None else None)
        action=step.get("action") or {}
        choices.append(dict(turn=step["turn"],outcome=step["outcome"],node=step.get("node"),
            parent=parent,available=pool,latest=latest,returned=returned,evaluated=evaluated,
            prior_best=step["best_before"],best=step["best_after"],G=feedback.get("G"),
            worst=feedback.get("worst"),interval=feedback.get("interval"),loads=feedback.get("loads"),
            hypothesis=action.get("hypothesis"),parent_reason=action.get("parent_reason"),risk=action.get("risk"),
            input_tokens=usage["input_tokens"] if usage else None,output_tokens=usage["output_tokens"] if usage else None,
            charge_upper_micro_cny=cost,request_sha256=step["request_hash"],event=step["model_event"]))
        if node:
            latest=node["id"]
    selected=route["selected"]
    best=nodes[selected]["feedback"] if selected else {}
    return dict(strategy=route["strategy"],decision=route["decision"],selected=selected,stop=route["stop"],
                branched=any(len(x)>=2 for x in children.values()),returns=sum(c["returned"] for c in choices),
                selected_G=best.get("G"),steps=choices,used=route["used"],
                counts=dict(Counter(c["outcome"] for c in choices)))


def build(root,summary):
    tasks=[]
    for descriptor,expected in zip(summary["tasks"],summary["archives"],strict=True):
        record=read_json(root/descriptor["id"]/"search.json")
        if digest(record)!=expected:
            raise ValueError("pilot changed during decision export")
        routes=[route_summary(r,record["events"]) for r in record["result"]["runs"]]
        tasks.append(dict(task=descriptor["task"],id=descriptor["id"],stop=descriptor["stop"],
                          controls=descriptor["controls"],routes=routes))
    steps=[s for t in tasks for r in t["routes"] for s in r["steps"]]
    bill=summary["billing"]
    if (len(steps)!=bill["dispatches"]
            or sum(s["charge_upper_micro_cny"] or 0 for s in steps)!=bill["settled_upper_micro_cny"]
            or sum(s["charge_upper_micro_cny"] is None for s in steps)*deepseek.HOLD!=bill["held_micro_cny"]):
        raise ValueError("decision export does not match pilot charges")
    return dict(schema="pilot-journey-v1",scope="development_only",pilot_sha256=digest(summary),
                model=summary["design"]["model"],billing=bill,tasks=tasks,requests=len(steps),
                returns=sum(s["returned"] for s in steps),evaluated=sum(s["evaluated"] for s in steps))


def export(root,summary,file):
    if file.resolve().is_relative_to(root.resolve()) or file.suffix.lower()!=".html":
        raise ValueError("choose a new HTML file outside the pilot archive")
    data=build(root,summary)
    page=(Path(__file__).parents[1]/"web/static/journey.html").read_text("utf8")
    encoded=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(",",":")).replace("<",r"\u003c")
    with file.open("x",encoding="utf8",newline="\n") as stream:
        stream.write(page.replace("EVOLAB_JOURNEY_PAYLOAD",encoded))
