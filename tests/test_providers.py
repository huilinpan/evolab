"""Planner and candidate transports are isolated. No real inference."""
import json
import sys
from types import SimpleNamespace

import pytest

from evolab.contracts import digest
from evolab.generation import proposals as api
from evolab.generation.spec import CollapseSpec

TEXT = "只压缩相邻重复，隔开以后保留，保持顺序。"
DRAFT = dict(version=1, task="collapse_runs", unresolved=[],
             fields=dict(adjacent_only=True, retain_non_adjacent=True, preserve_order=True),
             evidence=dict(adjacent_only="相邻重复", retain_non_adjacent="隔开以后保留", preserve_order="保持顺序"))


def recorded(path, text=TEXT, reply=DRAFT, **overrides):
    request = api.planning_request(text, [], None)
    raw = dict(version=1, operation="plan", request_sha256=digest(request), response=reply)
    path.write_text(json.dumps(raw | overrides, ensure_ascii=False), encoding="utf-8")
    return path


def test_bound_recording_once_and_separate_coder(tmp_path):
    path = recorded(tmp_path/"plan.json")
    session = api.Planner(replay=path)
    assert session.plan(TEXT, [], None) == DRAFT
    assert session.stats["requests"] == 0 and session.stats["replays"] == 1
    call, = session.stats["calls"]
    assert call["action"] == "plan" and call["elapsed_ms"] >= 0 and call["usage"] is None
    assert call["run_id"] and call["call_id"] and call["operation"] == "plan"
    assert call["prompt_sha256"] == digest(api.PLAN_SYSTEM) and call["parent_sha256"] is None
    assert call["timeout_seconds"] > 0 and call["max_tokens"] == 2048
    with pytest.raises(api.ProposalError, match="replay_miss"):
        session.plan(TEXT, [], None)
    with pytest.raises(api.ProposalError, match="replay_miss"):
        api.Provider(replay=path).propose(CollapseSpec())
    with pytest.raises(api.ProposalError, match="replay_miss"):
        api.Planner(replay=recorded(path, operation="repair")).plan(TEXT, [], None)
    with pytest.raises(ValueError):
        api.Planner(replay=path, local_model=tmp_path/"fake.gguf")


@pytest.mark.parametrize("args", [(TEXT+"!", [], None), (TEXT, ["yes"], "a"*64), (TEXT, [], "b"*64)])
def test_bound_to_input(tmp_path, args):
    planner = api.Planner(replay=recorded(tmp_path/"plan.json"))
    with pytest.raises(api.ProposalError, match="replay_miss"):
        planner.plan(*args)
    assert planner.stats["requests"] == planner.stats["replays"] == 0


@pytest.mark.parametrize("reply", [dict(DRAFT, tests=[]), dict(DRAFT, version=True),
                                    {"source": "bad"}, dict(DRAFT, task="other"),
                                    '{"task":"bad","task":"collapse_runs"}'])
def test_closed_response(tmp_path, reply):
    planner = api.Planner(replay=recorded(tmp_path/"p.json", reply=reply))
    with pytest.raises(api.ProposalError, match="invalid_response"):
        planner.plan(TEXT, [], None)
    assert planner.stats["calls"][0]["status"] == "invalid_response"


@pytest.mark.parametrize("mode,status", [("ok", "proposed"), ("timeout", "timeout"),
                                          ("truncated", "invalid_response"), ("bad", "invalid_response")])
def test_model_double_uses_planner_prompt_and_controlled_failures(tmp_path, monkeypatch, mode, status):
    path = tmp_path/"private.gguf"
    path.write_bytes(b"GGUF-test-data")
    messages = []

    class LocalDouble:
        def __init__(self, **kwargs):
            pass

        def create_chat_completion(self, **kwargs):
            messages.extend(kwargs["messages"])
            if mode == "timeout":
                raise TimeoutError("private loader error")
            content = json.dumps(DRAFT)
            if mode == "bad":
                content = '{"task":"other",' + content[1:]
            finish = "length" if mode == "truncated" else "stop"
            return {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 23, "completion_tokens": True}}

    monkeypatch.setitem(sys.modules, "llama_cpp", SimpleNamespace(Llama=LocalDouble, __version__="double"))
    session = api.Planner(local_model=path)
    if mode == "ok":
        assert session.plan(TEXT, [], None) == DRAFT
    else:
        with pytest.raises(api.ProposalError, match=status):
            session.plan(TEXT, [], None)
    assert messages[0]["content"] != api.SYSTEM
    assert json.loads(messages[1]["content"]) == api.planning_request(TEXT, [], None)
    call, = session.stats["calls"]
    assert call["status"] == status and "private" not in str(session.stats)
    assert call["usage"] == (None if mode == "timeout" else {"prompt_tokens": 23})
    assert session.stats["requests"] == 1 and not session.stats["replays"]


def test_late_success_is_rejected_and_timer_not_faked(monkeypatch, tmp_path):
    session = api.Planner(local_model=tmp_path/"double.gguf")
    current = [3.]
    monkeypatch.setattr(api, "monotonic", lambda: current[0])
    def late(request, call):
        current[0] += 9999
        return DRAFT
    monkeypatch.setattr(session, "_infer", late)
    with pytest.raises(api.ProposalError, match="timeout"):
        session.plan(TEXT, [], None)
    assert session.stats["calls"][0]["elapsed_ms"] == 9999000


def test_repairs_reference_current_source_and_share_run():
    import hashlib
    source = "def collapse_runs(events): return []"
    stored = dict(version=1, task="collapse_runs", responses=[{"source":source}, {"source":source}])
    provider = api.Provider(recording=stored)
    provider.propose(CollapseSpec())
    provider.propose(CollapseSpec(), source=source, failure={})
    first, second = provider.stats["calls"]
    assert second["parent_sha256"] == first["source_sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert first["run_id"] == second["run_id"] and first["call_id"] != second["call_id"]
