"""Only reproducible public fixtures. No confirmation material or external seed input."""
from random import Random

VERSION = "public-loads-v1"


def _intervals(rng, mode, n, q):
    values = [rng.randint(-10000, 10000) for _ in range(n)]
    ranges = []
    for i in range(q):
        start = rng.randrange(n+1)
        if mode == 0:
            end = min(n, start+rng.randint(1, 8))
        elif mode == 1:
            start, end = rng.randint(0, n//8), rng.randint(7*n//8, n)
        elif mode == 2:
            start, end = rng.randint(n//4, n//2-1), rng.randint(n//2+1, 3*n//4)
        elif mode == 3:
            start, end = (start, start) if i % 2 else (0, n)
        else:
            end = rng.randint(start, n)
        ranges.append([start, end])
    return [values, ranges]


def _pairs(rng, mode, n, q):
    if mode == 0:
        keys = rng.sample(range(-10**9, 10**9+1), n)
    elif mode == 3:
        keys = [17*i-125 for i in range(n)]
    else:
        keys = [rng.randint(-3, 3) for _ in range(n)]
    if mode == 2:
        return [keys, [0]*q]
    # Mix guaranteed hits with unrelated distances, including impossible ones.
    return [keys, [abs(rng.choice(keys)-rng.choice(keys)) if keys and i % 2
                   else rng.randrange(2**31) for i in range(q)]]


def _prefixes(rng, mode, n, q):
    stem = "a"*48 if mode == 1 else ""
    words = [stem+"".join(rng.choices("abcdef", k=rng.randint(1, 6 if mode == 0 else 16)))
             for _ in range(n)]
    queries = []
    for i in range(q):
        word = rng.choice(words) if words else ""
        prefix = word[:rng.randint(len(stem), len(word))]
        if mode == 3 and i % 5:
            prefix = "z"+prefix[:63]
        if mode == 2 and i >= 3:
            prefix = queries[i % 3]
        queries.append(prefix)
    return [words, queries]


def _graph(rng, mode, n, q):
    if mode == 0:
        edges = [[i, i+1] for i in range(n)]
    elif mode == 1:
        edges = [[0, i+1] for i in range(n)]
    elif mode == 2:
        k = n//2
        edges = [[i, (i+step) % k] for step in (1, 2) for i in range(k)]
    elif mode == 3:
        edges = [[i, i+1] for i in range(n+1) if i != n//2]
    else:
        edges = [[rng.randrange(10), rng.randrange(10)] for _ in range(n)]
    high = max((v for edge in edges for v in edge), default=0)
    return [edges, ([0, high, high+1, 1]+[rng.randint(0, high) for _ in range(q)])[:q]]


def _coins(rng, mode, n, q):
    coins = rng.sample(range(2, 96), n)
    if mode == 0:
        coins[0] = 1
    elif mode == 1:
        coins = [2*c for c in coins]
    elif mode == 2:
        coins = list(range(2, n+2))
    count = min(3, q) if mode == 3 else q
    totals = [rng.randint(0, 512) for _ in range(count)]
    if mode == 1:
        totals[:2] = [511, coins[0]]
    return [coins, [totals[i % count] for i in range(q)]]


def _bounds(rng, mode, n, q):
    values = sorted(rng.randint(-n, n) for _ in range(n))
    if mode == 0:
        values = sorted(rng.sample(range(-2*n, 2*n+1), n))
    elif mode == 1:
        values = [i//(n//4) for i in range(n)]
    targets = [rng.randint(-n, n) for _ in range(q)]
    if mode == 1:
        targets = [rng.randint(-1, 4) for _ in range(q)]
    elif mode == 2:
        targets = [values[0]-1 if i % 2 else values[-1]+1 for i in range(q)]
    elif mode == 3:
        targets.sort()
    return [values, targets]


GENERATORS = dict(T01=_intervals, T02=_pairs, T03=_prefixes,
                  T04=_graph, T05=_coins, T06=_bounds)
EDGES = {
    "T01": [[[2**31-1, 2**31-1, -2**31], [[0, 2], [2, 3], [3, 3], [0, 3]]]],
    "T02": [[[-10**9, 10**9, 10**9], [2*10**9, 2**31-1, 0]], [[1], [0]]],
    "T03": [[["", "a"*64, "a"*64], ["a"*64, "a", "", "z"]]],
    "T04": [[[], [0, 1]], [[[1, 0], [0, 2**31-1]], [1, 0, 2**31-1]]],
    "T05": [[[], [0, 1, 512]], [[2**31-1, 5, 3], [512, 6, 0, 5]]],
    "T06": [[[-2**31, -2**31, 2**31-1], [2**31-1, -2**31, 0]]],
}


def checks(task):
    yield "empty", [[], []]
    for i, args in enumerate(EDGES[task]):
        yield f"boundary-{i}", args
    rng = Random(f"{VERSION}/{task}/checks")
    for i in range(128):
        yield f"check-{i:03}", GENERATORS[task](rng, None, rng.randrange(17), rng.randrange(12))


def workload(task, mode, n, queries):
    rng = Random(f"{VERSION}/{task}/{mode}/{n}/{queries}")
    return GENERATORS[task](rng, mode, n, queries)
