"""Controller-owned input validation and oracle. No dependency on the generator."""
import random
from itertools import groupby
from typing import Literal

from pydantic import StrictInt, model_validator

from evolab.contracts import Contract, Natural, digest
from evolab.generation.spec import CollapseSpec, RankingSpec, Spec

ORACLE_VERSION = "scan-per-customer-v1"
HOLDOUT_VERSION = "rank-random-v1"
SEED = 342901
Order = tuple[Natural, StrictInt, Literal["paid", "refund", "cancelled"]]


class RankingInput(Contract):
    orders: tuple[Order, ...]
    customers: tuple[Natural, ...]

    @model_validator(mode="after")
    def validate_signs(self):
        for _, cents, status in self.orders:
            if (status == "paid" and cents < 0) or (status == "refund" and cents >= 0):
                raise ValueError("invalid amount for order status")
        return self


class EventInput(Contract):
    events: tuple[StrictInt, ...]


class GenerationCase(Contract):
    id: str
    inputs: RankingInput | EventInput
    expected: tuple[StrictInt, ...]


class AcceptancePlan(Contract):
    spec: Spec
    spec_sha256: str
    oracle_version: str
    holdout_version: str
    public: tuple[GenerationCase, ...]
    properties: tuple[GenerationCase, ...]
    holdout: tuple[GenerationCase, ...]


def reference(spec: RankingSpec, inputs: RankingInput) -> tuple[int, ...]:
    """Scan per requested customer, keeping the ascending ID order on ties."""
    allowed = {"paid", "refund"} if spec.metric == "net" else {"paid"}

    def score(customer):
        return sum(cents for owner, cents, state in inputs.orders
                   if owner == customer and state in allowed)

    ordered = sorted(set(inputs.customers))
    ordered.sort(key=score, reverse=True)
    return tuple(ordered[:spec.k])


# Inputs only. The handwritten answers live in tests, outside the runtime.
PUBLIC_INPUTS = (
    ("A", ((1, 700, "paid"), (2, 600, "paid"), (2, -350, "refund"),
           (3, 400, "paid"), (4, 999, "cancelled"), (9, 1200, "paid")), (4, 3, 1, 2)),
    ("B", ((8, 200, "paid"), (2, 200, "paid"), (5, 200, "paid")), (8, 5, 2, 8)),
    ("C", ((1, -200, "refund"), (3, 1, "paid"), (4, 500, "cancelled")), (1, 2, 3, 4)),
    ("D", (), (9, 4, 7)),
    ("E", ((1, 600, "paid"),), ()),
    ("F", ((8, 1_700_000_000, "paid"), (8, 1_600_000_000, "paid"),
           (5, 2_000_000_000, "paid"), (4, 1_100_000_000, "paid")), (4, 5, 8)),
)


def _variants(case):
    orders, customers = case.inputs.orders, case.inputs.customers
    shuffled = list(orders)
    random.Random("shuffle-" + case.id).shuffle(shuffled)
    owner = customers[0] if customers else 0
    outsider = max(customers, default=0) + 1
    for name, changed in (
        ("shuffle", shuffled),
        ("cancel", orders + ((owner, 10**14, "cancelled"),)),
        ("outside", orders + ((outsider, 10**14, "paid"),)),
    ):
        yield GenerationCase(id=f"{case.id}-{name}", expected=case.expected,
                          inputs=RankingInput(orders=changed, customers=customers))


def _independent_inputs():
    rng = random.Random(SEED)
    for _ in range(128):
        size = rng.choice((1, 4, 10, 32, 128))
        customers = [rng.randrange(size) for _ in range(rng.randrange(2 * size + 1))]
        orders = []
        for _ in range(rng.randrange(90)):
            owner = rng.randrange(size + 3)
            state = rng.choice(("paid", "paid", "refund", "cancelled"))
            amount = rng.choice((0, 1, 100, 10**12, rng.randrange(10_000)))
            if state == "refund":
                amount = -max(1, amount)
            orders.append((owner, amount, state))
        yield RankingInput(orders=orders, customers=customers)


EVENT_EXAMPLES = (
    (4, 4, 1, 4, 4), (), (-1,), (-3, -3, 0, -3, 2, 2), (2, 2, 2, 2),
    (0, 1, 0, 1), (2**40, 2**40, -(2**40)), (4, 1, 4),
)


def checked(spec: Spec, label: str, inputs: RankingInput | EventInput):
    if isinstance(spec, CollapseSpec) and isinstance(inputs, EventInput):
        expected = tuple(value for value, _ in groupby(inputs.events))
    elif isinstance(spec, RankingSpec) and isinstance(inputs, RankingInput):
        expected = reference(spec, inputs)
    else:
        raise ValueError("input does not match contract")
    return GenerationCase(id=label, inputs=inputs, expected=expected)


def _event_variants(case):
    # Repeating every event twice preserves the ordered runs. Feeding the
    # independent answer back as input checks idempotence without trusting output.
    doubled = tuple(v for v in case.inputs.events for _ in range(2))
    for name, data in (("expanded", doubled), ("idempotent", case.expected)):
        yield GenerationCase(id=f"{case.id}-{name}", inputs=EventInput(events=data),
                             expected=case.expected)


def _event_inputs():
    rng = random.Random(783101)
    for _ in range(128):
        values = []
        for _ in range(rng.randrange(3, 90)):
            v = rng.choice((rng.randrange(-500, 501), 0, 1, -1))
            values.extend([v] * rng.randrange(1, 9))
        yield EventInput(events=values)


def make_plan(spec: Spec, extra=()) -> AcceptancePlan:
    if isinstance(spec, CollapseSpec):
        public = tuple(checked(spec, f"E{i}", EventInput(events=values))
                       for i, values in enumerate(EVENT_EXAMPLES, 1))
        variants, independent = _event_variants, _event_inputs
        oracle, holdout = "groupby-v1", "runs-random-v1"
    else:
        public = tuple(checked(spec, name, RankingInput(orders=rows, customers=ids))
                       for name, rows, ids in PUBLIC_INPUTS)
        variants, independent = _variants, _independent_inputs
        oracle, holdout = ORACLE_VERSION, HOLDOUT_VERSION
    public += tuple(checked(spec, f"user-{i}", item) for i, item in enumerate(extra, 1))
    return AcceptancePlan(
        spec=spec, spec_sha256=digest(spec.model_dump()),
        oracle_version=oracle, holdout_version=holdout, public=public,
        properties=tuple(variant for case in public for variant in variants(case)),
        holdout=tuple(checked(spec, f"holdout-{i}", item) for i, item in enumerate(independent())),
    )
