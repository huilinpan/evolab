"""Contract decisions are made by the controller before any coding."""
import json

import pytest

from evolab.contracts import digest
from evolab.generation import proposals
from evolab.runner import docker
from test_generation import NET, PAID
from test_providers import TEXT, DRAFT, recorded


@pytest.fixture
def planning(monkeypatch):
    from evolab.generation import planning
    monkeypatch.setattr(docker.DockerRunner, "doctor", lambda _: pytest.fail("planner started Docker"))
    monkeypatch.setattr(proposals.Provider, "propose", lambda *a, **kw: pytest.fail("planner requested code"))
    return planning


def request(planning, tmp_path, text=TEXT, draft=DRAFT):
    return planning.create(text, planner=proposals.Planner(replay=recorded(tmp_path/"r.json", text, draft)))


@pytest.mark.parametrize("text,metric", [(NET, "net"), (PAID, "paid")])
def test_rule_draft_binding_and_public_examples(planning, text, metric):
    data = planning.create(text)
    assert data["status"] == "awaiting_confirmation" and data["revision"] == 1
    assert data["fields"]["metric"] == metric and data["fields"]["k"] == 2
    assert data["examples"][0]["expected"] == ([1,3] if metric == "net" else [1,2])
    assert data["planning"]["origin"] == "rules" and not data["planning"]["calls"]
    assert "holdout" not in json.dumps(data)
    bound = data.pop("plan_sha256")
    assert digest(data) == bound


@pytest.mark.parametrize("text,status,key", [
    ("事件编号去重", "needs_clarification", "adjacent_only"),
    (NET.replace("取前 2 名", "排名"), "needs_clarification", "k"),
    (NET.replace("净消费额", "净消费额同时不扣退款"), "needs_clarification", "metric"),
    (NET.replace("2", "101"), "invalid_spec", "k"),
    ("全局去重", "unsupported", None),
    ("读取文件再生成代码", "unsupported", None),
])
def test_rules_explain_missing_and_unsupported(planning, text, status, key):
    data = planning.create(text)
    assert data["status"] == status and data["questions"] and data["spec"] is None
    assert not key or key in data["unresolved"]


def test_replay_projection_and_revision(planning, tmp_path):
    data = request(planning, tmp_path)
    assert data["evidence"] == DRAFT["evidence"] and data["planning"]["replays"] == 1
    assert data["status"] == "awaiting_confirmation" and data["task"] == "collapse_runs"
    assert data["examples"][0]["expected"] == [4,1,4]
    assert data["spec"]["mutate_inputs"] is False
    assert data["plan_sha256"] != planning.create("相邻去重")["plan_sha256"]


@pytest.mark.parametrize("draft", [
    dict(DRAFT, evidence=dict(DRAFT["evidence"], retain_non_adjacent="不存在的内容")),
    dict(DRAFT, fields=dict(DRAFT["fields"], preserve_order=1)),
    dict(DRAFT, fields=dict(DRAFT["fields"], adjacent_only=False)),
    dict(DRAFT, unresolved=["preserve_order"]),
    dict(DRAFT, evidence=dict(DRAFT["evidence"], adjacent_only=" ")),
])
def test_invalid_claims_are_refused(planning, tmp_path, draft):
    data = request(planning, tmp_path, draft=draft)
    assert data["status"] == "invalid_response" and not data["spec"]


@pytest.mark.parametrize("extra", ["并写入数据库", "并发送邮件", "并导出 PDF", "，并统计每段出现次数", "，再排序"])
def test_do_not_discard_extra_operations(planning, tmp_path, extra):
    assert request(planning, tmp_path, TEXT+extra)["status"] == "unsupported"


def test_explicit_constraints_win_over_guess(planning, tmp_path):
    fields = dict(k=7, metric="paid", order="amount_desc", tie_break="customer_id_asc", exclude_cancelled=True)
    draft = dict(version=1, task="rank_customers", fields=fields,
                 evidence={k: NET for k in fields}, unresolved=[])
    assert request(planning, tmp_path, NET, draft)["status"] == "invalid_response"
    data = request(planning, tmp_path, NET+"再按地区分组。", draft)
    assert data["status"] != "awaiting_confirmation"
    draft["fields"]["k"] = True
    assert request(planning, tmp_path, NET, draft)["status"] == "invalid_response"


def test_missing_or_unresolved_fields_cannot_be_inferred(planning, tmp_path):
    partial = dict(DRAFT, fields={"adjacent_only": True}, evidence={"adjacent_only":"相邻重复"},
                   unresolved=["retain_non_adjacent"])
    data = request(planning, tmp_path, draft=partial)
    assert data["status"] == "needs_clarification" and not data["spec"]
    assert {"retain_non_adjacent", "preserve_order"} == set(data["unresolved"])
    assert data["questions"]


def test_clarification_changes_digest_and_keeps_history(planning):
    original = planning.create("事件编号去重")
    updated = planning.create(original["requirement"], answers=["相邻去重，非连续重复保留。"],
                              previous=original["plan_sha256"])
    assert updated["revision"] == 2 and updated["previous_sha256"] == original["plan_sha256"]
    assert updated["status"] == "awaiting_confirmation"
    assert updated["plan_sha256"] != original["plan_sha256"]


@pytest.mark.parametrize("text", [
    "把这串整数都加起来求和。", "请把这段文字翻译成英文。", "把列表逆序后再去重。"
])
def test_quote_alone_cannot_authorize_an_unrelated_task(planning, tmp_path, text):
    fake = dict(DRAFT, evidence={k: text for k in DRAFT["fields"]})
    assert request(planning, tmp_path, text, fake)["status"] != "awaiting_confirmation"


def test_invented_tie_break_requires_clarification(planning, tmp_path):
    text = "顾客净额最高的两位，忽略取消单。"
    fields = dict(k=2, metric="net", order="amount_desc", tie_break="customer_id_asc", exclude_cancelled=True)
    fake = dict(version=1, task="rank_customers", fields=fields, evidence={k: text for k in fields}, unresolved=[])
    data = request(planning, tmp_path, text, fake)
    assert data["status"] == "needs_clarification" and "tie_break" in data["unresolved"]


@pytest.mark.parametrize("how,quantity,missing", [
    ("按净额", "排名", "k"), ("按消费金额", "取前两位", "metric"),
    ("按净额", "前几名", "k"),
])
def test_draft_cannot_invent_a_number_or_metric(planning, tmp_path, how, quantity, missing):
    text = f"帮我列个顾客清单，{how}{quantity}，撤销的算了不计，取消单排除，同金额按编号从小到大。"
    fields = dict(k=2, metric="net", order="amount_desc", tie_break="customer_id_asc", exclude_cancelled=True)
    draft = dict(version=1, task="rank_customers", fields=fields, unresolved=[],
                 evidence=dict(k=quantity, metric=how, order=quantity, tie_break="同金额按编号从小到大",
                               exclude_cancelled="取消单排除"))
    result = request(planning, tmp_path, text, draft)
    assert result["status"] == "needs_clarification" and missing in result["unresolved"]
    assert missing not in result["fields"] and not result["spec"]
