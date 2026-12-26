"""D01 development measurements and deterministic decisions. No Docker dependency."""
from bisect import bisect_right
from math import ceil
import random
from statistics import geometric_mean, median, quantiles

from evolab.contracts import Case, digest

LOADS = ("sparse", "dense", "repeated", "distinct")
PROTOCOL = {
    "version": 3, "seed": 20261219, "sizes": [128, 1024, 4096], "warmups": 2,
    "pairs": {"calibration": 10, "screen": 3, "retest": 10},
    "resamples": 2000, "target_ns": 55_000_000, "max_repeats": 8,
    "noise_range": [0.90, 1.10], "max_relative_iqr": 0.25,
    "min_geomean": 1.10, "min_per_load": 0.95,
}


def workloads():
    """Every paired batch contains all three input sizes. Independent prefix oracle."""
    for label in LOADS:
        cases = []
        for n in PROTOCOL["sizes"]:
            rng = random.Random(f"{PROTOCOL['seed']}/{label}/{n}")
            events, times, expected = [], [], []
            width = {"sparse": 25, "dense": 96, "repeated": 144, "distinct": 160}[label]
            t = 0
            for i in range(n):
                if label == "sparse":
                    t += rng.randint(2, 9)
                elif label == "dense":
                    t += rng.randrange(2)
                else:
                    t += 1
                user = i if label == "distinct" else rng.randrange(8 if label == "repeated" else n)
                times.append(t)
                events.append((t, user))
                first = bisect_right(times, t - width)
                expected.append(len({uid for _, uid in events[first:]}))
            cases.append(Case(id=f"{label}-{n}", events=events, window=width, expected=expected))
        yield label, cases


def fingerprints(groups):
    return {name: digest([c.model_dump() for c in cases]) for name, cases in groups.items()}


def repeats(pilot_ns):
    if type(pilot_ns) is not int or pilot_ns <= 0:
        raise ValueError("invalid pilot duration")
    return min(PROTOCOL["max_repeats"], ceil(PROTOCOL["target_ns"] / pilot_ns))


def order(number):
    return ["base", "test"] if number % 2 == 0 else ["test", "base"]


def statistics(rows, phase):
    if len(rows) != len(LOADS) * PROTOCOL["pairs"][phase]:
        raise ValueError("incomplete paired series")
    groups = {}
    it = iter(rows)
    for load in LOADS:
        ratios = []
        for i in range(PROTOCOL["pairs"][phase]):
            row = next(it)
            if (row["load"] != load or row["order"] != order(i) or type(row["pair"]) is not int
                    or row["pair"] != i):
                raise ValueError("unexpected load, duplicate pair or invalid order")
            a, b = row["base_ns"], row["test_ns"]
            if type(a) is not int or type(b) is not int or min(a, b) <= 0:
                raise ValueError("durations must be positive integer nanoseconds")
            ratios.append(a / b)
        q1, _, q3 = quantiles(ratios, n=4, method="inclusive")
        groups[load] = {"ratios": ratios, "median": median(ratios), "iqr": q3 - q1}
    medians = [x["median"] for x in groups.values()]
    out = {"loads": groups, "G": geometric_mean(medians), "worst": min(medians)}
    if phase == "retest":
        rng = random.Random(PROTOCOL["seed"])
        samples = [geometric_mean(median(rng.choices(g["ratios"], k=len(g["ratios"])))
                                  for g in groups.values()) for _ in range(PROTOCOL["resamples"])]
        cuts = quantiles(samples, n=1000, method="inclusive")
        out["interval"] = [cuts[24], cuts[974]]
    return out


def decide(series, phase, identical=False):
    if phase == "calibration":
        lo, hi = PROTOCOL["noise_range"]
        stable = all(lo <= g["median"] <= hi and g["iqr"] / g["median"] <= PROTOCOL["max_relative_iqr"]
                     for g in series["loads"].values())
        return "keep_baseline" if stable else "inconclusive"
    if phase != "retest":
        raise ValueError("screening alone cannot qualify a candidate")
    if (not identical and series["G"] >= PROTOCOL["min_geomean"]
            and series["worst"] >= PROTOCOL["min_per_load"] and series["interval"][0] > 1):
        return "qualified_local"
    return "keep_baseline"
