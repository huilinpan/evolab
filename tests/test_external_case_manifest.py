"""EV-P33: controller-only inputs. No Docker or local archives required."""
from pathlib import Path

import pytest

from evolab.evidence import read_json
from evolab.interview import manifest

DATA = Path(__file__).resolve().parents[1] / "plans/interview/cpython.json"
HISTORY = {
    "n0": "def unique_strings(words):\n    return sorted(set(words))\n",
    "n1": ("def unique_strings(words):\n    seen=[]\n    for word in words:\n"
           "        if word not in seen: seen.append(word)\n    return seen\n"),
}


def sealed(sample=None):
    return manifest.make(read_json(DATA), HISTORY, sample)


def test_source_windows_keep_repeats_and_use_manual_positions():
    doc = sealed()
    a, b = doc["cases"]
    assert a["words"] == ["107565","106242","106844","107565","107565","95065"]
    assert a["expected"] == [a["words"][i] for i in (0,1,2,5)]
    assert b["words"] == ["109991"]*3 and b["expected"] == ["109991"]
    assert manifest.validate(doc).entry == "unique_strings"


@pytest.mark.parametrize("change", ["int","reordered","lost","extra","id","expected","positions","limit","origin"])
def test_reject_drift_even_if_locally_resealed(change):
    doc = read_json(DATA)
    a,b = doc["windows"]
    words = a["sections"]["Windows"]
    if change == "int":
        words[0] = 107565
    elif change == "reordered":
        words.reverse()
    elif change == "lost":
        a["sections"]["macOS"].clear()
    elif change == "extra":
        doc["windows"].append(b)
    elif change == "id":
        b["id"] = a["id"]
    elif change == "expected":
        a["expected"].reverse()
    elif change == "positions":
        b["positions"] = [True]
    elif change == "limit":
        words.extend(["123"]*257)
    else:
        doc["url"] = "http://invalid"
    with pytest.raises(ValueError):
        manifest.make(doc, HISTORY)


@pytest.mark.parametrize("words", [[1], ["x"*1025], ["x"]*257, ["x"*1000]*17])
def test_extra_sample_uses_existing_spec(words):
    with pytest.raises(ValueError):
        sealed({"words":words, "expected":[]})


def test_sample_is_data_only_and_separate():
    sample = {"words":[" A",""," A"],"expected":[" A",""]}
    doc = sealed(sample)
    assert doc["cases"] == [{"id":"onsite", **sample}]
    assert list(doc["candidates"]) == ["n1"]
    with pytest.raises(ValueError):
        sealed(sample | {"source":"ignored"})


def test_freeze_cannot_clobber_a_prior_manifest(tmp_path):
    out = tmp_path / "freeze"
    pin = manifest.save(out, sealed())
    with pytest.raises(FileExistsError):
        manifest.save(out, sealed())
    assert manifest.load(out, pin) == sealed()
    with pytest.raises(ValueError):
        manifest.load(out, "1"*64)
