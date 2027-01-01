"""EV-16 offline policy trials, frozen inputs and single-use confirmation."""
from hashlib import sha256
import json
from pathlib import Path

import pytest

from evolab import cli
from evolab.agent import policy_study as study
from evolab.contracts import digest
from evolab.evidence import read_json


def steps(tokens, late=False):
    result = [dict(seq=i, outcome="wrong_answer", tokens=tokens, node=None, parent=None,
                   best="n0", prior_best="n0") for i in range(1, 7)]
    if late:
        result[-1].update(node="n1", parent="n0", best="n1", g=2.0, outcome="qualified_local")
    return result


def setup(tmp_path, *, late=False, task="collapse_runs", validation_loss=False):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"runs": {"D01-1B": steps(1), "D02-1B": steps(2, validation_loss),
                                             "D03-1B": steps(3)}}))
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(dict(schema="evolab-sealed-routes-v1", origin="synthetic_fixture",
                                      task=task, runs={"H01-1B": steps(4, late)})))
    out = tmp_path / "experiment"
    args = ["policy-study", "--snapshot", str(snapshot)]
    assert cli.main(args + ["--out", str(out), "--seal-sha256", sha256(sealed.read_bytes()).hexdigest()]) == 0
    return args, out, sealed


def test_historical_policy_controls_and_read_proof(tmp_path):
    snapshot = Path(__file__).resolve().parents[1] / "docs/index.html"
    rec = study.freeze(snapshot)
    assert rec["scope"] == "offline_prototype" and not rec["auto_apply"]
    assert set(rec["arms"]) == {"initial", "fixed", "feedback", "disconnected"}
    assert rec["route_counts"] == {"D01": 3, "D02": 9, "D03": 9}
    assert rec["not_started"] == 6
    feedback = rec["arms"]["feedback"]["lineage"]
    assert feedback[1]["reads"] and feedback[1]["parent"] == feedback[0]["id"]
    assert not any(x["reads"] for x in rec["arms"]["disconnected"]["lineage"])
    assert rec["selected"] == "full" and rec["rollback"]
    assert rec["arms"]["feedback"]["validation"]["regressions"]


@pytest.mark.parametrize("late", [False, True])
def test_confirm_once_replay_and_rollback(tmp_path, late):
    args, out, sealed = setup(tmp_path, late=late)
    rec = read_json(out / "study.json")
    assert rec["selected"] != "full"
    cmd = args + ["--confirm", str(out), "--sealed", str(sealed)]
    assert cli.main(cmd) == 0
    result = read_json(out / "confirmation.json")
    assert result["rollback"] is late and not result["auto_apply"]
    assert result["active"] == "full" and result["origin"] == "synthetic_fixture"
    assert cli.main(cmd) == 2
    assert cli.main(args + ["--replay", str(out)]) == 0
    result["active"] = "stale_2"
    (out / "confirmation.json").write_text(json.dumps(result))
    assert cli.main(args + ["--replay", str(out)]) == 2


def test_no_confirmation_on_validation_regression_or_family_overlap(tmp_path):
    args, out, sealed = setup(tmp_path, validation_loss=True)
    assert cli.main(args + ["--confirm", str(out), "--sealed", str(sealed)]) == 2
    assert not (out / "opened.json").exists()
    other = tmp_path / "second"
    other.mkdir()
    args, out, sealed = setup(other, task="rank_customers")
    assert cli.main(args + ["--confirm", str(out), "--sealed", str(sealed)]) == 2
    assert not (out / "confirmation.json").exists()


def test_resigned_lineage_and_unpinned_input_rejected(tmp_path):
    args, out, sealed = setup(tmp_path)
    sealed.write_bytes(sealed.read_bytes() + b" ")
    assert cli.main(args + ["--confirm", str(out), "--sealed", str(sealed)]) == 2
    assert not (out / "confirmation.json").exists()
    rec = read_json(out / "study.json")
    rec["arms"]["feedback"]["lineage"][1]["reads"] = []
    (out / "study.json").write_text(json.dumps(rec))
    (out / "checksum.txt").write_text(digest(rec))
    assert cli.main(args + ["--replay", str(out)]) == 2


def test_no_validation_leak_into_training(tmp_path):
    args, out, _ = setup(tmp_path)
    orig = read_json(out / "study.json")
    snapshot = Path(args[-1])
    data = read_json(snapshot)
    data["runs"]["D02-1B"] = steps(2, late=True)
    snapshot.write_text(json.dumps(data))
    modified = study.freeze(snapshot)
    assert orig["arms"]["feedback"]["lineage"] == modified["arms"]["feedback"]["lineage"]
    assert modified["rollback"]
    del data["runs"]["D02-1B"]
    snapshot.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        study.freeze(snapshot)
