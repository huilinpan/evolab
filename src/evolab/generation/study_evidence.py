"""Read-only checks of study artifacts. No model, Docker or candidate execution."""
import hashlib
import re

from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.generation import repair, study
from evolab.generation.imports import exported_spec
from evolab.generation.proposals import request_payload
from evolab.generation.report import REASONS, _markdown, public_tests
from evolab.runner import docker

BASE = {"manifest.json", "summary.json", "summary.md"}
COMMON = {"spec.json", "tests.json", "report.json", "report.md"}
OUTPUTS = COMMON | {"solution.py", "changes.diff", *(f"v{i}.py" for i in range(repair.LIMIT+1))}


def _check(condition):
    if not condition:
        raise ValueError("inconsistent generation study evidence")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _bytes(path):
    _check(not path.is_symlink() and path.is_file() and path.stat().st_size <= 4_194_304)
    return path.read_bytes()


def _json(path):
    return decode_json(_bytes(path))


def index(root):
    """Enumerate only fixed names. Never follow paths supplied by an archive."""
    files = {}
    jobs = {j.name for j in study.JOBS}
    for entry in root.iterdir():
        if entry.name in jobs:
            _check(not entry.is_symlink() and not entry.is_junction() and entry.is_dir())
            for child in entry.iterdir():
                _check(child.name in OUTPUTS)
                files[f"{entry.name}/{child.name}"] = _sha(_bytes(child))
        elif entry.name != "index.json":
            _check(entry.name in BASE)
            files[entry.name] = _sha(_bytes(entry))
    return dict(sorted(files.items()))


def _hex(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)


def _natural(value):
    return type(value) is int and value >= 0


def _calls(plan, job, report, sources, manifest):
    stats = report["provider"]
    calls = stats["calls"]
    mode = manifest["mode"]
    _check(_natural(stats["requests"]) and _natural(stats["replays"]))
    if job.command == "review":
        _check(stats["origin"] == "local_candidate" and not calls and not stats["requests"]
               and not stats["replays"] and stats["model_version"] is None)
        return
    _check(stats["origin"] == mode)
    if mode == "replay":
        _check(stats["requests"] == 0 and stats["model_version"] is None
               and stats["recording_sha256"] == manifest["recordings"][job.task])
        _check(stats["replays"] == sum(c["status"] != "replay_miss" for c in calls))
    else:
        _check(stats["replays"] == 0 and "recording_sha256" not in stats)
        _check(stats["requests"] == sum(c["status"] != "model_unavailable" for c in calls))
        if stats["requests"]:
            _check(_hex(stats["model_version"]) and stats["runtime"].startswith("llama-cpp-python "))
    start = int(job.command == "repair")
    stop = report.get("stop", report["status"])
    extra = stop in {"duplicate", "invalid_response", "model_unavailable", "model_error", "replay_miss"}
    _check(len(calls) == len(sources)-start+int(extra) and len(calls)+start <= repair.LIMIT+1)
    for i, call in enumerate(calls, start):
        _check(_natural(call["elapsed_ms"]) and call["action"] == ("repair" if i else "generate"))
        if call["usage"] is not None:
            _check(mode == "local_model" and set(call["usage"]) <= {"prompt_tokens", "completion_tokens"}
                   and all(_natural(n) for n in call["usage"].values()))
        if i:
            previous = report["attempts"][i-1]
            _check(previous["failed_cases"] and previous["status"] in repair.FAILURES
                   and previous["holdout"]["status"] == "not_started")
            request = request_payload(plan.spec, source=sources[i-1], failure=previous["findings"][0])
        else:
            request = request_payload(plan.spec, examples=public_tests(plan))
        _check(call["request_sha256"] == digest(request))
        if i < len(sources):
            _check(call["status"] == "proposed" and call["source_sha256"] == _sha(sources[i].encode()))
        elif stop == "duplicate":
            _check(call["status"] == "proposed" and _hex(call["source_sha256"]))
        else:
            _check(call["status"] == stop and "source_sha256" not in call)


def _gates(plan, attempt):
    failed = set(attempt["failed_cases"])
    if failed:
        example = attempt["findings"][0]["example"]
        _check(example["id"] in failed)
        case = next(c for c in plan.public + plan.properties if c.id == example["id"])
        _check(digest(example["expected"]) == digest(case.expected))
        _check(digest({k: example[k] for k in plan.spec.args}) == digest(case.inputs.model_dump()))
    if attempt["status"] in repair.FAILURES and attempt["holdout"]["status"] == "not_started":
        _check(bool(failed))
        for name, cases in [("public_summary", plan.public), ("properties", plan.properties)]:
            total = len(cases)
            passed = sum(c.id not in failed for c in cases)
            gate = attempt[name]
            _check(gate["total"] == total and gate["passed"] == passed)
            _check((gate["status"] == "passed") == (passed == total))
    if attempt["status"] == "verified":
        for key, cases in [("public_summary", plan.public), ("properties", plan.properties), ("holdout", plan.holdout)]:
            _check(attempt[key] == dict(status="passed", passed=len(cases), total=len(cases)))


def _versions(folder, job, plan, report, mode):
    attempts = report.get("attempts", [])
    expected = COMMON.copy()
    if not attempts:
        _check(job.command == "generate" and not report["deliverable"]
               and report["status"] in {"invalid_response", "model_error", "model_unavailable", "replay_miss"})
        _check({p.name for p in folder.iterdir()} == expected)
        return []
    _check(len(attempts) <= repair.LIMIT+1 and report["repair_rounds"] == len(attempts)-1)
    _check(job.command != "review" or len(attempts) == 1)
    sources, parent, receipts = [], None, []
    ids = {c.id for c in plan.public + plan.properties}
    for i, attempt in enumerate(attempts):
        name = f"v{i}"
        if job.command == "review":
            source = job.source
        else:
            expected.add(f"{name}.py")
            source = _bytes(folder/f"{name}.py").decode()
        if i == 0 and job.source is not None:
            _check(source == job.source)
        sources.append(source)
        version = dict(id=name, attempt=i+1, parent=parent, sha256=_sha(source.encode()),
                       origin="local_candidate" if not i and job.source is not None else mode,
                       action="repair" if i else "review" if job.source is not None else "generate")
        _check(digest({k: attempt[k] for k in version}) == digest(version))
        parent = version["sha256"]
        _check(attempt["status"] in REASONS and set(attempt["failed_cases"]) <= ids)
        static_hash = repair._identity(source, plan.spec)
        _check(attempt["static"]["passed"] is (static_hash is not None))
        _check(attempt["static"].get("ast_sha256") == static_hash)
        rows = [r for r in report["executions"] if r["version"] == name]
        receipts.extend(rows)
        phases = [r["phase"] for r in rows]
        _check(phases in ([], ["development"], ["development", "holdout"]))
        if not static_hash:
            _check(not rows and attempt["status"] == "invalid_source")
        if attempt["holdout"]["status"] != "not_started":
            _check(i == len(attempts)-1 and len(rows) == 2 and not attempt["failed_cases"])
        else:
            _check(len(rows) < 2)
        if attempt["status"] == "verified" or attempt["failed_cases"]:
            _check(len(rows) == (2 if attempt["status"] == "verified" else 1))
            _check(all(r["transport"] == "ok" and r["cleanup_verified"] is True
                       and r["container"] and r["returncode"] == 0 for r in rows))
        _gates(plan, attempt)
    _check(receipts == report["executions"] and version == report["candidate"])
    _check(all(report[k] == attempts[-1][k] for k in
               ("status", "static", "public_summary", "properties", "holdout", "findings")))
    _check(report["deliverable"] is (report["status"] == "verified" and job.command != "review"))
    _check(report["stop"] in REASONS)
    if report["status"] == "verified":
        env = report["environment"]
        _check(env["status"] == "ready" and env["probe_cleanup_verified"] is True and env["image"] == docker.IMAGE)
        _check(report["stop"] in {"verified", "already_correct"} and not report["findings"])
        _check(digest(report["public"]) == digest([
            dict(id=c.id, status="passed", expected=c.expected, actual=c.expected, mutated=False)
            for c in plan.public]))
    if job.command != "review":
        expected.add("solution.py")
        _check(_bytes(folder/"solution.py") == sources[-1].encode())
        if len(attempts) > 1:
            expected.add("changes.diff")
            diff = repair._diff(sources[0], sources[-1], "v0.py", f"v{len(sources)-1}.py")
            _check(_bytes(folder/"changes.diff") == diff.encode())
    _check({p.name for p in folder.iterdir()} == expected)
    return sources


def _verify(root, plans, expect):
    fingerprint = _sha(_bytes(root/"index.json"))
    _check(expect is None or expect == fingerprint)
    _check(_json(root/"index.json") == index(root))
    manifest = _json(root/"manifest.json")
    mode, recordings = manifest["mode"], manifest["recordings"]
    _check(mode in ("local_model", "replay"))
    _check(set(recordings) == (set(plans) if mode == "replay" else set()))
    _check(all(_hex(h) for h in recordings.values()))
    _check(digest(manifest) == digest(study.manifest(plans, mode, recordings)))
    reports, blocked, models, containers = {}, False, set(), set()
    for job in study.JOBS:
        folder = root/job.name
        if blocked:
            _check(not folder.exists())
            continue
        plan = plans[job.task]
        report = _json(folder/"report.json")
        _check(report["command"] == job.command and report["task"] == job.task
               and report.get("auto_repair", False) is (job.command == "generate"))
        _check(_natural(report["elapsed_ms"]) and report["spec_sha256"] == plan.spec_sha256
               and report["oracle_version"] == plan.oracle_version and report["holdout_version"] == plan.holdout_version)
        origin = report.get("candidate", {}).get("origin", mode)
        _check(digest(_json(folder/"spec.json")) == digest(exported_spec(plan, origin)))
        _check(digest(_json(folder/"tests.json")) == digest(public_tests(plan)))
        sources = _versions(folder, job, plan, report, mode)
        for receipt in report.get("executions", []):
            name = receipt["container"]
            if name:
                _check(isinstance(name, str) and name not in containers)
                containers.add(name)
        _calls(plan, job, report, sources, manifest)
        if report["provider"]["model_version"]:
            models.add(report["provider"]["model_version"])
        _check(_bytes(folder/"report.md") == ("\n".join(_markdown(report))+"\n").encode())
        reports[job.name] = report
        blocked = report.get("stop", report["status"]) in study.BLOCKERS
    _check(len(models) <= 1)
    summary = study.summarize(mode, reports)
    _check(digest(_json(root/"summary.json")) == digest(summary))
    _check(_bytes(root/"summary.md") == study.markdown(summary).encode())
    return summary, fingerprint


def verify(root, plans, expect):
    try:
        return _verify(root, plans, expect)
    except (OSError, ValueError, IndexError, KeyError, TypeError, AttributeError, RecursionError,
            OverflowError, StopIteration) as exc:
        raise ValueError("generation study evidence or external digest mismatch") from exc
