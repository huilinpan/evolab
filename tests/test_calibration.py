"""Calibration and cost preparation must not enable a provider or formal work."""
from decimal import Decimal
from itertools import count
import json
from pathlib import Path
import runpy

import pytest

from evolab import benchmark, cli
from evolab.agent import calibration
from evolab.agent.evaluation import Journal
from evolab.agent.model import DemoAdapter
from evolab.agent.storage import database
from test_search import rig

DRAFT = Path(__file__).resolve().parents[1]/"plans/e19"


def simulate(monkeypatch, rig, tasks=("D01",)):
    original = calibration.run
    def scripted(task, strategy, journal):
        assert task == "D01"
        return original(task=task, strategy=strategy, runner=rig, journal=Journal(
            clock=count(0, 100_000_000).__next__, recorder=journal.recorder))
    monkeypatch.setattr(calibration, "run", scripted)
    monkeypatch.setattr(calibration, "DEVELOPMENT", tasks)


def test_offline_capture_replay_and_integrity(tmp_path, rig, monkeypatch, capsys):
    simulate(monkeypatch, rig)
    root = tmp_path/"batch"
    command = ["calibrate","--offline","--out",str(root)]
    assert cli.main(command) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["started_routes"] == summary["conclusive_routes"] == 3
    assert summary["stable_controls"] == 1 and summary["used"]["requests"] == 8
    assert summary["provider_usage"] is summary["estimated_bill"] is None
    assert summary["held"] == 0
    assert summary["used"]["tokens"] == sum(summary["used"][k] for k in ("input_tokens","output_tokens"))
    assert cli.main(command) == 2
    def fail(*args, **kw):
        pytest.fail("unexpected dispatch during calibration review")
    monkeypatch.setattr(benchmark, "exclusive", fail)
    monkeypatch.setattr(DemoAdapter, "complete", fail)
    monkeypatch.setattr(benchmark.DockerRunner, "doctor", fail)
    monkeypatch.setattr(calibration, "run", fail)
    review = ["calibrate","--review",str(root)]
    assert cli.main(review) == 0
    assert json.loads(capsys.readouterr().out) == summary
    assert cli.main(review+["--out",str(root)]) == 2
    output = root/"calibration.json"
    output.write_text(json.dumps(dict(summary, planned_routes=0)), encoding="utf8")
    assert cli.main(review) == 2
    output.write_text(json.dumps(summary), encoding="utf8")
    report = root/summary["tasks"][0]["id"]/"report.md"
    old = report.read_bytes()
    report.write_bytes(old+b"changed")
    assert cli.main(review) == 2
    report.write_bytes(old)
    with database(root/"history.sqlite3") as db:
        db.execute("UPDATE routes SET selected='n99'")
    assert cli.main(review) == 2


def test_noise_is_not_retried(tmp_path, rig, monkeypatch, capsys):
    simulate(monkeypatch, rig)
    rig.noisy = True
    root = tmp_path/"noisy"
    assert cli.main(["calibrate","--offline","--out",str(root)]) == 2
    report = json.loads(capsys.readouterr().out)
    task, = report["tasks"]
    assert task["stop"] == "noise_stop" and task["missing_strategies"] == list("ABC")
    assert not report["stable_controls"] and not report["used"]["requests"]
    assert len(rig.sessions) == 2
    assert cli.main(["calibrate","--review",str(root)]) == 2
    assert json.loads(capsys.readouterr().out) == report


def test_environment_failure_preserves_denominator(tmp_path, rig, monkeypatch, capsys):
    simulate(monkeypatch, rig, ("D01","D02","D03"))
    rig.failed = True
    assert cli.main(["calibrate","--offline","--out",str(tmp_path/"stopped")]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["missing_tasks"] == ["D02","D03"]
    assert result["planned_routes"] == 9 and result["started_routes"] == 1
    assert result["conclusive_routes"] == 0
    assert result["tasks"][0]["missing_strategies"] == ["B","C"]


def test_contract_snapshot(monkeypatch):
    make = runpy.run_path(str(DRAFT/"plan.py"))["plan"]
    plan = make()
    assert "plans/e19/README.md" in plan["code"]["files"]
    for task in plan["tasks"]:
        common = task["constraints"]["common"]
        assert common["input_mutation"] is False and common["integer_input"]["min"] == -(2**31)
        assert common["output"] == dict(type="list",items="strict_int",length="query_count",
                                        order="query_order",overflow="unbounded")
    t = plan["tasks"][4]
    assert t["constraints"]["arguments"]["totals"]["max"] == 512
    read = Path.read_bytes
    def edited(p):
        raw = read(p)
        return raw.replace(b'"max": 512', b'"max": 511') if p == DRAFT/"constraints.json" else raw
    monkeypatch.setattr(Path,"read_bytes",edited)
    again = make()
    assert again["code"]["snapshot_sha256"] != plan["code"]["snapshot_sha256"]
    assert again["tasks"][4]["contract_sha256"] != t["contract_sha256"]
    assert again["tasks"][4]["constraints"]["arguments"]["totals"]["max"] == 511
    assert again["tasks"][:4] == plan["tasks"][:4]


def test_cost_scenarios_never_enable_execution():
    helpers = runpy.run_path(str(DRAFT/"plan.py"))
    plan = helpers["plan"]()
    ceiling = helpers["ceiling"]
    expensive_output = ceiling(plan,"1","3","XXX")
    assert Decimal(expensive_output["ceiling"]) == Decimal("3.708288")
    assert Decimal(ceiling(plan,"3","1","XXX")["ceiling"]) == Decimal("6.48")
    assert Decimal(ceiling(plan,"0","0","XXX")["ceiling"]) == 0
    assert plan["prices"] is plan["scenario"] is plan["estimated_bill"] is None
    assert not any(plan[f] for f in ("paid_enabled","execution_enabled","frozen","started","confirmation_started"))
    for rate in ("NaN","Infinity","-2","1e100","0.0000000000001"):
        with pytest.raises(ValueError):
            ceiling(plan, rate,"1","XXX")
    with pytest.raises(ValueError):
        ceiling(plan,"1","2","???")
