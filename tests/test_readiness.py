"""Synthetic ledgers only. These fixtures authorize nothing."""
from pathlib import Path
import runpy

import pytest

from evolab.agent.readiness import budget_check, check_receipts, lock_digest
from evolab.contracts import digest

TOOLS = runpy.run_path(str(Path(__file__).parents[1]/"plans/e19/plan.py"))
CEILING = TOOLS["ceiling"]


@pytest.fixture(scope="module")
def draft():
    return TOOLS["plan"]()


@pytest.fixture()
def evidence(draft):
    quote = dict(model_version="example-v1", sampling_version="example", meter_version="example",
                 tariff_version="example", currency="CNY", input_per_million="1", output_per_million="3",
                 extra_charges=dict(reasoning="1", cache="0", tools="0", retries="0", confirmation="0", other="0"))
    scope = dict(scope="formal_search_54", plan_sha256=digest(draft), quote_sha256=digest(quote),
                 currency="CNY", cap="4.708288", approval_reference="example-only")
    return quote, scope


def test_no_payment_even_at_exact_bound(draft, evidence):
    quote, scope = evidence
    for q, s in ((None, None), (quote, None), (None, scope)):
        result = budget_check(draft, CEILING, q, s)
        assert result["missing"] and result["ceiling"] is None and not result["paid_enabled"]
    result = budget_check(draft, CEILING, quote, scope)
    assert result["ceiling"] == scope["cap"]
    assert not result["paid_enabled"] and not result["approval_verified"]


@pytest.mark.parametrize("change", [
    dict(cap="4.708287999999"), dict(cap="-1"), dict(cap=True), dict(cap="NaN"),
    dict(currency="USD"), dict(scope="development"), dict(plan_sha256="0"*64),
    dict(quote_sha256="0"*64), dict(approval_reference=" "), dict(paid_enabled=True)])
def test_spending_mismatch(draft, evidence, change):
    quote, scope = evidence
    with pytest.raises(ValueError):
        budget_check(draft, CEILING, quote, {**scope, **change})


@pytest.mark.parametrize("change", [
    dict(extra_charges={}), dict(model_version=" "), dict(output_per_million="Infinity"),
    dict(input_per_million=-1), dict(meter_version=None), dict(currency="XXX")])
def test_incomplete_pricing(draft, evidence, change):
    quote, scope = evidence
    quote.update(change)
    scope.update(currency=quote["currency"], quote_sha256=digest(quote))
    with pytest.raises(ValueError):
        budget_check(draft, CEILING, quote, scope)


@pytest.fixture()
def slots(draft):
    rows = []
    for row in draft["schedule"]:
        item = {k: row[k] for k in ("sequence", "task", "strategy", "repeat")}
        rows.append(dict(item, decision="qualified_local", selected="n1", reason=None,
                         source_sha256=digest(item), run_id=f"20000101T000000000000Z-{len(rows):08x}"))
    rows[1].update(selected=None, decision="inconclusive", source_sha256=None, reason="stopped")
    rows[2].update(selected=None, decision="not_started", run_id=None, source_sha256=None, reason="cancelled")
    rows[3].update(selected="n0", decision="keep_baseline", source_sha256=draft["tasks"][1]["source_sha256"])
    return rows


def test_whole_denominator_and_no_reselection(draft, slots):
    locked = lock_digest(draft, slots)
    receipts = [dict(sequence=s["sequence"], run_id=s["run_id"], selected=s["selected"],
                     source_sha256=s["source_sha256"], outcome="failed") for s in slots if s["selected"]]
    check_receipts(draft, slots, locked, receipts)
    for changed in (slots[:-1], slots+[slots[0]], slots[::-1], slots[:1]+slots[:1]+slots[2:]):
        with pytest.raises(ValueError):
            lock_digest(draft, changed)
    for changed in (receipts[:-1], receipts+receipts[:1], receipts[::-1]):
        with pytest.raises(ValueError):
            check_receipts(draft, slots, locked, changed)
    receipts[0]["selected"] = "n0"
    with pytest.raises(ValueError, match="changed a locked"):
        check_receipts(draft, slots, locked, receipts)
    slots[0]["source_sha256"] = "1"*64
    with pytest.raises(ValueError, match="changed search lock"):
        check_receipts(draft, slots, locked, receipts)


@pytest.mark.parametrize("i,change", [
    (0, dict(selected="n2")), (0, dict(sequence=True)), (0, dict(run_id=None)),
    (0, dict(confirmation_input=[])), (1, dict(reason=None)), (2, dict(selected="n0")),
    (3, dict(selected="n1")), (3, dict(source_sha256="0"*64)),
    (4, dict(run_id="20000101T000000000000Z-00000000"))])
def test_invalid_final_rows(draft, slots, i, change):
    slots[i].update(change)
    with pytest.raises(ValueError):
        lock_digest(draft, slots)
