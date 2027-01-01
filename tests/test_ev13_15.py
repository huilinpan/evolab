"""EV-13, EV-14, EV-15: cross-task experience cards, multi-agent comparison, and CI regression gate.

All experiments run deterministically offline without paid API calls or host execution of
untrusted candidate code.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from evolab import cli
from evolab.agent import memory
from evolab.agent.model import Request, encode
from evolab.contracts import digest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORDERS_SAMPLE = REPO_ROOT / "plans" / "repo-sample"


# ---------- EV-13: Cross-Task Experience Cards & Anti-Leakage ----------

def _sample_request(task="D02", remaining_tokens=8000):
    return Request(
        model="offline-ablation",
        strategy="C",
        turn=1,
        context={
            "task": task,
            "best_id": "n0",
            "legal_parents": ["n0"],
            "remaining": {"requests": 4, "tokens": remaining_tokens},
        },
        max_output_tokens=512,
    )


def test_ev13_cross_task_cards_anti_leakage_byte_cap_and_ablation(tmp_path):
    from evolab.agent import experience

    cards = experience.default_training_cards()
    assert len(cards) >= 4

    # 1. Anti-leakage: target D02 (family=aggregation_lookup) MUST block same-task D02,
    #    same-family rank_customers/orders, and any non-train split cards!
    mixed_cards = list(cards) + [
        {
            "id": "leak-same-task",
            "source_task": "D02",
            "source_family": "aggregation_lookup",
            "split": "train",
            "pattern": "leaked same task",
            "pitfall": "should never enter",
            "trigger_signals": ["wrong_answer"],
            "applicability": "all",
        },
        {
            "id": "leak-same-family",
            "source_task": "rank_customers",
            "source_family": "aggregation_lookup",
            "split": "train",
            "pattern": "leaked same family",
            "pitfall": "should never enter",
            "trigger_signals": ["wrong_answer"],
            "applicability": "all",
        },
        {
            "id": "leak-eval-split",
            "source_task": "D01",
            "source_family": "sliding_window",
            "split": "holdout",
            "pattern": "leaked holdout split",
            "pitfall": "should never enter",
            "trigger_signals": ["wrong_answer"],
            "applicability": "all",
        },
    ]
    req = _sample_request(task="D02")
    enriched, audit = experience.attach_cards(req, [], mixed_cards, target_task="D02", enabled=True)
    assert "leak-same-task" in audit["blocked_same_task"]
    assert "leak-same-family" in audit["blocked_same_family"]
    assert "leak-eval-split" in audit["blocked_non_train"]
    assert audit["leakage_verified"] is True
    assert audit["attached_ids"] and all(
        cid not in {"leak-same-task", "leak-same-family", "leak-eval-split"} for cid in audit["attached_ids"]
    )
    # Respects existing memory.MAX_BYTES = 2048 ceiling strictly!
    mem_bytes = len(encode(enriched.context["memory"]).encode("utf-8"))
    assert mem_bytes <= memory.MAX_BYTES

    # 2. No-memory control attaches zero cross-task cards
    ctrl_req, ctrl_audit = experience.attach_cards(req, [], mixed_cards, target_task="D02", enabled=False)
    assert ctrl_audit["attached_ids"] == []
    assert "cross_task_cards" not in ctrl_req.context.get("memory", {})

    # 3. Tight remaining token budget drops cards rather than exceeding token bound
    tight = _sample_request(task="D02", remaining_tokens=req.input_bound + req.max_output_tokens)
    _, tight_audit = experience.attach_cards(tight, [], cards, target_task="D02", enabled=True)
    assert tight_audit["attached_ids"] == []

    # 4. CLI experiment compares no_memory vs route_memory_only vs cross_task_cards,
    #    explicitly tracking misleading-card regressions and verifying tamper-evident replay
    out_exp = tmp_path / "ev13-exp"
    assert cli.main(["memory-exp", "--out", str(out_exp)]) == 0
    assert {p.name for p in out_exp.iterdir()} == {"experiment.json", "checksum.txt", "report.md"}
    exp = json.loads((out_exp / "experiment.json").read_text(encoding="utf-8"))
    assert exp["schema"] == "evolab-memory-exp-v1"
    assert set(exp["arms"]) == {"no_memory", "route_memory_only", "cross_task_cards"}
    assert exp["leakage_audit"]["leakage_verified"] is True
    assert exp["leakage_audit"]["max_memory_bytes_observed"] <= memory.MAX_BYTES
    # Misleading-card regression is honestly tracked (not hidden)
    assert len(exp["misleading_card_regressions"]) >= 1
    assert "误导" in (out_exp / "report.md").read_text(encoding="utf-8")

    out_rep = tmp_path / "ev13-replay"
    assert cli.main(["memory-exp", "--replay", str(out_exp), "--out", str(out_rep)]) == 0

    tampered = deepcopy(exp)
    tampered["misleading_card_regressions"] = []
    t_dir = tmp_path / "ev13-tamp"
    t_dir.mkdir()
    (t_dir / "experiment.json").write_text(json.dumps(tampered), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(tampered) + "\n", encoding="ascii")
    assert cli.main(["memory-exp", "--replay", str(t_dir), "--out", str(tmp_path / "ev13-tamp-out")]) == 2


# ---------- EV-14: Single-Role vs Same-Prompt Parallel vs Role-Split ----------

def test_ev14_shared_budget_deterministic_merge_late_reply_and_comparison(tmp_path):
    from evolab.agent import multiagent

    # 1. SharedBudget: reserve before dispatch, zero overspend, uncertain usage retained, late replies dropped
    budget = multiagent.SharedBudget(max_requests=6, max_tokens=6000)
    for i in range(6):
        assert budget.reserve(f"slot-{i}", est_tokens=900) is True
    # 7th request MUST fail reservation (zero overspend!)
    assert budget.reserve("slot-overflow", est_tokens=900) is False
    assert "slot-overflow" in [u["slot_id"] for u in budget.not_started_units]

    # Uncertain usage (actual_tokens=None) retains reserved 900 tokens (never refunded!)
    before_used = budget.used_tokens
    budget.settle("slot-0", actual_tokens=None)
    assert budget.used_tokens == before_used

    # 2. Shuffling parallel reply arrival order produces IDENTICAL version tree & digest,
    #    and late-arriving reply after timeout NEVER adds a second node!
    replies_ab = [
        {"round": 1, "slot_order": 0, "slot_id": "r1-a", "parent_id": "n0", "source": "def f(a, b): return [1]", "timed_out": False, "late": False, "outcome": "qualified_local", "G": 1.4, "worst": 1.1},
        {"round": 1, "slot_order": 1, "slot_id": "r1-b", "parent_id": "n0", "source": "def f(a, b): return [2]", "timed_out": False, "late": False, "outcome": "keep_baseline", "G": 1.02, "worst": 0.98},
        {"round": 1, "slot_order": 1, "slot_id": "r1-b-late", "parent_id": "n0", "source": "def f(a, b): return [3]", "timed_out": False, "late": True, "outcome": "qualified_local", "G": 9.9, "worst": 9.9},
    ]
    replies_ba = [replies_ab[1], replies_ab[2], replies_ab[0]]
    tree_ab, meta_ab = multiagent.merge_round_replies(replies_ab)
    tree_ba, meta_ba = multiagent.merge_round_replies(replies_ba)
    assert digest(tree_ab) == digest(tree_ba)
    assert len(tree_ab) == 2  # late reply dropped, never produces a 3rd node!
    assert meta_ab["late_replies_dropped"] == 1

    # 3. Full 3-arm comparison CLI: single_role vs same_prompt_parallel vs role_split
    out_ma = tmp_path / "ev14-ma"
    assert cli.main(["multiagent", "--out", str(out_ma)]) == 0
    assert {p.name for p in out_ma.iterdir()} == {"study.json", "comparison.csv", "checksum.txt", "report.md"}
    study = json.loads((out_ma / "study.json").read_text(encoding="utf-8"))
    assert study["schema"] == "evolab-multiagent-study-v1"
    assert set(study["arms"]) == {"single_role", "same_prompt_parallel", "role_split"}
    assert study["invariants"]["budget_overspend_count"] == 0
    assert study["invariants"]["order_permutation_invariant"] is True
    assert study["invariants"]["retest_exclusive_verified"] is True
    assert study["invariants"]["late_reply_nodes_created"] == 0
    for arm_name, arm in study["arms"].items():
        assert arm["requests_used"] <= 6
        assert "first_round_pass_rate" in arm
        assert "repair_success_rate" in arm
        assert "false_reject_count" in arm
        assert "duplicate_source_count" in arm
        assert "worst_load_ratio" in arm
        assert "not_started_units" in arm

    # Offline --replay passes and catches tampering
    out_ma_rep = tmp_path / "ev14-ma-rep"
    assert cli.main(["multiagent", "--replay", str(out_ma), "--out", str(out_ma_rep)]) == 0
    bad_ma = deepcopy(study)
    bad_ma["arms"]["role_split"]["false_reject_count"] = 0
    bad_ma["arms"]["role_split"]["first_round_pass_rate"] = 1.0
    t_dir = tmp_path / "ev14-tamp"
    t_dir.mkdir()
    (t_dir / "study.json").write_text(json.dumps(bad_ma), encoding="utf-8")
    (t_dir / "checksum.txt").write_text(digest(bad_ma) + "\n", encoding="ascii")
    assert cli.main(["multiagent", "--replay", str(t_dir), "--out", str(tmp_path / "ev14-tamp-out")]) == 2


# ---------- EV-15: CI Regression Gate & Second Pinned Project (roman-5.1) ----------

def _make_ci_perf_evidence(project: str, *, mode: str) -> dict:
    from evolab.evaluator.paired import HEAD_TO_HEAD_PROTOCOL, head_to_head_order

    loads = ["function", "report", "sparse_queries", "repeated_queries"]
    cal_raw = []
    ret_raw = []
    for load in loads:
        for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["calibration"]):
            inc_ns = (80_000_000 if p % 2 == 0 else 25_000_000) if mode == "cal_noise" else 40_000_000
            cal_raw.append({
                "load": load, "pair": p, "order": head_to_head_order(p),
                "incumbent_ns": inc_ns, "challenger_ns": 40_000_000,
            })
    if mode != "cal_noise":
        for load in loads:
            for p in range(HEAD_TO_HEAD_PROTOCOL["pairs"]["retest"]):
                inc_ns = 50_000_000
                if mode == "pass":
                    chl_ns = 49_000_000
                elif mode == "retest_noise":
                    chl_ns = 25_000_000 if p % 2 == 0 else 95_000_000
                elif mode == "regression":
                    chl_ns = 75_000_000 if load in ("report", "function") else 50_000_000
                else:
                    raise ValueError(mode)
                ret_raw.append({
                    "load": load, "pair": p, "order": head_to_head_order(p),
                    "incumbent_ns": inc_ns, "challenger_ns": chl_ns,
                })
    return {
        "schema": "evolab-ci-perf-evidence-v1",
        "project": project,
        "baseline_ref": "base-sha-0001",
        "suspect_change": "cand-sha-0002",
        "exclusive_host": True,
        "loads": loads,
        "calibration_raw": cal_raw,
        "retest_raw": ret_raw if mode != "cal_noise" else None,
    }


def test_ev15_ordinary_ci_second_project_and_noise_safe_regression_gate(tmp_path):
    # 1. Ordinary CI check verifies orders + roman-5.1 contracts (never claims perf timing!)
    out_ci = tmp_path / "ci-ordinary"
    assert cli.main(["ci-gate", "check", "--orders", str(ORDERS_SAMPLE), "--out", str(out_ci)]) == 0
    ci_rec = json.loads((out_ci / "ci_check.json").read_text(encoding="utf-8"))
    assert ci_rec["schema"] == "evolab-ci-check-v1"
    assert ci_rec["stage"] == "ordinary_ci"
    assert ci_rec["formal_timing_executed"] is False
    assert ci_rec["projects"]["orders"]["verified"] is True
    assert ci_rec["projects"]["roman-5.1"]["oracle_verified"] is True
    assert ci_rec["projects"]["roman-5.1"]["rule_patch_verified"] is True

    # 2. Exclusive perf-check on roman-5.1: calibration noise NEVER triggers false regression!
    for noise_mode, exp_reason in (
        ("cal_noise", "calibration_noise_exceeded"),
        ("retest_noise", "retest_noise_exceeded"),
    ):
        nf = tmp_path / f"perf-{noise_mode}.json"
        nf.write_text(json.dumps(_make_ci_perf_evidence("roman-5.1", mode=noise_mode)), encoding="utf-8")
        out_n = tmp_path / f"ci-{noise_mode}"
        assert cli.main(["ci-gate", "perf-check", "--evidence", str(nf), "--out", str(out_n)]) == 2
        rec_n = json.loads((out_n / "perf_gate.json").read_text(encoding="utf-8"))
        assert rec_n["status"] == "inconclusive_noise"
        assert rec_n["regression_detected"] is False
        assert rec_n["reason"] == exp_reason

    # 3. True regression on roman-5.1 -> regression_confirmed, preserves first_suspect_change & exits 1
    rf = tmp_path / "perf-reg.json"
    rf.write_text(json.dumps(_make_ci_perf_evidence("roman-5.1", mode="regression")), encoding="utf-8")
    out_r = tmp_path / "ci-reg"
    assert cli.main(["ci-gate", "perf-check", "--evidence", str(rf), "--out", str(out_r)]) == 1
    rec_r = json.loads((out_r / "perf_gate.json").read_text(encoding="utf-8"))
    assert rec_r["status"] == "regression_confirmed"
    assert rec_r["regression_detected"] is True
    assert rec_r["first_suspect_change"]["suspect_change"] == "cand-sha-0002"
    assert rec_r["first_suspect_change"]["baseline_ref"] == "base-sha-0001"
    assert "report" in rec_r["regressed_loads"]

    # 4. Stable non-regressed run -> pass (exit 0), replay verified & rejects tampering
    pf = tmp_path / "perf-pass.json"
    pf.write_text(json.dumps(_make_ci_perf_evidence("roman-5.1", mode="pass")), encoding="utf-8")
    out_p = tmp_path / "ci-pass"
    assert cli.main(["ci-gate", "perf-check", "--evidence", str(pf), "--out", str(out_p)]) == 0
    assert cli.main(["ci-gate", "perf-check", "--replay", str(out_p), "--out", str(tmp_path / "ci-pass-rep")]) == 0

    # Non-exclusive shared CI runner evidence MUST be refused for performance decisions!
    bad_shared = _make_ci_perf_evidence("roman-5.1", mode="pass")
    bad_shared["exclusive_host"] = False
    sf = tmp_path / "perf-shared.json"
    sf.write_text(json.dumps(bad_shared), encoding="utf-8")
    assert cli.main(["ci-gate", "perf-check", "--evidence", str(sf), "--out", str(tmp_path / "ci-shared")]) == 2

    # 5. GitHub Actions workflow template exists and uses ordinary CI only
    wf = REPO_ROOT / ".github" / "workflows" / "evolab-ci.yml"
    assert wf.is_file()
    wf_text = wf.read_text(encoding="utf-8")
    assert "ci-gate check" in wf_text and 'not docker' in wf_text


@pytest.mark.parametrize("estimate", [-1, 0, True, 1.5])
def test_reject_bad_reservations(estimate):
    from evolab.agent.multiagent import SharedBudget
    with pytest.raises(ValueError):
        SharedBudget().reserve("a", est_tokens=estimate)


def test_settlement_retry_and_overrun_block():
    from evolab.agent.multiagent import SharedBudget
    budget = SharedBudget(max_tokens=50)
    assert budget.reserve("a", est_tokens=10)
    with pytest.raises(ValueError):
        budget.settle("a", actual_tokens=-1)
    budget.settle("a", actual_tokens=20)
    assert budget.used_tokens == 20
    assert not budget.reserve("b", est_tokens=1)


def test_duplicate_slot_conflicts():
    from evolab.agent.multiagent import merge_round_replies
    row = dict(slot_id="a", round=1, slot_order=1, parent_id="n0", source="x", outcome="fail")
    with pytest.raises(ValueError):
        merge_round_replies([row, dict(row, source="y")])


def test_relabelled_card_is_not_training_evidence():
    from evolab.agent import experience
    card = dict(experience.default_training_cards()[0], source_task="orders")
    _, audit = experience.attach_cards(_sample_request(), [], [card], target_task="D02")
    assert not audit["attached_ids"]


def test_arbitrary_json_is_not_a_ci_report(tmp_path):
    from evolab import ci_gate
    (tmp_path / "study.json").write_text("{}")
    (tmp_path / "checksum.txt").write_text(digest({}))
    result = ci_gate.run_ordinary_ci_check(ORDERS_SAMPLE, check_reports=[tmp_path])
    assert result["status"] == "failed"


def test_critic_transport_errors_are_not_detections(monkeypatch):
    from evolab.agent import critic_study
    from types import SimpleNamespace
    monkeypatch.setattr(critic_study.DockerRunner, "doctor", lambda self: {"status": "ready"})
    monkeypatch.setattr(critic_study.DockerRunner, "execute", lambda *a: SimpleNamespace(
        status="timeout", stderr="", cleanup_verified=True))
    rec = critic_study.run_live_experiment()
    assert rec["status"] == "runner_unavailable" and rec["summary"] is None



def test_replay_cannot_choose_its_own_ci_threshold(tmp_path):
    from evolab import ci_gate
    rec = ci_gate.evaluate_perf_gate(_make_ci_perf_evidence("roman-5.1", mode="pass"))
    rec["protocol"]["regression_per_load_max"] = 0.1
    (tmp_path / "perf_gate.json").write_text(json.dumps(rec))
    (tmp_path / "checksum.txt").write_text(digest(rec))
    with pytest.raises(ValueError):
        ci_gate.replay_perf_gate(tmp_path)


def test_no_card_arm_strips_inherited_cards():
    from evolab.agent import experience
    request = _sample_request()
    ctx = dict(request.context, memory={"cross_task_cards": ["unverified"]})
    control, audit = experience.attach_cards(request.model_copy(update={"context": ctx}), [], [],
                                              target_task="D02", enabled=False)
    assert audit["attached_ids"] == []
    assert not control.context.get("memory", {}).get("cross_task_cards")


def test_concurrent_reservations_never_exceed_ceiling():
    from concurrent.futures import ThreadPoolExecutor
    from evolab.agent.multiagent import SharedBudget
    budget = SharedBudget(max_requests=10, max_tokens=31)
    with ThreadPoolExecutor(max_workers=8) as pool:
        granted = list(pool.map(lambda i: budget.reserve(str(i), est_tokens=5), range(100)))
    assert sum(granted) == budget.reserved_requests == 6
    assert budget.used_tokens == 30 and len(budget.not_started_units) == 94
