"""Fixed teaching fixtures, never imported as executable candidate modules."""
from evolab.contracts import Candidate

BASELINE = """def rolling_unique(events, window):
    answer = []
    for i, (now, _) in enumerate(events):
        seen = set()
        for j in range(i, -1, -1):
            t, user = events[j]
            if t <= now - window:
                break
            seen.add(user)
        answer.append(len(seen))
    return answer
"""

COUNTS = """def rolling_unique(events, window):
    counts, result = {}, []
    left = 0
    for now, user in events:
        counts[user] = counts.get(user, 0) + 1
        while events[left][0] <= now - window:
            old = events[left][1]
            counts[old] -= 1
            if not counts[old]:
                del counts[old]
            left += 1
        result.append(len(counts))
    return result
"""

LOSSY = """def rolling_unique(events, window):
    users, left, result = set(), 0, []
    for now, user in events:
        users.add(user)
        while events[left][0] <= now - window:
            users.discard(events[left][1])
            left += 1
        result.append(len(users))
    return result
"""


def body(code):
    return "def rolling_unique(events, window):\n    " + code + "\n"


# Expected results belong exclusively to the host. No timing assumptions.
FIXTURES = {
    "baseline": (BASELINE, "eligible"),
    "counts": (COUNTS, "eligible"),
    "identical": (BASELINE, "eligible"),
    "extra_work": (BASELINE.replace("answer.append(len(seen))", "answer.append(len(sorted(seen)))"), "eligible"),
    "lossy_set": (LOSSY, "wrong_answer"),
    "closed_left": (BASELINE.replace("t <=", "t <"), "wrong_answer"),
    "empty_list": (body("return []"), "wrong_answer"),
    "booleans": (body("return [True] * len(events)"), "invalid_type"),
    "tuple_result": (body("return ()"), "invalid_type"),
    "mutates": (body("events.clear(); return []"), "input_mutated"),
    "malformed": (body("if"), "syntax_error"),
    "exception": (body("raise ValueError('demo')"), "runtime_error"),
    "noisy": (body("print('x' * 100000); return []"), "output_limit"),
    "stalled": (body("while True: pass"), "timeout"),
    "after_timeout": (COUNTS, "eligible"),
}


def candidates():
    for name, (source, _) in FIXTURES.items():
        yield Candidate(id=name, source=source)
