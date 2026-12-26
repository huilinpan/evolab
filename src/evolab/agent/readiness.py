"""Structural checks for future evidence. No dispatch, confirmation data or grants."""
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import Field, StrictInt, StringConstraints, model_validator

from evolab.contracts import Contract, digest
from evolab.verification import RUN_ID

Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Money = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,12}(\.[0-9]{1,12})?$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class Quote(Contract):
    model_version: Label
    sampling_version: Label
    meter_version: Label
    tariff_version: Label
    currency: Currency
    input_per_million: Money
    output_per_million: Money
    # Must be explicitly bounded, even if zero. No silent free defaults.
    extra_charges: dict[Literal["reasoning", "cache", "tools", "retries", "confirmation", "other"], Money]

    @model_validator(mode="after")
    def complete(self):
        if set(self.extra_charges) != {"reasoning", "cache", "tools", "retries", "confirmation", "other"}:
            raise ValueError("incomplete additional charge bounds")
        return self


class SpendingScope(Contract):
    scope: Literal["formal_search_54"]
    plan_sha256: Hash
    quote_sha256: Hash
    currency: Currency
    cap: Money
    approval_reference: Label


def budget_check(plan, ceiling, quote=None, scope=None):
    """Compare supplied evidence only. Its origin cannot be established here."""
    result = dict(paid_enabled=False, approval_verified=False, ceiling=None, missing=[])
    if quote is None:
        result["missing"].append("model_sampling_meter_and_tariff")
    if scope is None:
        result["missing"].append("spending_limit_and_scope")
    if quote is None or scope is None:
        return result
    quote = Quote.model_validate(quote, strict=True)
    scope = SpendingScope.model_validate(scope, strict=True)
    if (scope.plan_sha256 != digest(plan) or scope.quote_sha256 != digest(quote.model_dump())
            or quote.currency != scope.currency or quote.currency == "XXX"):
        raise ValueError("scope, quote or currency mismatch")
    charges = ceiling(plan, quote.input_per_million, quote.output_per_million, quote.currency)
    with localcontext() as ctx:
        ctx.prec = 50
        bound = Decimal(charges["ceiling"]) + sum(map(Decimal, quote.extra_charges.values()))
        if Decimal(scope.cap) <= 0 or bound > Decimal(scope.cap):
            raise ValueError("insufficient spending limit")
    result.update(ceiling=format(bound, "f"), currency=scope.currency)
    return result


class Slot(Contract):
    sequence: StrictInt
    task: str
    strategy: Literal["A", "B", "C"]
    repeat: StrictInt
    decision: Literal["qualified_local", "keep_baseline", "inconclusive", "not_started"]
    run_id: str | None
    selected: Annotated[str, StringConstraints(pattern=r"^n[0-6]$")] | None
    source_sha256: Hash | None
    reason: Label | None


def lock_digest(plan, slots):
    """All planned slots, including final absences. Never select another node."""
    if len(slots) != 54 or len(plan["schedule"]) != 54 or plan["planned"] != 54:
        raise ValueError("incomplete search denominator")
    seen = set()
    baselines = {t["id"]: t["source_sha256"] for t in plan["tasks"]}
    for row, expected in zip(slots, plan["schedule"], strict=True):
        slot = Slot.model_validate(row, strict=True)
        if any(row[key] != expected[key] for key in ("sequence", "task", "strategy", "repeat")):
            raise ValueError("slot order or identity mismatch")
        if slot.decision == "not_started":
            if slot.run_id is not None:
                raise ValueError("unexpected run")
        else:
            if not slot.run_id or not RUN_ID.fullmatch(slot.run_id):
                raise ValueError("missing run identity")
            # One run can own A/B/C for a task and repeat, never another repeat.
            seen.add((slot.run_id, slot.task, slot.repeat))
        if slot.decision in ("not_started", "inconclusive"):
            if not slot.reason or slot.selected is not None or slot.source_sha256 is not None:
                raise ValueError("invalid missing result")
        elif not slot.selected or not slot.source_sha256 or slot.reason is not None:
            raise ValueError("missing locked node")
        elif slot.decision == "keep_baseline":
            if slot.selected != "n0" or slot.source_sha256 != baselines[slot.task]:
                raise ValueError("baseline mismatch")
        elif (slot.selected == "n0" or slot.source_sha256 == baselines[slot.task]
              or int(slot.selected[1:]) > plan["strategies"][slot.strategy]["limits"]["proposals"]):
            raise ValueError("invalid selected candidate")
    if len(seen) != len({key[0] for key in seen}):
        raise ValueError("run reused across searches")
    return digest({"plan": digest(plan), "slots": slots})


def check_receipts(plan, slots, locked, receipts):
    """Validate a hypothetical final ledger. No alternate source even after failure."""
    if lock_digest(plan, slots) != locked:
        raise ValueError("changed search lock")
    targets = [s for s in slots if s["selected"] is not None]
    if len(receipts) != len(targets):
        raise ValueError("missing or extra confirmation receipt")
    for target, receipt in zip(targets, receipts, strict=True):
        identity = {k: target[k] for k in ("sequence", "run_id", "selected", "source_sha256")}
        if (receipt.get("outcome") not in ("passed", "failed", "unavailable")
                or digest(receipt) != digest(dict(identity, outcome=receipt["outcome"]))):
            raise ValueError("confirmation changed a locked node")
