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


# ---------- EV-05: Independent Incumbent vs Challenger Paired Retest ----------

HEAD_TO_HEAD_PROTOCOL = {
    "version": 1,
    "seed": 20261226,
    "sizes": [128, 1024, 4096],
    "warmups": 2,
    "pairs": {"calibration": 10, "retest": 10},
    "resamples": 2000,
    "target_ns": 55_000_000,
    "max_repeats": 8,
    "noise_range": [0.90, 1.10],
    "max_calibration_relative_iqr": 0.25,
    "max_retest_relative_iqr": 0.35,
    "min_geomean": 1.05,
    "min_per_load": 0.95,
}


def head_to_head_order(number: int) -> list[str]:
    """Strict alternating execution order to neutralize thermal/cache drift."""
    return ["incumbent", "challenger"] if number % 2 == 0 else ["challenger", "incumbent"]


def paired_trace(phase, loads, protocol, pilots, warmups, raw):
    """Reconstruct the exact pilot, warmup and measured request order from paired rows."""
    steps = []
    if set(pilots) != set(loads) or set(warmups) != set(loads):
        raise ValueError("missing timing load")
    for load in loads:
        pilot = pilots[load]
        count = repeats(pilot)
        if phase == "calibration":
            steps.append({"step": ["incumbent", "pilot", phase, load, 0, 1], "ns": pilot})
        measured = [row for row in raw if row["load"] == load]
        for kind, rows, n in (("warmup", warmups[load], protocol["warmups"]),
                              ("pair", measured, protocol["pairs"][phase])):
            if len(rows) != n:
                raise ValueError("incomplete paired timing")
            for i, row in enumerate(rows):
                if row["order"] != head_to_head_order(i):
                    raise ValueError("non-alternating timing order")
                for side in row["order"]:
                    ns = row[side + "_ns"]
                    if type(ns) is not int or ns <= 0:
                        raise ValueError("invalid timing duration")
                    steps.append({"step": [side, kind, phase, load, i, count], "ns": ns})
    return steps


def verify_traces(record, loads, *, worker, image, options):
    if (record.get("worker") != digest(worker) or record.get("image") != image
            or digest(record.get("options")) != digest(options)):
        raise ValueError("timing environment mismatch")
    seen = set()
    try:
        for phase in ("calibration", "retest"):
            data = record[phase]
            if data is None:
                continue
            if data["state"] != "complete":
                if (data["state"] not in ("interrupted", "cleanup_failed")
                        or record["summary"].get("winner") != "incumbent"):
                    raise ValueError("invalid interrupted phase")
                continue
            sessions = data["sessions"]
            if (not isinstance(sessions, list) or len(sessions) != 2
                    or not all(isinstance(s, str) and s and s not in seen for s in sessions)
                    or sessions[0] == sessions[1] or digest(data["cleanup_verified"]) != digest([True, True])):
                raise ValueError("invalid session or unconfirmed cleanup")
            seen.update(sessions)
            trace = paired_trace(phase, loads, record["protocol"], record["pilots"], data["warmups"], data["raw"])
            if digest(trace) != digest(data["samples"]):
                raise ValueError("paired timing trace mismatch")
    except (TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("incomplete paired session evidence") from exc


def head_to_head_statistics(
    rows,
    phase: str,
    *,
    loads: tuple[str, ...] | list[str] = LOADS,
    protocol: dict = HEAD_TO_HEAD_PROTOCOL,
) -> dict:
    """Validate auditable alternating pairs and compute incumbent-vs-challenger ratios."""
    if phase not in ("calibration", "retest"):
        raise ValueError("head-to-head phase must be calibration or retest")
    load_names = tuple(loads)
    if not load_names or len(set(load_names)) != len(load_names):
        raise ValueError("invalid load list")
    expected_pairs = protocol["pairs"][phase]
    if not isinstance(rows, list) or len(rows) != len(load_names) * expected_pairs:
        raise ValueError("incomplete head-to-head paired series")

    groups = {}
    even_pairs = 0
    odd_pairs = 0
    it = iter(rows)
    for load in load_names:
        ratios = []
        even_ratios = []
        odd_ratios = []
        for i in range(expected_pairs):
            row = next(it)
            if not isinstance(row, dict):
                raise ValueError("pair record must be an object")
            expected_order = head_to_head_order(i)
            if (row.get("load") != load or row.get("order") != expected_order
                    or type(row.get("pair")) is not int or row.get("pair") != i):
                raise ValueError("unexpected load, duplicate pair or non-alternating order")
            inc_ns, chl_ns = row.get("incumbent_ns"), row.get("challenger_ns")
            if type(inc_ns) is not int or type(chl_ns) is not int or min(inc_ns, chl_ns) <= 0:
                raise ValueError("durations must be positive integer nanoseconds")
            ratio = inc_ns / chl_ns
            ratios.append(ratio)
            if i % 2 == 0:
                even_pairs += 1
                even_ratios.append(ratio)
            else:
                odd_pairs += 1
                odd_ratios.append(ratio)
        q1, _, q3 = quantiles(ratios, n=4, method="inclusive")
        med = median(ratios)
        iqr = q3 - q1
        groups[load] = {
            "ratios": ratios,
            "median": med,
            "iqr": iqr,
            "relative_iqr": iqr / med,
            "even_median": median(even_ratios),
            "odd_median": median(odd_ratios),
        }

    medians = [g["median"] for g in groups.values()]
    out = {
        "loads": groups,
        "G": geometric_mean(medians),
        "worst": min(medians),
        "order_audit": {
            "verified": True,
            "phase": phase,
            "total_pairs": len(rows),
            "even_pairs": even_pairs,
            "odd_pairs": odd_pairs,
            "pattern": "alternating_incumbent_challenger",
        },
    }
    if phase == "retest":
        rng = random.Random(protocol["seed"])
        samples = [
            geometric_mean(median(rng.choices(g["ratios"], k=len(g["ratios"]))) for g in groups.values())
            for _ in range(protocol["resamples"])
        ]
        cuts = quantiles(samples, n=1000, method="inclusive")
        out["interval"] = [cuts[24], cuts[974]]
    return out


def decide_head_to_head(
    calibration: dict,
    retest: dict | None,
    *,
    identical: bool = False,
    protocol: dict = HEAD_TO_HEAD_PROTOCOL,
) -> dict:
    """Decide challenger_wins, keep_incumbent, or inconclusive using pre-locked thresholds."""
    lo, hi = protocol["noise_range"]
    max_cal_iqr = protocol["max_calibration_relative_iqr"]
    cal_failed = [
        load for load, stats in calibration["loads"].items()
        if not (lo <= stats["median"] <= hi and stats["relative_iqr"] <= max_cal_iqr)
    ]
    if cal_failed:
        return {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "calibration_noise_exceeded",
            "failed_loads": cal_failed,
        }
    if retest is None:
        return {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "missing_retest",
            "failed_loads": [],
        }
    if identical:
        return {
            "decision": "keep_incumbent",
            "winner": "incumbent",
            "reason": "identical_source",
            "failed_loads": [],
        }
    max_ret_iqr = protocol["max_retest_relative_iqr"]
    noisy_retest = [
        load for load, stats in retest["loads"].items()
        if stats["relative_iqr"] > max_ret_iqr
    ]
    if noisy_retest:
        return {
            "decision": "inconclusive",
            "winner": "incumbent",
            "reason": "retest_noise_exceeded",
            "failed_loads": noisy_retest,
        }
    if retest["G"] < protocol["min_geomean"]:
        return {
            "decision": "keep_incumbent",
            "winner": "incumbent",
            "reason": "below_practical_threshold",
            "failed_loads": [],
        }
    if retest["worst"] < protocol["min_per_load"]:
        regressed = [load for load, stats in retest["loads"].items() if stats["median"] < protocol["min_per_load"]]
        return {
            "decision": "keep_incumbent",
            "winner": "incumbent",
            "reason": "load_regression",
            "failed_loads": regressed,
        }
    if retest["interval"][0] <= 1.0:
        return {
            "decision": "keep_incumbent",
            "winner": "incumbent",
            "reason": "unreliable_interval",
            "failed_loads": [],
        }
    return {
        "decision": "challenger_wins",
        "winner": "challenger",
        "reason": "reliable_speedup",
        "failed_loads": [],
    }
