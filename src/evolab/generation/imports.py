"""Validate a small external contract and hand-labelled public examples."""
from pathlib import Path

from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.generation.acceptance import EventInput, RankingInput, checked, make_plan
from evolab.generation.report import public_tests
from evolab.generation.review import with_probes
from evolab.generation.spec import CollapseSpec, Decision, RankingSpec


def read_file(path: Path, limit=12_000):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("file exceeds size limit")
    return raw.decode("utf-8")


def _examples(spec, examples):
    if type(examples) is not list or len(examples) > 16:
        raise ValueError("expected up to 16 examples")
    inputs = []
    for row in examples:
        if not isinstance(row, dict) or set(row) != {*spec.args, "expected"}:
            raise ValueError("invalid example")
        fields = {arg: row[arg] for arg in spec.args}
        if any(type(v) is not list or len(v) > 256 for v in fields.values()):
            raise ValueError("invalid size")
        if isinstance(spec, CollapseSpec):
            item = EventInput.model_validate(fields)
            numbers = item.events
        else:
            item = RankingInput.model_validate(fields)
            numbers = item.customers + tuple(x for c, cents, _ in item.orders for x in (c, cents))
        if any(n.bit_length() > 63 for n in numbers):
            raise ValueError("integer outside import bounds")
        if digest(row["expected"]) != digest(checked(spec, "check", item).expected):
            raise ValueError("independent answer mismatch")
        inputs.append(item)
    return tuple(inputs)


def _exported(data):
    if not isinstance(data, dict) or data.pop("origin", None) not in (
            "rule_codegen", "local_candidate", "replay", "local_model", "rule_repair"):
        raise ValueError
    expected_hash = data.pop("spec_sha256", None)
    extras = data.pop("examples", [])
    if extras and data.pop("examples_sha256", None) != digest(extras):
        raise ValueError
    probes = data.pop("review_probes", False)
    contract = CollapseSpec if data.get("entry") == "collapse_runs" else RankingSpec
    spec = contract.model_validate(data)
    if type(probes) is not bool or digest(spec.model_dump()) != expected_hash or digest(data) != expected_hash:
        raise ValueError
    return spec, _examples(spec, extras), probes


def import_spec(path):
    try:
        data = decode_json(read_file(path, 1048576).encode())
        if not isinstance(data, dict):
            raise ValueError
        if data.get("version") == "python-function-v1":
            from evolab.generation.function_spec import parse
            return parse(data), ()
        if "spec_sha256" in data:
            spec, inputs, _ = _exported(data)
            return Decision(status="ready", spec=spec), inputs
        task = data.pop("task", None)
        examples = data.pop("examples", [])
        origin = data.pop("example_origin", "user")
        if origin == "model":
            return Decision(status="draft", questions=("仅有模型自拟测试，请提供独立核对的公开期望。",)), ()
        if origin != "user":
            raise ValueError
        if task == "collapse_runs" and not data:
            spec = CollapseSpec()
        elif task == "rank_customers" and set(data) == {"metric", "k"}:
            spec = RankingSpec.model_validate(data)
        elif task not in ("rank_customers", "collapse_runs"):
            return Decision(status="unsupported", questions=("仅支持 rank_customers 与 collapse_runs。",)), ()
        else:
            raise ValueError
        return Decision(status="ready", spec=spec), _examples(spec, examples)
    except (OSError, ValueError, RecursionError):
        return Decision(status="invalid_spec", invalid=("spec",), questions=(
            "请检查规格字段、输入类型和规模，并核对每条公开用例的预期。",)), ()


def exported_spec(plan, origin):
    data = dict(plan.spec.model_dump(), origin=origin, spec_sha256=plan.spec_sha256)
    if any(case.id.startswith("probe-") for case in plan.properties):
        data["review_probes"] = True
    extras = [{k: v for k, v in row.items() if k != "id"}
              for row in public_tests(plan) if row["id"].startswith("user-")]
    if extras:
        data.update(examples=extras, examples_sha256=digest(extras))
    return data


def recheck(directory):
    try:
        data = decode_json(read_file(directory / "spec.json", 1048576).encode())
        spec, inputs, probes = _exported(data)
        plan = make_plan(spec, inputs)
        if probes:
            plan = with_probes(plan)
        tests = decode_json(read_file(directory / "tests.json", 1048576).encode())
        if digest(tests) != digest(public_tests(plan)):
            raise ValueError
        return plan, read_file(directory / "solution.py")
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError("invalid export or changed public tests") from exc
