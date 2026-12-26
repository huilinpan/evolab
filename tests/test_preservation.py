"""Keep synthetic receipt metadata and development evidence strictly separate."""
import json
import pytest

from evolab import cli
from evolab.evaluator import receipts
from evolab.agent.storage import database
from test_calibration import simulate
from test_readiness import draft, slots
from test_search import rig


@pytest.mark.parametrize("noisy", [False, True])
def test_development_lock_from_recovery(monkeypatch, tmp_path, rig, noisy, capsys):
    simulate(monkeypatch, rig)
    rig.noisy = noisy
    root, path = tmp_path/"dev", tmp_path/"seal.json"
    new = ["calibrate", "--offline", "--out", str(root)]
    code = 2 if noisy else 0
    assert cli.main(new+["--seal-development", str(path)]) == 2
    assert not root.exists()
    assert cli.main(new) == code
    review = ["calibrate", "--review", str(root)]
    save = review+["--seal-development", str(path)]
    check = review+["--check-development", str(path)]
    assert cli.main(review+["--seal-development", str(root/"bad")]) == 2
    assert cli.main(save) == code
    body = json.loads(path.read_bytes())
    assert len(body["slots"]) == 3 and not body["confirmation_enabled"] and not body["formal"]
    if noisy:
        assert all(s["selected"] is None and s["stop"] == "noise_stop" for s in body["slots"])
    else:
        assert all(s["source_sha256"] and s["simulated_usage"] for s in body["slots"])
    capsys.readouterr()
    assert cli.main(check) == code
    assert json.loads(capsys.readouterr().out)["slots"] == 3
    assert cli.main(save) == 2
    saved = path.read_bytes()
    body["slots"][0]["selected"] = "n5"
    path.write_text(json.dumps(body))
    assert cli.main(check) == 2
    assert not capsys.readouterr().out
    path.write_bytes(saved)
    with database(root/"history.sqlite3") as db:
        db.execute("UPDATE runs SET archive_sha='modified'")
    assert cli.main(review+["--seal-development", str(tmp_path/"corrupt")]) == 2
    assert not (tmp_path/"corrupt").exists()


def _submission(locked, target, outcome="failed"):
    identity = {k:target[k] for k in ("sequence", "run_id", "selected", "source_sha256")}
    return dict(identity, lock_sha256=locked, outcome=outcome, reason=None if outcome=="passed" else "simulated")


def test_receipts_first_result_and_coverage(tmp_path, draft, slots):
    root = tmp_path/"rehearsal"
    locked = receipts.rehearse(root, draft, slots)
    with pytest.raises(FileExistsError):
        receipts.rehearse(root, draft, slots)
    with pytest.raises(ValueError):
        receipts.verify(root, draft, locked, {})
    expected = {}
    for s in slots:
        if s["selected"] is None:
            continue
        outcome = "unavailable" if s["sequence"] == 4 else "failed"
        expected[f"{s['sequence']:02}.json"] = receipts.record(root, draft, locked, _submission(locked, s, outcome))
    result = receipts.verify(root, draft, locked, expected)
    assert result["planned"] == 54 and result["covered"] == 51 and result["targets"] == 52
    assert result["missing"] == {2:"stopped", 3:"cancelled", 4:"simulated"}
    assert result["outcomes"] == dict(unavailable=1, failed=51)
    replacement = _submission(locked, slots[0], "passed")
    with pytest.raises(FileExistsError):
        receipts.record(root, draft, locked, replacement)
    assert receipts.verify(root, draft, locked, expected) == result
    (root/"01.json").write_text(json.dumps(replacement))
    with pytest.raises(ValueError, match="first submission"):
        receipts.verify(root, draft, locked, expected)


def test_receipts_reject_reselection_and_unlocked_targets(tmp_path, draft, slots):
    root = tmp_path/"rehearsal"
    with pytest.raises(ValueError):
        receipts.rehearse(root, draft, slots[:-1])
    locked = receipts.rehearse(root, draft, slots)
    original = _submission(locked, slots[0])
    for edit in (dict(selected="n0"), dict(sequence=2), dict(sequence=True),
                 dict(run_id="replaced"), dict(source_sha256="0"*64), dict(lock_sha256="1"*64),
                 dict(outcome="unavailable", reason=None), dict(reason=" "), dict(extra="not accepted")):
        with pytest.raises(ValueError):
            receipts.record(root, draft, locked, {**original, **edit})
    assert list(root.iterdir()) == [root/"lock.json"]
    with pytest.raises(ValueError):
        receipts.record(root, dict(draft, started=1), locked, original)
    body = json.loads((root/"lock.json").read_bytes())
    body["slots"][0]["source_sha256"] = "0"*64
    (root/"lock.json").write_text(json.dumps(body))
    with pytest.raises(ValueError):
        receipts.record(root, draft, locked, original)
