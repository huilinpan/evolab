"""EV-06 & EV-07: static entry call-graph/scope analysis and diagnostic hotspot optimization plan."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from evolab import cli, repository
from evolab.contracts import digest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORDERS_SAMPLE = REPO_ROOT / "plans" / "repo-sample"


def _write_snapshot(root: Path, files: dict[str, str], *, workload=("work.py", "entry"), tests=("test_m.py",)):
    root.mkdir(parents=True, exist_ok=True)
    manifest_files = {}
    for name, content in files.items():
        data = content.encode("utf-8")
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        manifest_files[name] = sha256(data).hexdigest()
    manifest = {
        "schema": "repo-inspect-v1",
        "files": manifest_files,
        "workload": {"path": workload[0], "function": workload[1]},
        "tests": list(tests),
        "lock": "requirements.txt",
    }
    (root / "evolab-repo.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return root


# ---------- EV-06: Entry call-graph, impact scope & unsuitable targets ----------

def test_ev06_orders_scope_locates_count_orders_and_flags_append_log(tmp_path):
    scope = repository.analyze_scope(ORDERS_SAMPLE)
    assert scope["schema"] == "repo-scope-v1"
    assert scope["executed"] is False
    assert scope["entry"] == {"path": "report_workload.py", "function": "render_report"}
    assert scope["admissible_targets"] == ["inventory_counts.py:count_orders"]

    # Call graph traces render_report -> count_orders
    assert any(
        e["caller"] == "report_workload.py:render_report" and e["callee"] == "inventory_counts.py:count_orders"
        for e in scope["call_graph"]
    )
    by_target = {t["target"]: t for t in scope["targets"]}
    co = by_target["inventory_counts.py:count_orders"]
    assert co["reachable_from_entry"] is True
    assert co["auto_modify_eligible"] is True
    assert co["classification"] == "admissible"
    assert ["report_workload.py:render_report", "inventory_counts.py:count_orders"] in co["call_chains"]
    assert co["reasons"] == []

    # append_log performs file I/O, lacks annotations, and is unreachable -> clearly unsuitable
    al = by_target["inventory_counts.py:append_log"]
    assert al["reachable_from_entry"] is False
    assert al["auto_modify_eligible"] is False
    assert al["classification"] == "excluded_unsuitable"
    assert "signature" in al["reasons"]
    assert "file_io_or_context_manager" in al["reasons"]
    assert "unreachable_from_entry" in al["reasons"]

    # Protected files cannot be modified
    assert "test_counts.py" in scope["protected_files"]
    assert "report_workload.py" in scope["protected_files"]
    assert "evolab-repo.json" in scope["protected_files"]

    # CLI `evolab repo scope` works and refuses overwriting existing output dir
    out = tmp_path / "orders-scope"
    assert cli.main(["repo", "scope", str(ORDERS_SAMPLE), "--out", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {"scope.json", "report.md"}
    assert cli.main(["repo", "scope", str(ORDERS_SAMPLE), "--out", str(out)]) == 2


def test_ev06_multihop_call_chain_and_unsuitable_target_taxonomy(tmp_path):
    snap = _write_snapshot(tmp_path / "multi", {
        "requirements.txt": "# stdlib\n",
        "test_m.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        "work.py": (
            "from service import run_pipeline\n"
            "def entry():\n"
            "    return run_pipeline([1, 2], [1])\n"
        ),
        "service.py": (
            "import core\n"
            "CACHE = {}\n"
            "def run_pipeline(a, b):\n"
            "    write_audit(a)\n"
            "    return core.fast_match(a, b)\n"
            "def write_audit(xs):\n"
            "    CACHE['n'] = len(xs)\n"
            "    return xs\n"
        ),
        "core.py": (
            "def fast_match(items: list[int], queries: list[int]) -> list[int]:\n"
            "    return [sum(x == q for x in items) for q in queries]\n"
            "async def fetch_remote(items: list[int], queries: list[int]) -> list[int]:\n"
            "    return []\n"
        ),
    })
    scope = repository.analyze_scope(snap)
    assert scope["admissible_targets"] == ["core.py:fast_match"]
    by_target = {t["target"]: t for t in scope["targets"]}
    assert by_target["core.py:fast_match"]["reachable_from_entry"] is True
    assert ["work.py:entry", "service.py:run_pipeline", "core.py:fast_match"] in by_target["core.py:fast_match"]["call_chains"]
    # write_audit is reachable from entry, yet excluded due to global state & signature!
    wa = by_target["service.py:write_audit"]
    assert wa["reachable_from_entry"] is True
    assert wa["auto_modify_eligible"] is False
    assert "external_state" in wa["reasons"]
    # fetch_remote is async & unreachable -> excluded
    fr = by_target["core.py:fetch_remote"]
    assert fr["auto_modify_eligible"] is False
    assert "async_or_generator" in fr["reasons"]


# ---------- EV-07: Diagnostic hotspot profiling & optimization plan ----------

def _sample_profile(manifest_sha256: str) -> dict:
    return {
        "schema": "repo-diagnostic-profile-v1",
        "snapshot_sha256": manifest_sha256,
        "entry": "report_workload.py:render_report",
        "timing_phase": "diagnostic_only",
        "total_entry_ns": 145_000_000,
        "peak_memory_bytes": 1_048_576,
        "rows": [
            {
                "target": "inventory_counts.py:count_orders",
                "calls": 1,
                "cumulative_ns": 138_713_502,
                "own_ns": 138_200_000,
                "peak_memory_bytes": 524_288,
            },
            {
                "target": "inventory_counts.py:append_log",
                "calls": 0,
                "cumulative_ns": 0,
                "own_ns": 0,
                "peak_memory_bytes": 0,
            },
        ],
    }


def test_ev07_hotspot_plan_separates_diagnosis_from_timing_and_verifies_replay(tmp_path):
    from evolab import repo_profile

    scope = repository.analyze_scope(ORDERS_SAMPLE)
    prof_file = tmp_path / "profile.json"
    prof_file.write_text(json.dumps(_sample_profile(scope["manifest_sha256"]), indent=2), encoding="utf-8")

    out = tmp_path / "orders-plan"
    assert cli.main(["repo", "plan", str(ORDERS_SAMPLE), "--profile-evidence", str(prof_file), "--out", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == {"scope.json", "plan.json", "checksum.txt", "report.md"}

    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert plan["schema"] == "repo-optimization-plan-v1"
    # Diagnostic profiling MUST be strictly separated from formal paired timing
    assert plan["timing_phase"] == "diagnostic_only"
    assert plan["formal_timing_executed"] is False
    assert plan["auto_apply"] is False
    assert plan["recommended_target"] == "inventory_counts.py:count_orders"
    assert len(plan["workloads"]) == 4

    by_target = {h["target"]: h for h in plan["hotspots"]}
    co = by_target["inventory_counts.py:count_orders"]
    assert co["admission_status"] == "admitted"
    assert co["calls"] == 1
    assert co["cumulative_ns"] == 138_713_502
    assert co["own_ns"] == 138_200_000
    assert co["cumulative_share"] > 0.90
    assert co["peak_memory_bytes"] == 524_288
    assert co["admission_reasons"]

    al = by_target["inventory_counts.py:append_log"]
    assert al["admission_status"] == "excluded"
    assert "file_io_or_context_manager" in al["exclusion_reasons"]

    md = (out / "report.md").read_text(encoding="utf-8")
    assert "诊断采样与正式计时严格分离" in md
    assert "count_orders" in md and "append_log" in md

    # Read-only verification passes on untouched plan, rejects tampered plan
    assert repo_profile.verify_plan(out, ORDERS_SAMPLE)["recommended_target"] == "inventory_counts.py:count_orders"
    tampered = deepcopy(plan)
    tampered["recommended_target"] = "inventory_counts.py:append_log"
    (out / "plan.json").write_text(json.dumps(tampered), encoding="utf-8")
    (out / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    with pytest.raises(ValueError):
        repo_profile.verify_plan(out, ORDERS_SAMPLE)


def test_ev07_rejects_corrupt_profile_and_handles_unavailable_live_docker(tmp_path, monkeypatch):
    from evolab import repo_profile
    from evolab.runner import docker

    scope = repository.analyze_scope(ORDERS_SAMPLE)

    # 1. Corrupt profile: own_ns > cumulative_ns, mismatched snapshot_sha256, bool calls
    for mutate in (
        lambda p: p["rows"][0].__setitem__("own_ns", p["rows"][0]["cumulative_ns"] + 1),
        lambda p: p.__setitem__("snapshot_sha256", "0" * 64),
        lambda p: p["rows"][0].__setitem__("calls", True),
        lambda p: p.__setitem__("timing_phase", "retest"),
    ):
        bad = _sample_profile(scope["manifest_sha256"])
        mutate(bad)
        with pytest.raises(ValueError):
            repo_profile.build_plan(ORDERS_SAMPLE, bad)

    # 2. Live profiling when Docker is unavailable returns inconclusive / runner_unavailable cleanly without host exec
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda self: {"status": "runner_unavailable", "error": "down"})
    out_unavail = tmp_path / "live-unavail"
    assert cli.main(["repo", "plan", str(ORDERS_SAMPLE), "--live", "--out", str(out_unavail)]) == 2
    plan_un = json.loads((out_unavail / "plan.json").read_text(encoding="utf-8"))
    assert plan_un["status"] == "runner_unavailable"
    assert plan_un["formal_timing_executed"] is False
    assert plan_un["scope"]["admissible_targets"] == ["inventory_counts.py:count_orders"]


def test_ev06_handles_cyclic_calls_and_pure_unreachable_function(tmp_path):
    snap = _write_snapshot(tmp_path / "cycle", {
        "requirements.txt": "# stdlib\n",
        "test_m.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        "work.py": "from mod import step_a\ndef entry():\n    return step_a([1], [1])\n",
        "mod.py": (
            "def step_a(xs: list[int], qs: list[int]) -> list[int]:\n"
            "    return step_b(xs, qs)\n"
            "def step_b(xs: list[int], qs: list[int]) -> list[int]:\n"
            "    return step_a(xs, qs)\n"
            "def orphan_pure(xs: list[int], qs: list[int]) -> list[int]:\n"
            "    return [len(xs) for _ in qs]\n"
        ),
    })
    scope = repository.analyze_scope(snap)
    by_target = {t["target"]: t for t in scope["targets"]}
    assert by_target["mod.py:step_a"]["reachable_from_entry"] is True
    assert by_target["mod.py:step_b"]["reachable_from_entry"] is True
    orphan = by_target["mod.py:orphan_pure"]
    assert orphan["reachable_from_entry"] is False
    assert orphan["classification"] == "unreachable"
    assert orphan["reasons"] == ["unreachable_from_entry"]


def test_ev07_cli_verify_and_mocked_live_docker_profiler(tmp_path, monkeypatch):
    from evolab.contracts import ExecutionResult
    from evolab.runner import docker

    scope = repository.analyze_scope(ORDERS_SAMPLE)
    sample = _sample_profile(scope["manifest_sha256"])

    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda self: {"status": "ready"})
    monkeypatch.setattr(
        docker,
        "_container",
        lambda script, data: ExecutionResult(
            status="ok",
            stdout=json.dumps(sample),
            returncode=0,
            container="prof-mock-1",
            cleanup_verified=True,
        ),
    )
    out_live = tmp_path / "orders-live"
    assert cli.main(["repo", "plan", str(ORDERS_SAMPLE), "--live", "--out", str(out_live)]) == 0
    assert cli.main(["repo", "plan", str(ORDERS_SAMPLE), "--verify", str(out_live)]) == 0

    # Zero-call active target yields no_admissible_hotspot cleanly
    zero_prof = deepcopy(sample)
    zero_prof["rows"][0].update(calls=0, cumulative_ns=0, own_ns=0)
    zfile = tmp_path / "zero.json"
    zfile.write_text(json.dumps(zero_prof), encoding="utf-8")
    out_zero = tmp_path / "orders-zero"
    assert cli.main(["repo", "plan", str(ORDERS_SAMPLE), "--profile-evidence", str(zfile), "--out", str(out_zero)]) == 0
    zp = json.loads((out_zero / "plan.json").read_text(encoding="utf-8"))
    assert zp["status"] == "no_admissible_hotspot"
    assert zp["recommended_target"] is None
    z_by_t = {h["target"]: h for h in zp["hotspots"]}
    assert "zero_diagnostic_calls" in z_by_t["inventory_counts.py:count_orders"]["exclusion_reasons"]


def test_unavailable_diagnostics_cannot_admit_a_target(tmp_path, monkeypatch):
    from evolab import repo_profile
    monkeypatch.setattr(repo_profile.docker.DockerRunner, "doctor",
                        lambda self: {"status": "runner_unavailable"})
    scope, plan = repo_profile.profile_live(ORDERS_SAMPLE)
    plan["admitted_targets"] = list(scope["admissible_targets"])
    repo_profile.save_plan(scope, plan, tmp_path / "plan", ORDERS_SAMPLE)
    with pytest.raises(ValueError):
        repo_profile.verify_plan(tmp_path / "plan", ORDERS_SAMPLE)

