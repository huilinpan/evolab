"""EV-11 & EV-12: Frozen independent buggy candidate set and Property-Testing vs Critic experiment.

No candidate source is ever executed on the host; live execution runs strictly via DockerRunner
(mocked in non-docker tests) and offline study verifies controller-owned oracle consistency.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from evolab import cli
from evolab.agent.model import source_ast
from evolab.benchmarks import d01, tasks
from evolab.contracts import Candidate, ExecutionResult, digest


# ---------- EV-11: Frozen Independent Buggy Candidate Set ----------

def test_ev11_frozen_buggy_set_metadata_ast_and_independent_oracles():
    from evolab.benchmarks import buggy_set

    bundle = buggy_set.load_buggy_set()
    assert bundle["schema"] == "evolab-buggy-set-v1"
    assert bundle["version"] == "1.0.0"
    assert len(bundle["candidates"]) == 18

    buggy = [c for c in bundle["candidates"] if c["is_buggy"]]
    controls = [c for c in bundle["candidates"] if not c["is_buggy"]]
    assert len(buggy) == 12
    assert len(controls) == 6
    assert {c["task"] for c in buggy} == {"D01", "D02", "D03"}

    # Every entry has required fields, passes strict AST contract, and matches independent oracle on witness
    covered_basic = sum(1 for c in buggy if c["basic_tests_covered"])
    uncovered_basic = sum(1 for c in buggy if not c["basic_tests_covered"])
    assert covered_basic == 6 and uncovered_basic == 6

    for item in bundle["candidates"]:
        assert item["mechanism"] and item["affected_behavior"]
        assert item["reference_source"] == tasks.TASKS[item["task"]].baseline
        assert item["candidate_sha256"] == Candidate(id=item["id"], source=item["candidate_source"]).sha256
        assert type(item["basic_tests_covered"]) is bool
        # Must parse under task AST rules without executing on host
        source_ast(item["candidate_source"], item["task"])
        if item["is_buggy"]:
            w = item["witness"]
            assert w is not None and w["expected"] == buggy_set.oracle_answer(item["task"], w["inputs"])
            assert w["buggy_expected_behavior"] != w["expected"]

    # Frozen catalog digest is deterministic
    assert buggy_set.catalog_sha256() == bundle["catalog_sha256"]


# ---------- EV-12: Property Testing vs Critic Incremental Experiment ----------

def _make_mock_critic_docker(monkeypatch, *, doctor_ready: bool = True):
    from evolab.benchmarks import buggy_set
    from evolab.runner import docker

    by_sha = {c["candidate_sha256"]: c for c in buggy_set.load_buggy_set()["candidates"]}
    calls = {"n": 0}

    def fake_doctor(self):
        if not doctor_ready:
            return {"status": "runner_unavailable", "error": "docker blocked"}
        self.ready = True
        return {"status": "ready"}

    def fake_execute(self, candidate, cases):
        calls["n"] += 1
        meta = by_sha[candidate.sha256]
        stage = meta["expected_first_failure_stage"]
        suite_tag = cases[0].id.split("-")[0] if cases else ""
        # Determine whether this suite catches this candidate (strictly matching mathematical bug mechanism)
        caught = False
        if meta["is_buggy"]:
            if stage == "basic":
                caught = True
            elif stage == "property" and suite_tag in ("prop", "critic"):
                caught = True
            elif stage == "critic" and suite_tag == "critic":
                caught = True

        rows = []
        for idx, case in enumerate(cases):
            val = list(case.expected)
            if caught and idx == 0:
                val = [v + 1 for v in val] if val else [999]
            rows.append({"kind": "list", "value": val, "mutated": False})
        return ExecutionResult(
            status="ok",
            stdout=json.dumps({"status": "ok", "rows": rows}),
            returncode=0,
            container=f"critic-sim-{calls['n']}",
            cleanup_verified=True,
        )

    monkeypatch.setattr(docker.DockerRunner, "doctor", fake_doctor)
    monkeypatch.setattr(docker.DockerRunner, "execute", fake_execute)
    return calls


def test_ev12_property_vs_critic_incremental_budget_negative_conclusion_and_replay(tmp_path, monkeypatch):
    from evolab.agent import critic_study

    # 1. Probe generator produces ONLY restricted inputs (controller computes independent expected!)
    probes = critic_study.build_suites()
    for task in ("D01", "D02", "D03"):
        # Equal case count between property suite and critic suite for fair comparison
        assert len(probes[task]["property"]) == len(probes[task]["critic"])
        for suite_name in ("basic", "property", "critic"):
            for case in probes[task][suite_name]:
                if task == "D01":
                    assert list(case.expected) == d01.reference(case.events, case.window)
                else:
                    assert case.expected == tasks.reference(case)

    # 2. Live isolated experiment (mocked Docker): basic=6/12, +property=+3 (9/12), +critic=+3 (12/12), 0/6 FP
    _make_mock_critic_docker(monkeypatch, doctor_ready=True)
    out_live = tmp_path / "critic-live"
    assert cli.main(["critic", "experiment", "--live", "--out", str(out_live)]) == 0
    assert {p.name for p in out_live.iterdir()} == {"study.json", "matrix.csv", "checksum.txt", "report.md"}
    study = json.loads((out_live / "study.json").read_text(encoding="utf-8"))
    assert study["schema"] == "evolab-critic-study-v1"
    assert study["summary"]["basic_caught"] == 6
    assert study["summary"]["property_incremental"] == 3
    assert study["summary"]["critic_incremental_over_property"] == 3
    assert study["summary"]["total_caught"] == 12
    assert study["summary"]["false_positives"] == {"basic": 0, "property": 0, "critic": 0}
    assert study["summary"]["reproducibility_rate"] == 1.0
    assert study["summary"]["incremental_conclusion"] == "positive_incremental_gain"

    # Budget experiment: 6 proposals vs (5 proposals + 1 critic review)
    bud = study["budget_comparison"]
    assert bud["six_proposals"]["total_budget"] == 6
    assert bud["five_plus_one_critic"]["total_budget"] == 6
    assert bud["five_plus_one_critic"]["proposal_slots"] == 5
    assert bud["five_plus_one_critic"]["critic_slots"] == 1
    assert bud["six_proposals"]["model_tokens"] == 0  # deterministic offline script, never fabricated

    # Verify offline replay passes & detects tampering
    out_rep = tmp_path / "critic-replay"
    assert cli.main(["critic", "experiment", "--replay", str(out_live), "--out", str(out_rep)]) == 0
    assert (out_rep / "report.md").read_text(encoding="utf-8") == (out_live / "report.md").read_text(encoding="utf-8")

    tampered = deepcopy(study)
    tampered["summary"]["critic_incremental_over_property"] = 99
    t_dir = tmp_path / "critic-tampered"
    t_dir.mkdir()
    (t_dir / "study.json").write_text(json.dumps(tampered), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    assert cli.main(["critic", "experiment", "--replay", str(t_dir), "--out", str(tmp_path / "critic-tamp-out")]) == 2

    # 3. Negative conclusion check: when Critic catches 0 new bugs over Property tests, report explicit negative verdict!
    no_gain_obs = deepcopy(study["observations"])
    for row in no_gain_obs:
        if row["expected_first_failure_stage"] == "critic":
            row["critic_caught"] = False
            row["critic_reproduced"] = False
    obs_file = tmp_path / "no-gain-obs.json"
    obs_file.write_text(json.dumps({
        "schema": "evolab-critic-observations-v1",
        "catalog_sha256": study["catalog_sha256"],
        "suite_sha256": study["suite_sha256"],
        "origin": "offline_observation",
        "observations": no_gain_obs,
    }), encoding="utf-8")
    out_neg = tmp_path / "critic-neg"
    assert cli.main(["critic", "experiment", "--observations", str(obs_file), "--out", str(out_neg)]) == 0
    neg = json.loads((out_neg / "study.json").read_text(encoding="utf-8"))
    assert neg["summary"]["critic_incremental_over_property"] == 0
    assert neg["summary"]["incremental_conclusion"] == "no_incremental_gain"
    assert "负结论" in (out_neg / "report.md").read_text(encoding="utf-8")

    # 4. Docker unavailable on --live -> stops cleanly with inconclusive / runner_unavailable, zero host exec
    calls_down = _make_mock_critic_docker(monkeypatch, doctor_ready=False)
    out_down = tmp_path / "critic-down"
    assert cli.main(["critic", "experiment", "--live", "--out", str(out_down)]) == 2
    down = json.loads((out_down / "study.json").read_text(encoding="utf-8"))
    assert down["status"] == "runner_unavailable"
    assert down["host_fallback_executed"] is False
    assert calls_down["n"] == 0


def test_ev11_catalog_cli_and_ev12_false_positive_and_corrupt_observations(tmp_path):
    from evolab.agent import critic_study
    from evolab.benchmarks import buggy_set

    # 1. `evolab critic catalog --out` exports complete frozen catalog and refuses overwrite
    cat_file = tmp_path / "catalog.json"
    assert cli.main(["critic", "catalog", "--out", str(cat_file)]) == 0
    cat = json.loads(cat_file.read_text(encoding="utf-8"))
    assert cat["counts"]["buggy"] == 12 and cat["counts"]["correct_controls"] == 6
    assert cli.main(["critic", "catalog", "--out", str(cat_file)]) == 2

    # 2. If Critic has ANY false positive on a correct control candidate -> no_incremental_gain!
    suites = critic_study.build_suites()
    obs = []
    for item in cat["candidates"]:
        stage = item["expected_first_failure_stage"]
        is_fp = item["id"] == "D01-ok-01-baseline"
        obs.append({
            "id": item["id"],
            "basic_caught": stage == "basic",
            "basic_reproduced": stage == "basic",
            "property_caught": stage in ("basic", "property"),
            "property_reproduced": stage in ("basic", "property"),
            "critic_caught": item["is_buggy"] or is_fp,
            "critic_reproduced": item["is_buggy"] or is_fp,
        })
    fp_file = tmp_path / "fp-obs.json"
    fp_file.write_text(json.dumps({
        "schema": "evolab-critic-observations-v1",
        "catalog_sha256": buggy_set.catalog_sha256(),
        "suite_sha256": critic_study.suites_sha256(suites),
        "origin": "offline_observation",
        "observations": obs,
    }), encoding="utf-8")
    out_fp = tmp_path / "critic-fp"
    assert cli.main(["critic", "experiment", "--observations", str(fp_file), "--out", str(out_fp)]) == 0
    fp_study = json.loads((out_fp / "study.json").read_text(encoding="utf-8"))
    assert fp_study["summary"]["false_positives"]["critic"] == 1
    assert fp_study["summary"]["incremental_conclusion"] == "no_incremental_gain"

    # 3. Corrupt observation bundle (mismatched catalog hash) rejected with exit code 2
    bad_file = tmp_path / "bad-obs.json"
    bad_file.write_text(json.dumps({
        "schema": "evolab-critic-observations-v1",
        "catalog_sha256": "0" * 64,
        "suite_sha256": critic_study.suites_sha256(suites),
        "observations": obs,
    }), encoding="utf-8")
    assert cli.main(["critic", "experiment", "--observations", str(bad_file), "--out", str(tmp_path / "bad-out")]) == 2

