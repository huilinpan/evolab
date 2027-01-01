"""EV-G06: optimize a first verified generated function with isolated paired retest.

All candidate checks and timings go through isolated runner/session mocks in unit tests;
no candidate code is ever executed on the host.
"""
from copy import deepcopy
import json

import pytest

from evolab import cli
from evolab.contracts import ExecutionResult, digest
from evolab.generation import acceptance, codegen, report as gen_report
from evolab.generation.imports import exported_spec
from evolab.generation.spec import CollapseSpec, RankingSpec
from evolab.runner import docker


def _make_verified_export(folder, spec, *, repair_rounds=1, model_requests=0, origin="rule_codegen"):
    plan = acceptance.make_plan(spec)
    source = codegen.generate(spec)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solution.py").write_text(source, encoding="utf-8", newline="\n")
    gen_report.write_json(folder / "spec.json", exported_spec(plan, origin))
    gen_report.write_json(folder / "tests.json", gen_report.public_tests(plan))
    gen_report.write_json(folder / "report.json", {
        "command": "repair" if repair_rounds else "generate",
        "status": "verified",
        "deliverable": True,
        "task": spec.entry,
        "version": spec.version,
        "spec_sha256": plan.spec_sha256,
        "oracle_version": plan.oracle_version,
        "holdout_version": plan.holdout_version,
        "repair_rounds": repair_rounds,
        "elapsed_ms": 420,
        "provider": {
            "origin": origin,
            "requests": model_requests,
            "replays": 0,
            "calls": [],
            "model_version": None,
        },
        "candidate": {"id": "candidate-1", "sha256": digest(source), "origin": origin},
    })
    return plan, source


def test_dedicated_workloads_cover_order_ratios_and_small_guard():
    from evolab.generation import optimize

    # RankingSpec workloads must be spec-specific (never D01) and parameterize orders/customers/refund/cancel + small_guard
    r_spec = RankingSpec(metric="net", k=2)
    r_loads, r_profiles = optimize.build_workloads(r_spec)
    assert list(r_loads) == ["small_guard", "high_cancel", "high_refund", "many_customers"]
    assert r_profiles["small_guard"]["small_guard"] is True
    assert r_profiles["small_guard"]["orders_count"] < r_profiles["high_cancel"]["orders_count"]
    assert r_profiles["high_cancel"]["cancel_ratio"] >= 0.50
    assert r_profiles["high_refund"]["refund_ratio"] >= 0.40
    assert r_profiles["many_customers"]["customers_count"] > r_profiles["high_cancel"]["customers_count"]
    # Every workload case carries an independently verified expected tuple matching spec
    for name, cases in r_loads.items():
        assert len(cases) == 1
        assert cases[0].expected == acceptance.checked(r_spec, name, cases[0].inputs).expected

    # Changing metric from net -> paid changes independent expected values on the same workload inputs
    p_loads, _ = optimize.build_workloads(RankingSpec(metric="paid", k=2))
    assert p_loads["high_refund"][0].inputs == r_loads["high_refund"][0].inputs
    assert p_loads["high_refund"][0].expected != r_loads["high_refund"][0].expected

    # CollapseSpec also has its own dedicated workloads with small_guard
    c_spec = CollapseSpec()
    c_loads, c_profiles = optimize.build_workloads(c_spec)
    assert list(c_loads) == ["small_guard", "long_runs", "alternating", "mixed_runs"]
    assert c_profiles["small_guard"]["small_guard"] is True


def _patch_gen_isolated(monkeypatch, plan, *, incumbent_source, challenger_source,
                        inc_ns, chl_ns, wrong_challenger=False, doctor_ready=True):
    from evolab.generation import optimize, verification

    counter = {"n": 0}

    def fake_doctor(self):
        if not doctor_ready:
            return {"status": "runner_unavailable", "error": "docker down"}
        return {
            "status": "ready", "python": "3.12.14", "server": "linux 29.10.2",
            "image": docker.IMAGE, "image_id": "sha256:" + "a" * 64,
            "wall_seconds": docker.WALL_SECONDS, "stream_bytes": docker.OUTPUT_BYTES,
            "protocol_bytes": docker.PROTOCOL_BYTES,
            "probe_container": "opt-probe-0", "probe_cleanup_verified": True,
            "limits": {
                "uid": 65534, "root_read_only": True, "interfaces": ["lo"],
                "memory_max": 512 * 1024**2, "pids_max": 32, "tmp_bytes": 16 * 1024**2,
                "caps": 0, "no_new_privileges": 1, "docker_socket": False,
                "python": "3.12.14", "cpu_max": ["100000", "100000"],
            },
        }

    def _exec_cases(source, inputs_list):
        counter["n"] += 1
        all_cases = plan.public + plan.properties + plan.holdout
        by_inputs = {digest(c.inputs.model_dump(mode="json")): c for c in all_cases}
        rows = []
        for idx, item in enumerate(inputs_list):
            case = by_inputs[digest(item.model_dump(mode="json"))]
            val = list(case.expected)
            if wrong_challenger and source == challenger_source and idx == 0:
                val = [999]
            rows.append({"kind": "list", "value": val, "mutated": False})
        return ExecutionResult(
            status="ok",
            stdout=json.dumps({"status": "ok", "rows": rows}),
            returncode=0,
            container=f"opt-gate-{counter['n']}",
            cleanup_verified=True,
        )

    class FakeSession:
        def __init__(self, source, *, task):
            counter["n"] += 1
            self.name = f"opt-sess-{counter['n']}"
            self.source = source
            self.task = task
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def measure(self, cases):
            idx = self.calls
            self.calls += 1
            load = cases[0].id
            return inc_ns(load, idx) if self.source == incumbent_source else chl_ns(load, idx)

    monkeypatch.setattr(docker.DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(docker.DockerRunner, "execute_ranking", lambda self, s, inp: _exec_cases(s, inp))
    monkeypatch.setattr(docker.DockerRunner, "execute_events", lambda self, s, inp: _exec_cases(s, inp))
    monkeypatch.setattr(optimize, "session", FakeSession)


def test_ev_g06_wins_small_guard_regression_wrong_answer_noise_and_replay(tmp_path, monkeypatch):
    from evolab.generation import optimize

    spec = RankingSpec(metric="net", k=2)
    gen_dir = tmp_path / "gen-net"
    plan, inc_src = _make_verified_export(gen_dir, spec, repair_rounds=1, model_requests=0)
    chl_src = optimize.rule_optimize(spec)
    assert chl_src != inc_src
    assert codegen.check_source(chl_src, spec)

    chl_file = tmp_path / "challenger.py"
    chl_file.write_text(chl_src, encoding="utf-8", newline="\n")

    # 1. Reliable win across all 4 workloads (including small_guard) -> challenger_wins & selected.py == challenger
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: 40_000_000,
        chl_ns=lambda load, i: 25_000_000 if load != "small_guard" else 38_000_000,
    )
    out_win = tmp_path / "opt-win"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(chl_file), "--out", str(out_win)]) == 0
    assert {p.name for p in out_win.iterdir()} == {
        "optimize.json", "checksum.txt", "report.md", "incumbent.py", "challenger.py", "selected.py"
    }
    rec = json.loads((out_win / "optimize.json").read_text(encoding="utf-8"))
    assert rec["summary"]["decision"] == "challenger_wins"
    assert rec["summary"]["winner"] == "challenger"
    assert (out_win / "selected.py").read_text(encoding="utf-8") == chl_src
    # Report separates generation cost, repair rounds, and function timing!
    assert rec["generation_cost"]["repair_rounds"] == 1
    assert rec["generation_cost"]["model_requests"] == 0
    assert rec["generation_cost"]["generation_elapsed_ms"] == 420
    md = (out_win / "report.md").read_text(encoding="utf-8")
    assert "生成与修复成本" in md and "函数配对耗时" in md and "small_guard" in md

    # Read-only offline replay passes and rejects tampering
    rep_out = tmp_path / "opt-win-replay"
    assert cli.main(["optimize", "--replay-archive", str(out_win), "--out", str(rep_out)]) == 0
    assert (rep_out / "report.md").read_text(encoding="utf-8") == md

    for change in (
        lambda r: r["correctness"]["challenger"].update(deliverable=False),
        lambda r: r["retest"]["cleanup_verified"].clear(),
        lambda r: r["calibration"]["samples"].pop(),
        lambda r: r.update(worker="different"),
    ):
        broken = deepcopy(rec)
        change(broken)
        with pytest.raises(ValueError):
            optimize.verify_record(broken)
    tampered = deepcopy(rec)
    tampered["retest"]["raw"][0]["order"] = ["challenger", "incumbent"]
    t_dir = tmp_path / "opt-tampered"
    t_dir.mkdir()
    for fname in ("incumbent.py", "challenger.py", "selected.py"):
        (t_dir / fname).write_bytes((out_win / fname).read_bytes())
    (t_dir / "optimize.json").write_text(json.dumps(tampered), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    assert cli.main(["optimize", "--replay-archive", str(t_dir), "--out", str(tmp_path / "opt-tampered-out")]) == 2

    # 2. Small-input regression (fast on large loads, 0.80x slower on small_guard!) -> keep_incumbent
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: 40_000_000,
        chl_ns=lambda load, i: 50_000_000 if load == "small_guard" else 20_000_000,
    )
    out_small = tmp_path / "opt-small-reg"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(chl_file), "--out", str(out_small)]) == 0
    rec_small = json.loads((out_small / "optimize.json").read_text(encoding="utf-8"))
    assert rec_small["summary"]["decision"] == "keep_incumbent"
    assert rec_small["summary"]["reason"] == "small_input_regression"
    assert (out_small / "selected.py").read_text(encoding="utf-8") == inc_src

    # 3. Faster but wrong answer challenger -> challenger_rejected, never timed, keeps incumbent
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: pytest.fail("must not time incorrect challenger"),
        chl_ns=lambda load, i: pytest.fail("must not time incorrect challenger"),
        wrong_challenger=True,
    )
    out_wrong = tmp_path / "opt-wrong"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(chl_file), "--out", str(out_wrong)]) == 1
    rec_wrong = json.loads((out_wrong / "optimize.json").read_text(encoding="utf-8"))
    assert rec_wrong["summary"]["decision"] == "challenger_rejected"
    assert rec_wrong["calibration"] is None and rec_wrong["retest"] is None
    assert (out_wrong / "selected.py").read_text(encoding="utf-8") == inc_src

    # 4. Noisy calibration -> inconclusive, keeps incumbent, never times challenger
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: 80_000_000 if i % 2 == 0 else 25_000_000,
        chl_ns=lambda load, i: pytest.fail("must stop on noisy calibration"),
    )
    out_noise = tmp_path / "opt-noise"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(chl_file), "--out", str(out_noise)]) == 2
    rec_noise = json.loads((out_noise / "optimize.json").read_text(encoding="utf-8"))
    assert rec_noise["summary"]["decision"] == "inconclusive"
    assert rec_noise["summary"]["reason"] == "calibration_noise_exceeded"
    assert (out_noise / "selected.py").read_text(encoding="utf-8") == inc_src

    # 5. Docker unavailable -> inconclusive / runner_unavailable, keeps incumbent, zero host execution
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: pytest.fail("no timing when unavailable"),
        chl_ns=lambda load, i: pytest.fail("no timing when unavailable"),
        doctor_ready=False,
    )
    out_unavail = tmp_path / "opt-unavail"
    assert cli.main(["optimize", "--from", str(gen_dir), "--rule-optimize", "--out", str(out_unavail)]) == 2
    rec_un = json.loads((out_unavail / "optimize.json").read_text(encoding="utf-8"))
    assert rec_un["summary"]["decision"] == "inconclusive"
    assert rec_un["summary"]["reason"] == "runner_unavailable"
    assert (out_unavail / "selected.py").read_text(encoding="utf-8") == inc_src


def test_ev_g06_supports_collapse_runs_task_family(tmp_path, monkeypatch):
    from evolab.generation import optimize

    spec = CollapseSpec()
    gen_dir = tmp_path / "gen-collapse"
    plan, inc_src = _make_verified_export(gen_dir, spec, repair_rounds=0)
    chl_src = optimize.rule_optimize(spec)
    assert chl_src != inc_src

    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda load, i: 30_000_000,
        chl_ns=lambda load, i: 20_000_000,
    )
    out = tmp_path / "opt-collapse"
    assert cli.main(["optimize", "--from", str(gen_dir), "--rule-optimize", "--out", str(out)]) == 0
    rec = json.loads((out / "optimize.json").read_text(encoding="utf-8"))
    assert rec["task"] == "collapse_runs"
    assert rec["summary"]["decision"] == "challenger_wins"
    assert rec["order_audit"]["total_pairs"] == 40


def test_ev_g06_edge_cases_static_reject_identical_replay_candidate_and_session_wire(tmp_path, monkeypatch):
    from evolab.generation import optimize
    from evolab.runner.session import Session

    spec = RankingSpec(metric="paid", k=3)
    gen_dir = tmp_path / "gen-paid"
    plan, inc_src = _make_verified_export(gen_dir, spec, repair_rounds=0)
    chl_src = optimize.rule_optimize(spec)
    assert codegen.check_source(chl_src, spec)

    # 1. Invalid AST challenger -> rejected immediately before Docker or timing
    bad_file = tmp_path / "bad_ast.py"
    bad_file.write_text("import os\ndef rank_customers(orders, customers):\n    return []\n", encoding="utf-8")
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source="",
        inc_ns=lambda l, i: pytest.fail("must not time static-invalid challenger"),
        chl_ns=lambda l, i: pytest.fail("must not time static-invalid challenger"),
        doctor_ready=False,
    )
    out_ast = tmp_path / "opt-bad-ast"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(bad_file), "--out", str(out_ast)]) == 1
    rec_ast = json.loads((out_ast / "optimize.json").read_text(encoding="utf-8"))
    assert rec_ast["summary"]["reason"] == "challenger_static_rejected"
    assert (out_ast / "selected.py").read_text(encoding="utf-8") == inc_src

    # 2. Identical source -> keep_incumbent / identical_source without running retest phase
    same_file = tmp_path / "same.py"
    same_file.write_text(inc_src, encoding="utf-8", newline="\n")
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=inc_src,
        inc_ns=lambda l, i: 40_000_000,
        chl_ns=lambda l, i: 40_000_000,
    )
    out_same = tmp_path / "opt-same"
    assert cli.main(["optimize", "--from", str(gen_dir), "--challenger", str(same_file), "--out", str(out_same)]) == 0
    rec_same = json.loads((out_same / "optimize.json").read_text(encoding="utf-8"))
    assert rec_same["summary"]["decision"] == "keep_incumbent"
    assert rec_same["summary"]["reason"] == "identical_source"
    assert rec_same["retest"] is None

    # Tampering selected.py alone must be caught by replay
    (out_same / "selected.py").write_text(chl_src, encoding="utf-8", newline="\n")
    assert cli.main(["optimize", "--replay-archive", str(out_same), "--out", str(tmp_path / "bad-sel")]) == 2

    # 3. --replay-candidate JSON feeds challenger cleanly
    rec_file = tmp_path / "cand_replay.json"
    rec_file.write_text(json.dumps({"version": 1, "task": "rank_customers", "responses": [{"source": chl_src}]}), encoding="utf-8")
    _patch_gen_isolated(
        monkeypatch, plan, incumbent_source=inc_src, challenger_source=chl_src,
        inc_ns=lambda l, i: 40_000_000,
        chl_ns=lambda l, i: 28_000_000,
    )
    out_rep = tmp_path / "opt-replay-cand"
    assert cli.main(["optimize", "--from", str(gen_dir), "--replay-candidate", str(rec_file), "--out", str(out_rep)]) == 0
    rec_rep = json.loads((out_rep / "optimize.json").read_text(encoding="utf-8"))
    assert rec_rep["challenger"]["origin"] == "replay"
    assert rec_rep["summary"]["decision"] == "challenger_wins"

    # 4. Session.measure wire protocol for rank_customers and collapse_runs matches workers
    for t_spec in (spec, CollapseSpec()):
        loads_map, _ = optimize.build_workloads(t_spec)
        cases = loads_map["small_guard"]
        captured = {}

        class DummySession(Session):
            def __init__(self, task):
                self.task = task
            def request(self, req):
                captured["req"] = req
                return {"status": "ok", "rows": [{"kind": "list", "value": list(cases[0].expected), "mutated": False}]}, 12345
            def _check_open(self):
                return None

        ds = DummySession(t_spec.entry)
        assert ds.measure(cases) == 12345
        expected_keys = {"orders", "customers"} if isinstance(t_spec, RankingSpec) else {"events"}
        assert set(captured["req"]["inputs"][0]) == expected_keys
