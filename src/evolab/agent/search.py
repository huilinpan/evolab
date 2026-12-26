"""One development task per search, with a mandatory same-source control."""
import json
from datetime import datetime, timezone
from uuid import uuid4

from pydantic import Field, StrictInt

from evolab.agent.evaluation import Evaluation, Journal, public_timing
from evolab.agent import branch, memory
from evolab.agent.policy import GUIDED_V2, LEGACY, resolve
from evolab.agent.model import ACTION, BRANCH_ACTION, DemoAdapter, Finish, Request, Response, source_ast
from evolab.benchmarks.tasks import TASKS, signature
from evolab.agent.query_demo import QueryDemo
from evolab.contracts import Candidate, Contract, digest
from evolab.runner.docker import DockerRunner
from evolab.verification import RUN_ID


STRATEGIES = ("A", "B", "C", "AB", "BC", "ABC")


class Budget(Contract):
    requests: StrictInt = Field(default=10, ge=1, le=10)
    proposals: StrictInt = Field(default=6, ge=1, le=6)
    tokens: StrictInt = Field(default=40_000, ge=1, le=40_000)
    seconds: StrictInt = Field(default=600, ge=1, le=600)


def _request(spec, model, strategy, nodes, feedback, remaining, turn, best, policy=LEGACY):
    parent = nodes[-1]
    interface = signature(spec.id)
    context = dict(
        prompt_version=f"{spec.id.lower()}-linear-v1", task=spec.id, version=spec.version,
        description=spec.description, examples=[c.model_dump(mode="json") for c in spec.examples],
        contract=interface.contract, hotspot=interface.hotspot,
        actions=["propose"] if strategy == "A" else ["propose", "finish"],
        propose_fields=["parent_id", "hypothesis", "expected_effect", "risk", "source"],
        finish_fields=["node_id", "reason", "risk"],
        legal_parents=[parent["id"]], best_id=best["id"],
        parent={"id": parent["id"], "source": parent["source"]},
        feedback=feedback, remaining=remaining)
    if spec.id not in TASKS:
        context.update(constraints=spec.constraints, contract_sha256=spec.contract_sha256,
                       profiles=spec.profiles, sizes=spec.sizes)
    if strategy == "C":
        del context["parent"]
        context.update(policy.options(nodes), prompt_version=f"{spec.id.lower()}-branch-v1")
        context["propose_fields"].append("parent_reason")
    if policy != LEGACY:
        context["policy"] = policy.name
    return Request(model=model, strategy=strategy, turn=turn, context=context)


def _call(io, adapter, req, step, used):
    # Reserve before dispatch. Unknown usage is never silently billed as zero.
    reserved = req.input_bound + req.max_output_tokens
    used["requests"] += 1
    used["tokens"] += reserved
    step.update(request=req.model_dump(), request_hash=req.key, reserved=reserved,
                model_event=len(io.events))
    if io.recorder:
        io.recorder.reserve(step, used)

    def dispatch():
        try:
            reply = Response.model_validate(adapter.complete(req.model_copy(deep=True)), strict=True)
            if reply.error or reply.finish_reason == "error":
                reply = reply.model_copy(update={"text": ""})
            return reply.model_dump()
        except Exception:
            return dict(text="", usage=None, finish_reason="error", error="invalid_response")

    raw = io.take("model", req.key, dispatch)
    response = Response.model_validate(raw, strict=True)
    usage = response.usage
    if usage is None:
        step["outcome"] = "usage_unknown"
        return None
    if (usage.input_tokens > req.input_bound or usage.output_tokens > req.max_output_tokens
            or ("provider_v1" not in req.context and len(response.text.encode()) > req.max_output_tokens)):
        step["outcome"] = "usage_overrun"
        return None
    used["tokens"] -= reserved - usage.input_tokens - usage.output_tokens
    used["input_tokens"] += usage.input_tokens
    used["output_tokens"] += usage.output_tokens
    if response.error or response.finish_reason == "error":
        step["outcome"] = response.error or "provider_error"
        return None
    return response


def _parse(response, used, request):
    strategy, ctx = request.strategy, request.context
    parents = ctx["legal_parents"]
    try:
        if response.finish_reason != "stop":
            return None, "truncated"
        payload = json.loads(response.text)
        if isinstance(payload, dict) and payload.get("action") == "propose":
            used["proposals"] += 1
        contract = BRANCH_ACTION if strategy == "C" else ACTION
        action = contract.validate_python(payload, strict=True)
        if isinstance(action, Finish):
            if (strategy == "A" or action.node_id not in (*parents, ctx["best_id"])
                    or not action.reason.strip() or not action.risk.strip()):
                return None, "invalid_finish"
            return action, None
        if action.parent_id not in parents:
            return None, "invalid_parent"
        if strategy == "C":
            if not action.parent_reason.strip():
                return None, "invalid_action"
            if branch.repeated_hypothesis(action, ctx):
                return None, "repeated_hypothesis"
        if any(not s.strip() for s in (action.hypothesis, action.expected_effect, action.risk)):
            return None, "invalid_action"
    except (ValueError, RecursionError):
        return None, "invalid_action"
    try:
        source_ast(action.source, ctx["task"])
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None, "invalid_source"
    return action, None


def _rank(node):
    result = node.get("feedback", {})
    return (result.get("G", 1), result.get("worst", 1), -int(node["id"][1:]))


def _search(evaluation, adapter, model, strategy, limits, setup_ns, memory_enabled, provider=False, policy=LEGACY):
    io = evaluation.io
    cap = limits.model_dump()
    if strategy == "A":
        cap.update(requests=1, proposals=1)
    if strategy == "D":
        cap.update(requests=6, proposals=6)
    # Anchor before the opening tick, which may be the first clock after
    # recovery. The first handoff is setup_ns, later ones end the prior route.
    deadline = io.now + (cap["seconds"] * 10**9 - setup_ns)
    start = io.tick()
    used = dict(requests=0, proposals=0, tokens=0, input_tokens=0, output_tokens=0)
    root = dict(id="n0", parent_id=None, source=evaluation.baseline,
                sha256=Candidate(id="n0", source=evaluation.baseline).sha256,
                ast_hash=source_ast(evaluation.baseline, evaluation.spec.id), feedback=dict(status="baseline"))
    nodes = [root]
    if io.recorder:
        io.recorder.route(strategy, cap, root, used)
    entries = []
    best = root
    steps = []
    feedback = root["feedback"]
    invalid = 0
    stop = None

    while not stop:
        io.tick()
        stop = io.stop(deadline)
        if stop:
            break
        remaining = {k: cap[k] - used[k] for k in ("requests", "proposals", "tokens")}
        if not remaining["proposals"] or not remaining["requests"]:
            stop = "proposal_limit" if not remaining["proposals"] else "request_limit"
            break
        if strategy == "D":
            # Independent draws have the same public input as a first single shot.
            # Use the actual running totals only on the controller side.
            req = _request(evaluation.spec, model, "A", [root], root["feedback"],
                           dict(requests=1, proposals=1, tokens=limits.tokens), 1, root)
        else:
            req = _request(evaluation.spec, model, strategy, nodes, feedback, remaining,
                           len(steps) + 1, best, policy)
        if provider:
            from evolab.agent.deepseek import format_request
            format_request(req)
        if memory_enabled:
            req = memory.enrich(req, entries)
        if req.input_bound + req.max_output_tokens > remaining["tokens"]:
            stop = "token_limit"
            break
        io.tick()
        stop = io.stop(deadline)
        if stop:
            break
        if steps:
            steps[-1]["continue"] = True
        step = dict(turn=len(steps)+1, started_ns=io.now, best_before=best["id"])
        if memory_enabled is not None:
            step["retrieval"] = memory.trace(req, entries)
        steps.append(step)
        response = _call(io, adapter, req, step, used)
        if io.recorder:
            io.recorder.settle(io.events[-1], step, used)
        io.tick()
        stop = io.stop(deadline)
        if response is None:
            stop = stop or step["outcome"]
        elif stop:
            step["outcome"] = stop
        else:
            action, error = _parse(response, used, req)
            if error:
                step["outcome"] = error
                correction = error
                if policy == GUIDED_V2 and error == "invalid_action":
                    try:
                        obj = json.loads(response.text)
                    except (ValueError, RecursionError):
                        obj = None
                    if (isinstance(obj, dict) and obj.get("action") == "propose"
                            and obj.get("parent_id") not in req.context["legal_parents"]):
                        correction = "invalid_parent_format"
                feedback = policy.correction(correction, req.context)
                invalid += 1
                if strategy == "A" or (strategy != "D" and invalid == 2):
                    stop = "invalid_action" if strategy == "A" else "consecutive_invalid"
            elif isinstance(action, Finish):
                step.update(action=action.model_dump(), outcome="finish")
                stop = "finish"
            else:
                invalid = 0
                ident = f"n{len(nodes)}"
                candidate = Candidate(id=ident, source=action.source)
                node = dict(id=ident, parent_id=action.parent_id, source=action.source,
                            sha256=candidate.sha256, ast_hash=source_ast(action.source, evaluation.spec.id))
                step.update(action=action.model_dump(exclude={"source"}), node=ident)
                if io.recorder:
                    io.recorder.propose(step, node, used)
                if strategy == "C":
                    node["hypothesis"] = action.hypothesis
                same, similar = memory.match(nodes, node)
                if similar and memory_enabled is not None:
                    node["ast_like"] = similar
                nodes.append(node)
                if same:
                    node["reused"] = same["id"]
                    feedback = dict(status="duplicate", original=same["id"], result=same["feedback"])
                else:
                    io.tick()
                    stop = io.stop(deadline)
                    feedback = dict(status=stop)
                    if not stop:
                        gate = evaluation.gate(strategy + "-" + ident, action.source)
                        node["gate"] = gate
                        feedback = gate["feedback"]
                        io.tick()
                        stop = io.stop(deadline)
                        if gate["status"] == "not_started" and not io.cancel:
                            raise ValueError("missing gate without cancellation")
                        if gate["status"] == "runner_unavailable":
                            stop = "runner_unavailable"
                        elif gate["status"] == "eligible" and not stop:
                            timing = evaluation.pair(strategy + "-" + ident, action.source, gate, deadline)
                            node["timing"] = timing
                            feedback = public_timing(timing)
                            stop = io.stop(deadline)
                            if feedback["status"] == "inconclusive":
                                stop = stop or "evaluation_interrupted"
                node["feedback"] = feedback
                if memory_enabled is not None:
                    entries.append(memory.summarize(evaluation.spec.id, node, step))
                step["outcome"] = feedback["status"]
                if not stop and feedback["status"] == "qualified_local" and _rank(node) > _rank(best):
                    best = node
                if strategy == "A" and not stop:
                    stop = "single_shot"
        step.update(used=used.copy(), best_after=best["id"], feedback=feedback, ended_ns=io.now)
        step["continue"] = False
        if io.recorder:
            io.recorder.step(step, nodes[-1] if "node" in step else None)

    blocked = stop in {"runner_unavailable", "evaluation_interrupted", "cancelled", "time_limit",
                       "usage_unknown", "usage_overrun", "provider_error", "recording_miss",
                       "unavailable", "invalid_response"}
    decision = "inconclusive" if blocked else "keep_baseline" if best is root else "qualified_local"
    result = dict(strategy=strategy, limits=cap, used=used, elapsed_ns=io.now-start, steps=steps,
                nodes=nodes, stop=stop, best_id=best["id"], selected=None if blocked else best["id"],
                decision=decision)
    if strategy == "C":
        result["branch"] = branch.summary(nodes)
        if memory_enabled is not None:
            result["repair_attempts"] = memory.attempts(nodes, result["branch"]["repairs"])
    if memory_enabled is not None:
        result["experience"] = entries
    if io.recorder:
        io.recorder.lock_route(result)
    return result


def _drive(config, io, runner=None, adapter=None, *, comparison=False):
    run_id = config["id"]
    strategy = config["strategy"]
    if "memory" in config and type(config["memory"]) is not bool:
        raise ValueError("invalid memory setting")
    if not RUN_ID.fullmatch(run_id) or (not comparison and strategy not in STRATEGIES):
        raise ValueError("unknown search configuration")
    limits = Budget.model_validate(config["limits"], strict=True)
    baseline = config["baseline"]
    task = config.get("task", "D01")
    if not isinstance(task, str) or task not in TASKS:
        raise ValueError("unknown task")
    provider = config["origin"] == "provider"
    policy = resolve(config.get("policy", "legacy"))
    if "policy" in config and (provider or policy == LEGACY or "task" not in config or "memory" not in config):
        raise ValueError("invalid policy configuration")
    if comparison:
        from evolab.agent.deepseek import STRUCTURED
        if (not provider or config["model"] != STRUCTURED or sorted(strategy) != list("BCD")
                or baseline != TASKS[task].baseline or config.get("memory") is not True
                or limits != Budget() or "task" not in config or "policy" in config):
            raise ValueError("invalid comparison configuration")
    elif provider:
        from evolab.agent.deepseek import MODEL, STRUCTURED
        if (config["model"] not in (MODEL, STRUCTURED) or config.get("task") != task
                or baseline != TASKS[task].baseline
                or config.get("memory") is not True or strategy != "ABC" or limits != Budget()):
            raise ValueError("invalid development pilot")
    source_ast(baseline, task)
    ev = Evaluation(io, runner, baseline, run_id, task)
    if io.recorder:
        io.recorder.start(config, ev.manifest, ev.spec.seed)
    result = dict(manifest=ev.manifest, pilots=ev.pilots, runs=[], status="inconclusive")
    io.tick()
    # Charge shared setup against each strategy's wall budget.
    deadline = limits.seconds * 10**9
    stop = io.stop(deadline)
    if not stop:
        env = ev.probe()
        result["environment"] = env
        io.tick()
        if env["status"] == "not_started" and not io.cancel:
            raise ValueError("missing probe without cancellation")
        stop = "runner_unavailable" if env["status"] == "runner_unavailable" else io.stop(deadline)
    for name in ("baseline", "identical"):
        if stop:
            break
        gate = ev.gate(name, baseline)
        result[name] = gate
        io.tick()
        if gate["status"] == "not_started":
            if not io.cancel:
                raise ValueError("missing gate without cancellation")
            stop = "cancelled"
        elif gate["status"] != "eligible":
            stop = "runner_unavailable" if gate["status"] == "runner_unavailable" else "baseline_failed"
        else:
            stop = io.stop(deadline)
    if not stop:
        control = ev.pair("identical", baseline, result["identical"], deadline)
        result["control"] = control
        summary = control["summary"]
        stop = io.stop(deadline)
        if summary["decision"] != "keep_baseline":
            stop = stop or ("noise_stop" if "calibration" in summary else "control_failed")
    result["setup_ns"] = io.now
    if not stop:
        for name in strategy:
            run = _search(ev, adapter, config["model"], name, limits, result["setup_ns"],
                          False if name=="D" else config.get("memory"), provider, policy)
            result["runs"].append(run)
            if run["decision"] == "inconclusive":
                stop = run["stop"]
                break
    if not stop:
        result["status"] = "completed"
    result.update(stop=stop or "completed", elapsed_ns=io.now, measured_ns=ev.measured_ns)
    io.seal()
    schema = 4 if "policy" in config else 3 if "task" in config else 2 if "memory" in config else 1
    record = dict(schema=5 if comparison else schema, config=config, events=io.events, result=result)
    if io.recorder:
        io.recorder.finish(record)
    return record


def run(*, strategy="AB", budget=None, baseline=None, adapter=None, runner=None, journal=None,
        memory_enabled=True, task="D01", policy="legacy"):
    if task not in TASKS:
        raise ValueError("unknown task")
    if baseline is None:
        baseline = TASKS[task].baseline
    adapter = adapter or (DemoAdapter() if task == "D01" else QueryDemo(task))
    if adapter.origin == "provider":
        raise ValueError("live provider disabled in offline search")
    config = dict(id=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8],
                  strategy=strategy, model=adapter.name, origin=adapter.origin,
                  baseline=baseline, limits=(budget or Budget()).model_dump(), memory=memory_enabled)
    if task != "D01":
        config["task"] = task
    if policy != "legacy":
        config.update(task=task, policy=resolve(policy).name)
    return _drive(config, journal or Journal(), runner or DockerRunner(), adapter)


def reconstruct(record):
    config = record["config"]
    fields = {"id", "strategy", "model", "origin", "baseline", "limits"}
    if record["schema"] in (2, 3, 4):
        fields.add("memory")
    if record["schema"] in (3, 4):
        fields.add("task")
    if record["schema"] == 4:
        fields.add("policy")
    if set(config) != fields:
        raise ValueError("invalid search configuration")
    rebuilt = _drive(config, Journal(record["events"]))
    if digest(rebuilt) != digest(record):
        raise ValueError("search evidence differs from recomputed result")
    return rebuilt
