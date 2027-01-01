"""Reconstruct routed requests from the frozen spec, public evidence and ledger."""
from evolab.contracts import digest
from evolab.generation import model_routing as routing
from evolab.generation.pipeline_provider import PipelineProvider, proposal_request
from evolab.generation.proposals import ProposalError


def summarize(config, ledger):
    policy = routing.policy_for(config)
    rows = ledger["attempts"]
    calls = [r["cost"] for r in rows if "cost" in r]
    roles = {}
    for action,role in policy["roles"].items():
        attempts = [r for r in rows if r["stage"]==action]
        costs = [r["cost"] for r in attempts if "cost" in r]
        roles[action] = dict(origin=role["kind"],model=role["model"],limit=role["max_calls"],
                             attempts=len(attempts),failed=sum(c["status"]!="proposed" for c in costs),
                             interrupted=len(attempts)-len(costs),requests=sum(c["requests"] for c in costs),
                             simulated_requests=sum(c["simulated_requests"] for c in costs),
                             replays=sum(c["replays"] for c in costs),
                             reserved=routing.reserved(policy,attempts))
    return dict(plan=policy["plan"],roles=roles,policy_sha256=digest(policy),cloud_requests=0,
                output_budget=policy["output_budget"],output_reserved=routing.reserved(policy,rows),
                simulated_requests=sum(c["simulated_requests"] for c in calls),
                failed=sum(c["status"]!="proposed" for c in calls),not_started=len(ledger["not_started"]))


def lines(summary):
    result = ["","## 模型路由","",
              f"规划来源 {summary['plan']} · 模拟请求 {summary['simulated_requests']} 次 · 真实云端请求 0 次",
              f"输出额度已结算或预留 {summary['output_reserved']} / {summary['output_budget']} Token。"
              f"失败 {summary['failed']} 次，未启动 {summary['not_started']} 次。未报告输出用量时保留单次上限。","",
              "| 动作 | 来源 | 逻辑模型 | 派发 / 上限 | 实际请求 | 模拟请求 | 回放 | 失败 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for role,v in summary["roles"].items():
        result.append(f"| {role} | {v['origin']} | {v['model']} | {v['attempts']} / {v['limit']} | "
                      f"{v['requests']} | {v['simulated_requests']} | {v['replays']} | {v['failed']} |")
    return result+["","模拟传输与回放仅验证流程，不能证明真实模型质量。"]


def check(ok):
    if not ok:
        raise ValueError("routing evidence mismatch")


def _cost(frozen,call,row,run_id,index,request,parent,tape_index):
    action = row["stage"]
    expected = routing.metadata(frozen,run_id,row["generation"],index,request,parent)
    for key,value in expected.items():
        check(digest(call[key])==digest(value))
    kind,status = expected["origin"],call["status"]
    check(status in {"proposed","timeout","model_error","invalid_response","model_unavailable",
                     "replay_miss","request_too_large","sensitive_input"})
    fields = set(expected)|{"usage","status","requests","simulated_requests","replays","elapsed_ms"}
    if status=="proposed":
        fields.add("source_sha256")
    if kind=="local_model" and status!="sensitive_input":
        fields.add("runtime")
    check(set(call)==fields)
    check((row["status"]=="timeout")==(status=="timeout"))
    check(type(call["elapsed_ms"]) is int and call["elapsed_ms"]>=0)
    check(digest(row["usage"])==digest(call["usage"]))
    routing.transport.usage_fields(call["usage"],expected["max_tokens"])
    for field in ("requests","replays","simulated_requests"):
        check(type(call[field]) is int and call[field] in (0,1))
    if status=="sensitive_input":
        check(routing.sensitive(request) and not any(call[k] for k in ("requests","replays","simulated_requests")))
        return
    if kind in routing.TAPED:
        try:
            value = routing.recorded(frozen,tape_index,action,parent)
        except ProposalError:
            check(status=="replay_miss" and not call["replays"])
        else:
            check(call["replays"]==1 and status!="replay_miss")
            if status=="proposed":
                check(routing.sha(PipelineProvider._source(value))==call["source_sha256"])
        check(call["usage"] is None)
    else:
        check(not call["replays"] and status!="replay_miss")
    invoked = status not in ("replay_miss","request_too_large")
    check(call["simulated_requests"]==int(kind in routing.SIMULATED and invoked))
    if kind=="local_model":
        check(status=="model_unavailable" or call["requests"]==1 and bool(call["runtime"]))
    else:
        check(call["requests"]==int(kind=="local_service" and invoked))


def audit(config,report,spec,tests,sources):
    policy = routing.policy_for(config)
    ledger = report["ledger"]
    rows = ledger["attempts"]
    computed = summarize(config,ledger)
    check(report["status"]==("verified" if report["deliverable"] else "blocked"))
    check(digest(computed)==digest(report["routing"]) and computed["output_reserved"]<=policy["output_budget"])
    check(sum(r["requests"] for r in computed["roles"].values())==report["requests"])
    check(sum(r["replays"] for r in computed["roles"].values())==report["replays"])
    check(sum(r["stage"]=="plan" and r["status"]=="done" for r in rows)==1)
    check(rows[0]["binding"]==digest(dict(spec=digest(spec.model_dump()))))
    if config["confirmation_required"]:
        from evolab.generation import function_spec
        check(function_spec.draft(spec,origin="rules")["plan_sha256"]==report["plan_sha256"])
        check(any(r["stage"]=="confirm" and r["status"]=="done" and
                  r["binding"]==digest(report["plan_sha256"]) for r in rows))
    index = tape_index = delivered = 0
    for pos,row in enumerate(rows):
        action = row["stage"]
        check(row["units"]==int(action in routing.ACTIONS or action=="plan"))
        if action not in routing.ACTIONS:
            check("cost" not in row)
            continue
        check(not routing.denied(policy,action,rows[:pos]) and row["slot"]==f"proposal-{index}")
        if row["status"]=="interrupted":
            check("cost" not in row and row["usage"] is None)
            continue
        check(row["status"] in ("done","timeout"))
        c = row["cost"]
        parent,source,failure,parent_id = None,None,None,None
        if action!="generate":
            node = next((n for n in report["nodes"][:delivered] if n["sha256"]==c["parent_sha256"]
                         and n["status"]!="duplicate"),None)
            check(node is not None)
            parent_id,parent = node["id"],node["sha256"]
            source = sources[parent_id]
            if action=="repair":
                failure = node["review"]["finding"]
                check(failure["reproduced"] is True and failure["case"]==node["development"]["counterexample"])
        check(row["binding"]==digest(dict(binding=digest(config),index=index,action=action,parent=parent,
                                          parent_id=parent_id,feedback=digest(failure))))
        request = proposal_request(index,spec,tests,action,source,failure)
        _cost(config["provider"],c,row,ledger["run_id"],index,request,parent,tape_index)
        if row["status"]=="done":
            check(digest(report["calls"][index])==digest(c))
            if c["status"]=="proposed":
                node = report["nodes"][delivered]
                check(node["action"]==action and node["sha256"]==c["source_sha256"] and node["parent_id"]==parent_id)
                delivered += 1
            index += 1
            tape_index += int(c["origin"] in routing.TAPED)
    check(index==len(report["calls"]) and delivered==len(report["nodes"]))
