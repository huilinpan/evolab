"""Route-local E12 memory, tested with synthetic observations only."""
import json
from copy import deepcopy

import pytest

from evolab.agent.archive import render, replay, save
from evolab.agent.memory import MAX_BYTES, enrich
from evolab.agent.model import FIRST, REPAIR, REVISION, Request, RecordedAdapter, encode
from evolab.contracts import digest
from test_branch import choice, END
from test_search import rig, Script, proposal


def test_bc_isolation_and_visible_experience(rig):
    x = rig.run(strategy="BC")
    b, c = x["result"]["runs"]
    assert x["schema"] == 2 and x["config"]["memory"] is True
    assert b["limits"] == c["limits"]
    assert len(b["experience"]) == 2 and len(c["experience"]) == 3
    for s in (b,c):
        assert s["steps"][0]["retrieval"]["hits"] == []
        assert "memory" not in s["steps"][0]["request"]["context"]
        assert s["experience"][0]["example"] == "repeated_user"
        assert s["experience"][0]["evidence"]["timing"] is None
        for i, entry in enumerate(s["experience"]):
            node = s["nodes"][i+1]
            assert entry["evidence"]["gate"] == node["gate"]["event"]
            assert entry["evidence"]["model"] == s["steps"][i]["model_event"]
            assert entry["outcome"] == node["feedback"]["status"]
        for step in s["steps"][1:]:
            ctx = step["request"]["context"]
            mem = ctx["memory"]
            assert mem["suggestion"]["parent"] in ctx["legal_parents"]
            assert step["retrieval"]["hits"] == [e["id"] for e in mem["recent"] + mem["related"]]
            assert all(k not in str(mem) for k in ("source", "seed-", "stderr", "container", "warmups"))
    assert b["experience"][0]["evidence"] != c["experience"][0]["evidence"]
    assert b["steps"][1]["retrieval"]["suggestion"]["parent"] == "n1"
    assert c["steps"][1]["retrieval"]["suggestion"]["parent"] == "n0"
    assert c["steps"][2]["retrieval"]["suggestion"]["parent"] == "n1"
    assert c["steps"][2]["action"]["parent_id"] == "n1"
    assert c["steps"][3]["retrieval"]["suggestion"]["parent"] != "n1"


def test_off_preserves_base_contract_and_evidence(rig):
    x = rig.run(strategy="BC", memory_enabled=False)
    assert x["config"]["memory"] is False
    for s in x["result"]["runs"]:
        assert s["experience"]
        assert all("memory" not in t["request"]["context"] for t in s["steps"])
        assert all(not t["retrieval"]["hits"] for t in s["steps"])
    assert x["result"]["runs"][1]["steps"][2]["request"]["context"]["legal_parents"] == [
        "n0", "n2", "n1"]
    assert "关闭，仅归档" in render(x)


def test_exact_reuse_ast_hint_and_no_duplicate_evidence(rig):
    a = Script(proposal("n0", REVISION), proposal("n1", REVISION),
               proposal("n2", REVISION + "\n"), dict(END, node_id="n3"))
    x = rig.run(strategy="B", adapter=a)
    s, = x["result"]["runs"]
    assert len(rig.gates) == 4 and len(rig.sessions) == 6
    assert s["experience"][1]["reused"] == "n1" and s["experience"][1]["gate"] is None
    assert s["experience"][2]["ast_like"] == "n1" and s["experience"][2]["gate"] == "eligible"
    assert s["steps"][-1]["retrieval"]["hits"] == ["n3","n1"]
    assert s["used"]["proposals"] == 3 and "仍独立核验" in render(x)


@pytest.mark.parametrize("src,verdict,passed,win", [
    (REPAIR,"keep_baseline",True,False),
    (REVISION,"qualified_local",True,True),
    (FIRST+"\n","wrong_answer",False,False),
])
def test_repair_is_an_attempt_not_a_win(rig, src, verdict, passed, win):
    original = rig.execute

    def execute(candidate, cases):
        if candidate.source == FIRST+"\n":
            candidate = candidate.model_copy(update={"source": FIRST})
        return original(candidate, cases)
    rig.execute = execute
    actions = Script(choice("n0", FIRST, "set"), choice("n0", REPAIR+"\n", "alt"),
                     choice("n1", src, "repair"), END)
    x = rig.run(strategy="C", adapter=actions)
    c, = x["result"]["runs"]
    assert c["repair_attempts"] == [dict(parent="n1", child="n3", passed=passed,
                                          outcome=verdict, accelerated=win)]
    assert f"修复尝试 n1 → n3 · {verdict}" in render(x)
    assert "修复失败节点" not in render(x)
    assert ("timing" in c["nodes"][3]) == passed


def test_six_nodes_recent_two_related_three_and_trim(rig):
    x = rig.run(strategy="B", adapter=Script(proposal("n0", FIRST), proposal("n1", REVISION),
                                            dict(END, node_id="n2")))
    s, = x["result"]["runs"]
    base = Request.model_validate(s["steps"][2]["request"])
    del base.context["memory"]
    entries = [dict(s["experience"][1], id=f"n{i}") for i in range(1,7)]
    entries.append(dict(entries[0], task="unrelated", id="private"))
    enriched = enrich(base, entries)
    mem = enriched.context["memory"]
    assert [e["id"] for e in mem["recent"]] == ["n6","n5"]
    # n2 is legal and outranks newer matches. Ties then favor more recent evidence.
    assert [e["id"] for e in mem["related"]] == ["n2","n4","n3"]
    other = base.model_copy(deep=True)
    other.context["legal_parents"] = ["n6"]
    equal = enrich(other, entries).context["memory"]
    assert [e["id"] for e in equal["related"]] == ["n4","n3","n2"]
    assert len(encode(mem).encode()) <= MAX_BYTES
    # The remaining-token decimal itself is part of the serialized request.
    base.context["remaining"]["tokens"] = 9999
    full_cost = enrich(base, entries).input_bound + 2048
    base.context["remaining"]["tokens"] = full_cost
    assert enrich(base, entries).context["memory"] == mem
    base.context["remaining"]["tokens"] = full_cost - 1
    trimmed = enrich(base, entries)
    assert [e["id"] for e in trimmed.context["memory"]["related"]] == ["n2","n4"]
    assert trimmed.context["memory"]["recent"] == mem["recent"]
    base.context["remaining"]["tokens"] = base.input_bound + 2048
    assert enrich(base,entries) is base


def test_invalid_action_does_not_teach_or_enable_old_parent(rig):
    script = Script(proposal("n0", FIRST), proposal("n0", REVISION), proposal("n1", REVISION),
                    dict(END, node_id="n2"))
    b, = rig.run(strategy="B", adapter=script)["result"]["runs"]
    assert b["steps"][1]["outcome"] == "invalid_parent"
    assert b["steps"][2]["retrieval"]["hits"] == ["n1"]
    assert len(b["experience"]) == 2 and b["used"]["proposals"] == 3


def test_replay_rebuilds_retrieval_and_rejects_rehashed_changes(rig, tmp_path):
    x = rig.run(strategy="C")
    path = save(x, tmp_path)
    for keys, replacement in [
        (("steps",2,"retrieval","hits"), ["n0"]),
        (("experience",0,"outcome"), "qualified_local"),
        (("repair_attempts",0,"accelerated"), True),
        (("steps",2,"request","context","memory","suggestion","parent"),"n5")]:
        corrupted = deepcopy(x)
        cur = corrupted["result"]["runs"][0]
        for key in keys[:-1]:
            cur = cur[key]
        cur[keys[-1]] = replacement
        (path/"search.json").write_text(json.dumps(corrupted), "utf8")
        (path/"checksum.txt").write_text(digest(corrupted), "ascii")
        with pytest.raises(ValueError):
            replay(tmp_path,"latest")


def test_recording_key_includes_history(rig):
    x = rig.run(strategy="B")
    replies = {e["key"]: e["value"] for e in x["events"] if e["kind"] == "model"}
    adapter = RecordedAdapter(x["config"]["model"],replies)
    assert rig.run(strategy="B",adapter=adapter)["result"]["stop"] == "completed"
    mismatch = rig.run(strategy="B",adapter=adapter,memory_enabled=False)
    assert mismatch["result"]["stop"] == "recording_miss"


@pytest.mark.parametrize("value",[0,1,None,"true"])
def test_memory_configuration_is_strict(rig,value):
    with pytest.raises(ValueError):
        rig.run(strategy="B",memory_enabled=value)
    assert not rig.gates
