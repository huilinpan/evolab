"""D01 public inputs. Only host-owned code computes answers."""
import random
from pathlib import Path

from evolab.contracts import Case, TaskSpec


def reference(events, window):
    return [
        len({user for ts, user in events[:i + 1] if now - window < ts <= now})
        for i, (now, _) in enumerate(events)
    ]


def load_cases() -> tuple[TaskSpec, list[Case]]:
    spec = TaskSpec.model_validate_json(Path(__file__).with_name("D01.json").read_bytes())
    cases = list(spec.examples)
    for case in cases:
        if reference(case.events, case.window) != list(case.expected):
            raise ValueError(f"reference disagrees with {case.id}")
    rng = random.Random(spec.seed)
    for i in range(spec.random_count):
        width = rng.choice([1, 2, 5, 30, 300])
        t = rng.choice([0, 42, 10**11])
        events = []
        distinct = rng.choice([1, 2, 7, 100])
        for _ in range(rng.randint(1, 48)):
            t += rng.choice([0, 0, 1, width - 1, width, width + 1, 3 * width])
            events.append((t, rng.randrange(distinct)))
        cases.append(Case(id=f"seed-{i:03d}", events=events, window=width,
                          expected=reference(events, width)))
    if len({c.id for c in cases}) != len(cases):
        raise ValueError("duplicate input identifiers")
    return spec, cases
