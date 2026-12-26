"""Reproducible, offline inspection of reviewed public material only."""
from evolab.agent.model import OUTPUT_LIMIT, source_ast
from evolab.agent.readiness import budget_check
from evolab.agent.search import _request
from evolab.benchmarks import public_loads
from evolab.benchmarks.public import prepare
from evolab.benchmarks.tasks import PUBLIC, TASKS, inputs
from evolab.contracts import digest
from evolab.evaluator.paired import PROTOCOL, fingerprints
from evolab.runner.docker import worker_for


def preview(suite, strategy, policy):
    limits = policy["limits"]
    remaining = {k: limits[k] for k in ("requests", "proposals", "tokens")}
    root = dict(id="n0", source=suite.baseline, feedback=dict(status="baseline"))
    request = _request(suite.spec, "offline-preview", strategy, [root], root["feedback"], remaining, 1, root)
    version = f"{suite.spec.id.lower()}-{policy['prompt']}-v1"
    if (request.context["prompt_version"] != version or request.max_output_tokens != OUTPUT_LIMIT
            or request.input_bound + request.max_output_tokens > remaining["tokens"]):
        raise ValueError("prompt version or offline budget mismatch")
    return dict(request=request.model_dump(), sha256=request.key, simulated_bytes=request.input_bound)


def inspect_task(task, strategies):
    suite = prepare(task)
    key = suite.spec.id
    prompts = {s: preview(suite, s, strategies[s]) for s in "ABC"}
    if len({digest([p["request"]["context"][k] for k in (
            "task", "version", "description", "contract", "constraints", "contract_sha256",
            "examples", "profiles", "sizes", "hotspot")]) for p in prompts.values()}) != 1:
        raise ValueError("inconsistent public context")
    groups = fingerprints(suite.groups)
    return dict(task=key, contract_sha256=suite.spec.contract_sha256,
                baseline_sha256=task["source_sha256"], ast_sha256=source_ast(suite.baseline, key),
                worker_sha256=digest(worker_for(key)), generator=public_loads.VERSION,
                gate=dict(count=len(suite.cases), inputs_sha256=digest(inputs(suite.cases)),
                          cases_sha256=digest([c.model_dump() for c in suite.cases])),
                profiles=[dict(slot=k, name=name, sizes=[list(map(len, c.args)) for c in suite.groups[k]],
                               cases_sha256=groups[k]) for k, name in suite.profile_names.items()],
                prompts=prompts)


def preflight(plan, ceiling, quote=None, scope=None):
    # Compare the complete non-code, non-task policy to the reviewed E20 draft.
    # Tasks have their own independent contract digests. A scenario is not a quote.
    policy = {k: v for k, v in plan.items() if k not in ("tasks", "code")}
    if (digest(policy) != "285ffd8c35cf6eca2d2bc61b1683d7959f8000b7a61440328c144015cbebb149"
            or [t["id"] for t in plan["tasks"]] != list(PUBLIC) or set(PUBLIC) & set(TASKS)):
        raise ValueError("expected unchanged offline E20 policy and all six public tasks")
    tasks = [inspect_task(task, plan["strategies"]) for task in plan["tasks"]]
    # Development sizes/seed are not formal load definitions.
    scoring = {k: v for k, v in PROTOCOL.items() if k not in ("seed", "sizes")}
    scoring["resampling_seed"] = PROTOCOL["seed"]
    return dict(schema="public-preflight-v1", plan_sha256=digest(plan), code=plan["code"],
                tasks=tasks, scoring=scoring, planned=plan["planned"], started=0,
                budget=budget_check(plan, ceiling, quote, scope),
                confirmation=dict(started=False, locked_slots=0, required_slots=plan["planned"],
                                  policy=plan["confirmation"]),
                frozen=False, execution_enabled=False, paid_enabled=False,
                blockers=["search_disabled", "unfrozen", "provider_meter_unverified",
                          "spending_not_authorized", "searches_not_locked", "confirmation_disabled"])
