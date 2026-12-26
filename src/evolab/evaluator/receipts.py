"""Offline rehearsal of write-once evaluation receipts. No inputs, solutions or search callbacks."""
from collections import Counter
from typing import Literal

from pydantic import StrictInt

from evolab.agent.preflight import preflight
from evolab.agent.readiness import Hash, Label, check_receipts, lock_digest
from evolab.contracts import Contract, digest
from evolab.evidence import read_json, write_once


class Receipt(Contract):
    sequence: StrictInt
    run_id: str
    selected: str
    source_sha256: Hash
    outcome: Literal["passed", "failed", "unavailable"]
    reason: Label | None
    lock_sha256: Hash


def rehearse(root, plan, slots):
    """Synthetic only. The draft must still have zero starts and disabled execution."""
    preflight(plan, None)
    locked = lock_digest(plan, slots)
    root.mkdir(parents=True, exist_ok=False)
    write_once(root/"lock.json", dict(schema="synthetic-lock-v1", locked=locked, slots=slots))
    return locked


def _slots(root, plan, locked):
    body = read_json(root/"lock.json")
    if (not isinstance(body, dict) or set(body) != {"schema", "locked", "slots"}
            or body["schema"] != "synthetic-lock-v1" or body["locked"] != locked
            or not isinstance(body["slots"], list) or lock_digest(plan, body["slots"]) != locked):
        raise ValueError("wrong rehearsal lock")
    return body["slots"]


def _validate(slots, locked, raw):
    row = Receipt.model_validate(raw, strict=True)
    if row.lock_sha256 != locked or not 1 <= row.sequence <= len(slots):
        raise ValueError("wrong receipt lock or sequence")
    target = slots[row.sequence-1]
    if any(raw[k] != target[k] for k in ("selected", "source_sha256", "run_id")):
        raise ValueError("receipt changed a locked target")
    if (row.outcome == "passed") != (row.reason is None):
        raise ValueError("failure or absence requires a reason")
    return row


def record(root, plan, locked, receipt):
    """The first valid receipt owns its slot, including a failure or absence."""
    slots = _slots(root, plan, locked)
    row = _validate(slots, locked, receipt)
    write_once(root/f"{row.sequence:02}.json", receipt)
    return digest(receipt)


def verify(root, plan, locked, expected):
    """Require independently retained receipt digests, never trust a local replacement."""
    slots = _slots(root, plan, locked)
    names = [f"{s['sequence']:02}.json" for s in slots if s["selected"] is not None]
    if set(expected) != set(names) or {p.name for p in root.iterdir()} != set(names) | {"lock.json"}:
        raise ValueError("incomplete or extra receipt set")
    outcomes = Counter()
    receipts = []
    gaps = {s["sequence"]:s["reason"] for s in slots if s["selected"] is None}
    for name in names:
        raw = read_json(root/name)
        if digest(raw) != expected[name]:
            raise ValueError("receipt differs from first submission")
        row = _validate(slots, locked, raw)
        outcomes[row.outcome] += 1
        if row.outcome == "unavailable":
            gaps[row.sequence] = row.reason
        receipts.append(row.model_dump(exclude={"reason", "lock_sha256"}))
    check_receipts(plan, slots, locked, receipts)
    return dict(synthetic=True, planned=len(slots), targets=len(names), outcomes=dict(outcomes),
                covered=outcomes["passed"]+outcomes["failed"], missing=gaps)
