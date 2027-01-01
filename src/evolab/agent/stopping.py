"""Offline historical early-stopping prefix replay for gallery snapshots.

Strictly read-only: parses gallery snapshot JSON (without executing page scripts),
validates historical lineage and numeric invariants, simulates prefix-only stopping
policies without future leakage, and exports portable offline reports.
"""
from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass
from hashlib import sha256
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
from typing import Literal, Sequence

from evolab.contracts import digest
from evolab.evidence import decode_json, write_once

SCHEMA_VERSION = "evolab-stopping-replay-v1"
SOURCE_FORMAT = "gallery_snapshot"
EVIDENCE_SCOPE = "historical_prefix_replay_only"
ROUTE_ID_RE = re.compile(r"^([A-Za-z0-9]+)-(\d+)([BCD])$")
REQUIRED_STEP_FIELDS = frozenset({"seq", "outcome", "tokens", "node", "parent", "best", "prior_best"})
TEMPLATE_PATH = Path(__file__).parents[1] / "web" / "static" / "stopping.html"


def _is_strict_int(value: object) -> bool:
    return type(value) is int


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _safe_source_label(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.name


def _parse_route_meta(route_id: str) -> tuple[str | None, int | None, str | None, str | None]:
    match = ROUTE_ID_RE.fullmatch(route_id)
    if not match:
        return None, None, None, None
    task, repeat_text, strategy = match.groups()
    repeat = int(repeat_text)
    return task, repeat, f"{task}-{repeat}", strategy


# ---------- Layer 1: Read-only HTML/JSON Snapshot Extraction ----------

class _SnapshotScriptParser(HTMLParser):
    """Extract raw JSON text from <script id='snapshot' type='application/json'> without executing JS."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_snapshot = False
        self._closed = True
        self._chunks: list[str] = []
        self.payloads: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if attr_map.get("id") == "snapshot":
            if attr_map.get("type", "").lower() != "application/json":
                raise ValueError("snapshot script tag must have type='application/json'")
            self._in_snapshot = True
            self._closed = False
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_snapshot:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_snapshot:
            self.payloads.append("".join(self._chunks))
            self._in_snapshot = False
            self._closed = True
            self._chunks = []

    def finish(self) -> str:
        if not self._closed:
            raise ValueError("unclosed snapshot script tag")
        if len(self.payloads) != 1:
            raise ValueError(f"expected exactly one script#snapshot tag, found {len(self.payloads)}")
        text = self.payloads[0].strip()
        if not text:
            raise ValueError("empty script#snapshot payload")
        return text


def extract_snapshot_html(html_text: str) -> str:
    """Return the raw JSON payload embedded in <script id='snapshot' type='application/json'>."""
    if not isinstance(html_text, str) or not html_text.strip():
        raise ValueError("empty HTML input")
    parser = _SnapshotScriptParser()
    parser.feed(html_text)
    parser.close()
    return parser.finish()


# ---------- Layer 2: Data Model & Strict Validation ----------

@dataclass(frozen=True)
class ControlLoad:
    median: float
    iqr: float
    passed: bool


@dataclass(frozen=True)
class StepRecord:
    seq: int
    event: int | None
    outcome: str
    tokens: int
    cumulative_tokens: int
    fee: int | None
    cumulative_fee: int | None
    node: str | None
    parent: str | None
    latest: str
    back: bool
    reused: str | None
    g: float | None
    pair: tuple[float, float] | None
    loads: tuple[float, ...] | None
    expected: object | None
    actual: object | None
    prior_best: str
    prior_best_g: float
    best: str
    best_g: float
    best_changed: bool
    stale_count: int


@dataclass(frozen=True)
class RouteRecord:
    route_id: str
    task: str | None
    repeat: int | None
    group: str | None
    strategy: str | None
    steps: tuple[StepRecord, ...]
    total_requests: int
    total_tokens: int
    total_fee: int | None
    final_best: str
    final_g: float
    improved: bool
    status: Literal["started"] = "started"


@dataclass(frozen=True)
class NotStartedSlot:
    route_id: str
    task: str | None
    repeat: int | None
    group: str | None
    strategy: str | None
    reason: Literal["control_noise_failed", "not_started"]
    control_loads: tuple[ControlLoad, ...] | None
    status: Literal["not_started"] = "not_started"


@dataclass(frozen=True)
class SnapshotData:
    source_format: Literal["gallery_snapshot"]
    source_label: str
    source_sha256: str | None
    snapshot_sha256: str
    planned_slots: int
    started_routes: tuple[RouteRecord, ...]
    not_started_slots: tuple[NotStartedSlot, ...]
    total_requests: int
    total_tokens: int
    total_fee: int | None
    outcome_counts: dict[str, int]


def _validate_controls(raw_controls: object) -> dict[str, tuple[ControlLoad, ...]]:
    if raw_controls is None:
        return {}
    if not isinstance(raw_controls, dict):
        raise ValueError("controls must be a mapping when present")
    parsed: dict[str, tuple[ControlLoad, ...]] = {}
    for group_id, entries in raw_controls.items():
        if not _is_nonempty_str(group_id):
            raise ValueError("control group key must be a non-empty string")
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"controls[{group_id!r}] must be a non-empty list")
        loads: list[ControlLoad] = []
        for idx, item in enumerate(entries):
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError(f"controls[{group_id!r}][{idx}] must be [median, iqr, passed]")
            median, iqr, passed = item
            if not _is_finite_number(median) or median <= 0:
                raise ValueError(f"controls[{group_id!r}][{idx}].median must be finite and positive")
            if not _is_finite_number(iqr) or iqr < 0:
                raise ValueError(f"controls[{group_id!r}][{idx}].iqr must be finite and non-negative")
            if type(passed) is not bool:
                raise ValueError(f"controls[{group_id!r}][{idx}].passed must be a boolean")
            loads.append(ControlLoad(median=float(median), iqr=float(iqr), passed=passed))
        parsed[group_id] = tuple(loads)
    return parsed


def _validate_step(
    route_id: str,
    expected_seq: int,
    raw_step: object,
    visible: set[str],
    scores: dict[str, float],
    prior_best: str,
    latest_node: str,
    prev_stale: int,
    cum_tokens: int,
    cum_fee: int | None,
) -> tuple[StepRecord, str, str, int, int, int | None]:
    if not isinstance(raw_step, dict):
        raise ValueError(f"{route_id} step {expected_seq}: step must be an object")
    missing = REQUIRED_STEP_FIELDS - set(raw_step)
    if missing:
        raise ValueError(f"{route_id} step {expected_seq}: missing fields {sorted(missing)}")

    seq = raw_step["seq"]
    if not _is_strict_int(seq) or seq != expected_seq:
        raise ValueError(f"{route_id} step {expected_seq}: expected sequential integer seq={expected_seq}, got {seq!r}")

    outcome = raw_step["outcome"]
    if not _is_nonempty_str(outcome):
        raise ValueError(f"{route_id} step {expected_seq}: outcome must be a non-empty string")

    tokens = raw_step["tokens"]
    if not _is_strict_int(tokens) or tokens < 0:
        raise ValueError(f"{route_id} step {expected_seq}: tokens must be a non-negative integer")

    event = raw_step.get("event")
    if event is not None and (not _is_strict_int(event) or event < 0):
        raise ValueError(f"{route_id} step {expected_seq}: event must be a non-negative integer")

    fee = raw_step.get("fee")
    if fee is not None and (not _is_strict_int(fee) or fee < 0):
        raise ValueError(f"{route_id} step {expected_seq}: fee must be a non-negative integer")

    back = raw_step.get("back", False)
    if type(back) is not bool:
        raise ValueError(f"{route_id} step {expected_seq}: back must be a boolean")

    step_prior_best = raw_step["prior_best"]
    if not _is_nonempty_str(step_prior_best) or step_prior_best != prior_best:
        raise ValueError(
            f"{route_id} step {expected_seq}: prior_best {step_prior_best!r} does not match previous best {prior_best!r}"
        )

    if "latest" in raw_step:
        step_latest = raw_step["latest"]
        if not _is_nonempty_str(step_latest) or step_latest != latest_node:
            raise ValueError(
                f"{route_id} step {expected_seq}: latest {step_latest!r} does not match visible latest {latest_node!r}"
            )
    else:
        step_latest = latest_node

    node = raw_step["node"]
    parent = raw_step["parent"]
    reused = raw_step.get("reused")
    if node is not None and not _is_nonempty_str(node):
        raise ValueError(f"{route_id} step {expected_seq}: node must be None or a non-empty string")
    if parent is not None and not _is_nonempty_str(parent):
        raise ValueError(f"{route_id} step {expected_seq}: parent must be None or a non-empty string")
    if reused is not None and not _is_nonempty_str(reused):
        raise ValueError(f"{route_id} step {expected_seq}: reused must be None or a non-empty string")

    next_latest = latest_node
    if node is None:
        if parent is not None or reused is not None:
            raise ValueError(f"{route_id} step {expected_seq}: parent/reused must be None when node is None")
        if back:
            raise ValueError(f"{route_id} step {expected_seq}: back cannot be True when node is None")
        if outcome in ("qualified_local", "duplicate"):
            raise ValueError(f"{route_id} step {expected_seq}: outcome {outcome!r} requires a node")
    else:
        if node == "n0" or node in visible:
            raise ValueError(f"{route_id} step {expected_seq}: duplicate or reserved node id {node!r}")
        if parent is None or parent not in visible:
            raise ValueError(f"{route_id} step {expected_seq}: parent {parent!r} is not in visible nodes")
        if outcome == "duplicate":
            if reused is None or reused not in visible:
                raise ValueError(f"{route_id} step {expected_seq}: duplicate step requires valid prior reused node")
        elif reused is not None:
            raise ValueError(f"{route_id} step {expected_seq}: reused is only valid for duplicate outcomes")
        visible.add(node)
        next_latest = node

    raw_g = raw_step.get("g")
    raw_pair = raw_step.get("pair")
    raw_loads = raw_step.get("loads")
    g_val: float | None = None
    pair_val: tuple[float, float] | None = None
    loads_val: tuple[float, ...] | None = None

    if outcome == "qualified_local":
        if raw_g is None or not _is_finite_number(raw_g) or raw_g <= 0:
            raise ValueError(f"{route_id} step {expected_seq}: qualified_local requires finite positive g")
        g_val = float(raw_g)
        assert node is not None
        scores[node] = g_val
        if raw_pair is not None:
            if (not isinstance(raw_pair, (list, tuple)) or len(raw_pair) != 2
                    or not all(_is_finite_number(v) and v > 0 for v in raw_pair)
                    or raw_pair[0] > raw_pair[1]):
                raise ValueError(f"{route_id} step {expected_seq}: invalid pair confidence interval")
            pair_val = (float(raw_pair[0]), float(raw_pair[1]))
        if raw_loads is not None:
            if (not isinstance(raw_loads, (list, tuple)) or not raw_loads
                    or not all(_is_finite_number(v) and v > 0 for v in raw_loads)):
                raise ValueError(f"{route_id} step {expected_seq}: invalid loads list")
            loads_val = tuple(float(v) for v in raw_loads)
    else:
        if raw_g is not None:
            raise ValueError(f"{route_id} step {expected_seq}: non-qualified step cannot carry g")
        if raw_pair is not None or raw_loads is not None:
            raise ValueError(f"{route_id} step {expected_seq}: non-qualified step cannot carry timing pair/loads")

    best = raw_step["best"]
    if not _is_nonempty_str(best) or best not in scores:
        raise ValueError(f"{route_id} step {expected_seq}: best {best!r} is not a qualified/baseline node")
    if best != prior_best:
        if outcome != "qualified_local" or best != node:
            raise ValueError(f"{route_id} step {expected_seq}: best changed without a new qualified node")
        if scores[best] < scores[prior_best]:
            raise ValueError(f"{route_id} step {expected_seq}: best regressed below prior_best")
    max_score = max(scores.values())
    if scores[best] < max_score:
        raise ValueError(f"{route_id} step {expected_seq}: best {best!r} ({scores[best]}) trails max score ({max_score})")

    best_changed = best != prior_best
    stale_count = 0 if best_changed else prev_stale + 1
    next_cum_tokens = cum_tokens + tokens
    next_cum_fee = (cum_fee + fee) if (cum_fee is not None and fee is not None) else None

    record = StepRecord(
        seq=seq,
        event=event,
        outcome=outcome,
        tokens=tokens,
        cumulative_tokens=next_cum_tokens,
        fee=fee,
        cumulative_fee=next_cum_fee,
        node=node,
        parent=parent,
        latest=step_latest,
        back=back,
        reused=reused,
        g=g_val,
        pair=pair_val,
        loads=loads_val,
        expected=raw_step.get("expected"),
        actual=raw_step.get("actual"),
        prior_best=prior_best,
        prior_best_g=scores[prior_best],
        best=best,
        best_g=scores[best],
        best_changed=best_changed,
        stale_count=stale_count,
    )
    return record, best, next_latest, stale_count, next_cum_tokens, next_cum_fee


def parse_snapshot(
    raw: object,
    *,
    source_label: str = "in-memory",
    source_sha256: str | None = None,
) -> SnapshotData:
    """Validate and normalize a plain Python gallery snapshot mapping."""
    if not isinstance(raw, dict):
        raise ValueError("snapshot root must be a mapping")
    if "runs" not in raw or not isinstance(raw["runs"], dict):
        raise ValueError("snapshot must contain a 'runs' mapping")

    controls = _validate_controls(raw.get("controls"))
    started: list[RouteRecord] = []
    not_started: list[NotStartedSlot] = []
    outcomes: Counter[str] = Counter()

    for route_id, raw_steps in raw["runs"].items():
        if not _is_nonempty_str(route_id):
            raise ValueError("route_id must be a non-empty string")
        if not isinstance(raw_steps, list):
            raise ValueError(f"route {route_id!r} steps must be a list")
        task, repeat, group, strategy = _parse_route_meta(route_id)

        if len(raw_steps) == 0:
            ctrl = controls.get(group) if group is not None else None
            has_noise_failure = bool(ctrl and any(not load.passed for load in ctrl))
            not_started.append(NotStartedSlot(
                route_id=route_id,
                task=task,
                repeat=repeat,
                group=group,
                strategy=strategy,
                reason="control_noise_failed" if has_noise_failure else "not_started",
                control_loads=ctrl if has_noise_failure else None,
            ))
            continue

        visible: set[str] = {"n0"}
        scores: dict[str, float] = {"n0": 1.0}
        prior_best = "n0"
        latest_node = "n0"
        prev_stale = 0
        cum_tokens = 0
        cum_fee: int | None = 0
        steps: list[StepRecord] = []

        for expected_seq, raw_step in enumerate(raw_steps, start=1):
            step, prior_best, latest_node, prev_stale, cum_tokens, cum_fee = _validate_step(
                route_id, expected_seq, raw_step, visible, scores, prior_best,
                latest_node, prev_stale, cum_tokens, cum_fee,
            )
            steps.append(step)
            outcomes[step.outcome] += 1

        last = steps[-1]
        started.append(RouteRecord(
            route_id=route_id,
            task=task,
            repeat=repeat,
            group=group,
            strategy=strategy,
            steps=tuple(steps),
            total_requests=len(steps),
            total_tokens=cum_tokens,
            total_fee=cum_fee,
            final_best=last.best,
            final_g=last.best_g,
            improved=last.best != "n0",
        ))

    total_requests = sum(r.total_requests for r in started)
    total_tokens = sum(r.total_tokens for r in started)
    all_have_fee = all(r.total_fee is not None for r in started)
    total_fee = sum(r.total_fee for r in started if r.total_fee is not None) if (started and all_have_fee) else (
        0 if not started else None
    )

    canonical_digest = digest(raw)
    return SnapshotData(
        source_format=SOURCE_FORMAT,
        source_label=source_label,
        source_sha256=source_sha256,
        snapshot_sha256=canonical_digest,
        planned_slots=len(started) + len(not_started),
        started_routes=tuple(started),
        not_started_slots=tuple(not_started),
        total_requests=total_requests,
        total_tokens=total_tokens,
        total_fee=total_fee,
        outcome_counts=dict(outcomes),
    )


def load_snapshot(path: Path) -> SnapshotData:
    """Load and strictly validate a snapshot from an HTML gallery or JSON file."""
    if not path.is_file():
        raise ValueError(f"snapshot file not found: {path.name}")
    raw_bytes = path.read_bytes()
    file_digest = sha256(raw_bytes).hexdigest()
    label = _safe_source_label(path)

    if path.suffix.lower() in (".html", ".htm"):
        try:
            html_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("snapshot HTML must be valid UTF-8") from exc
        json_text = extract_snapshot_html(html_text)
        raw_obj = decode_json(json_text.encode("utf-8"))
    else:
        raw_obj = decode_json(raw_bytes)

    return parse_snapshot(raw_obj, source_label=label, source_sha256=file_digest)


# ---------- Layer 3: Prefix-Only Early Stopping Engine ----------

@dataclass(frozen=True)
class StoppingPolicy:
    id: str
    label: str
    csv_label: str
    description: str
    max_requests: int | None = None
    patience: int | None = None

    def __post_init__(self) -> None:
        if not _is_nonempty_str(self.id) or not _is_nonempty_str(self.label):
            raise ValueError("policy id and label must be non-empty strings")
        if self.max_requests is not None and (not _is_strict_int(self.max_requests) or self.max_requests < 1):
            raise ValueError("max_requests must be a positive integer")
        if self.patience is not None and (not _is_strict_int(self.patience) or self.patience < 1):
            raise ValueError("patience must be a positive integer")


DEFAULT_POLICIES: tuple[StoppingPolicy, ...] = (
    StoppingPolicy(
        id="full",
        label="完整历史",
        csv_label="完整记录",
        description="保留每条已启动路线的全部历史请求，作为所有早停策略的对照基准。",
    ),
    StoppingPolicy(
        id="max_5",
        label="最多 5 次",
        csv_label="最多五次",
        description="每条已启动路线最多保留前 5 次请求；自然提前结束的短路线不补齐。",
        max_requests=5,
    ),
    StoppingPolicy(
        id="max_4",
        label="最多 4 次",
        csv_label="最多四次",
        description="每条已启动路线最多保留前 4 次请求；用于评估更早截断带来的性能损失。",
        max_requests=4,
    ),
    StoppingPolicy(
        id="stale_2",
        label="连续 2 次未更新最佳",
        csv_label="连续两次未换最佳",
        description="连续 2 次请求未更新最佳节点时立即停止，保留触发停止的该次请求。",
        patience=2,
    ),
    StoppingPolicy(
        id="stale_3",
        label="连续 3 次未更新最佳",
        csv_label="连续三次未换最佳",
        description="连续 3 次请求未更新最佳节点时立即停止，保留触发停止的该次请求。",
        patience=3,
    ),
)


@dataclass(frozen=True)
class RouteReplay:
    policy_id: str
    policy_label: str
    route_id: str
    task: str | None
    repeat: int | None
    strategy: str | None
    stop_requests: int
    full_requests: int
    saved_requests: int
    stop_tokens: int
    full_tokens: int
    saved_tokens: int
    stop_fee: int | None
    full_fee: int | None
    saved_fee: int | None
    stop_best: str
    full_best: str
    stop_best_g: float
    full_best_g: float
    relative_g_loss: float
    same_best: bool
    stop_reason: str
    early_stopped: bool
    truncated_step_seqs: tuple[int, ...]
    truncated_nodes: tuple[str, ...]
    truncated_backtracks: tuple[int, ...]
    missed_best_updates: int


@dataclass(frozen=True)
class PolicyReplay:
    policy: StoppingPolicy
    planned_slots: int
    started_routes: int
    not_started_slots: int
    requests: int
    full_requests: int
    saved_requests: int
    saved_requests_ratio: float
    tokens: int
    full_tokens: int
    saved_tokens: int
    saved_tokens_ratio: float
    fee_micro_cny: int | None
    full_fee_micro_cny: int | None
    saved_fee_micro_cny: int | None
    same_best_count: int
    same_best_rate: float | None
    changed_routes_count: int
    mean_relative_g_loss: float | None
    max_relative_g_loss: float | None
    worst_route_id: str | None
    early_stopped_routes: int
    truncated_steps_total: int
    truncated_nodes_total: int
    truncated_backtracks_total: int
    routes: dict[str, RouteReplay]


@dataclass(frozen=True)
class StoppingReport:
    snapshot: SnapshotData
    policies: tuple[PolicyReplay, ...]


def select_prefix(steps: Sequence[StepRecord], policy: StoppingPolicy) -> tuple[int, str]:
    """Prefix-only causal stopping decision. Never inspects steps beyond the current index."""
    stale = 0
    count = 0
    for step in steps:
        count += 1
        stale = 0 if step.best != step.prior_best else stale + 1
        hit_cap = policy.max_requests is not None and count >= policy.max_requests
        hit_stale = policy.patience is not None and stale >= policy.patience
        if hit_cap and hit_stale:
            return count, "max_requests_and_stale"
        if hit_cap:
            return count, "max_requests"
        if hit_stale:
            return count, "stale_patience"
    return count, "natural_end"


def replay_route(route: RouteRecord, policy: StoppingPolicy) -> RouteReplay:
    """Replay one started route under one policy, comparing retrospectively after truncation."""
    stop_requests, stop_reason = select_prefix(route.steps, policy)
    kept = route.steps[:stop_requests]
    dropped = route.steps[stop_requests:]
    last = kept[-1]

    stop_tokens = sum(step.tokens for step in kept)
    stop_fee = sum(step.fee for step in kept if step.fee is not None) if route.total_fee is not None else None
    stop_best = last.best
    stop_best_g = last.best_g
    full_best = route.final_best
    full_best_g = route.final_g
    same_best = stop_best == full_best
    relative_g_loss = 1.0 - (stop_best_g / full_best_g)

    return RouteReplay(
        policy_id=policy.id,
        policy_label=policy.label,
        route_id=route.route_id,
        task=route.task,
        repeat=route.repeat,
        strategy=route.strategy,
        stop_requests=stop_requests,
        full_requests=route.total_requests,
        saved_requests=route.total_requests - stop_requests,
        stop_tokens=stop_tokens,
        full_tokens=route.total_tokens,
        saved_tokens=route.total_tokens - stop_tokens,
        stop_fee=stop_fee,
        full_fee=route.total_fee,
        saved_fee=(route.total_fee - stop_fee) if (route.total_fee is not None and stop_fee is not None) else None,
        stop_best=stop_best,
        full_best=full_best,
        stop_best_g=stop_best_g,
        full_best_g=full_best_g,
        relative_g_loss=relative_g_loss,
        same_best=same_best,
        stop_reason=stop_reason,
        early_stopped=stop_requests < route.total_requests,
        truncated_step_seqs=tuple(s.seq for s in dropped),
        truncated_nodes=tuple(s.node for s in dropped if s.node is not None),
        truncated_backtracks=tuple(s.seq for s in dropped if s.back),
        missed_best_updates=sum(1 for s in dropped if s.best_changed),
    )


def replay_snapshot(
    snapshot: SnapshotData,
    policies: Sequence[StoppingPolicy] = DEFAULT_POLICIES,
) -> StoppingReport:
    """Evaluate all stopping policies over every started route in a validated snapshot."""
    policy_list = tuple(policies)
    if not policy_list:
        raise ValueError("at least one stopping policy is required")
    if len({p.id for p in policy_list}) != len(policy_list):
        raise ValueError("duplicate stopping policy id")

    results: list[PolicyReplay] = []
    started = snapshot.started_routes
    started_count = len(started)

    for policy in policy_list:
        route_map = {route.route_id: replay_route(route, policy) for route in started}
        replays = list(route_map.values())

        requests = sum(r.stop_requests for r in replays)
        saved_requests = snapshot.total_requests - requests
        saved_requests_ratio = (saved_requests / snapshot.total_requests) if snapshot.total_requests else 0.0

        tokens = sum(r.stop_tokens for r in replays)
        saved_tokens = snapshot.total_tokens - tokens
        saved_tokens_ratio = (saved_tokens / snapshot.total_tokens) if snapshot.total_tokens else 0.0

        if snapshot.total_fee is not None:
            fee = sum(r.stop_fee for r in replays if r.stop_fee is not None)
            saved_fee: int | None = snapshot.total_fee - fee
        else:
            fee = None
            saved_fee = None

        same_best_count = sum(1 for r in replays if r.same_best)
        changed_count = started_count - same_best_count
        same_best_rate = (same_best_count / started_count) if started_count else None
        mean_loss = (sum(r.relative_g_loss for r in replays) / started_count) if started_count else None
        if replays:
            worst = max(replays, key=lambda r: (r.relative_g_loss, -r.stop_requests))
            max_loss: float | None = worst.relative_g_loss
            worst_route_id: str | None = worst.route_id if worst.relative_g_loss > 0 else None
        else:
            max_loss = None
            worst_route_id = None

        results.append(PolicyReplay(
            policy=policy,
            planned_slots=snapshot.planned_slots,
            started_routes=started_count,
            not_started_slots=len(snapshot.not_started_slots),
            requests=requests,
            full_requests=snapshot.total_requests,
            saved_requests=saved_requests,
            saved_requests_ratio=saved_requests_ratio,
            tokens=tokens,
            full_tokens=snapshot.total_tokens,
            saved_tokens=saved_tokens,
            saved_tokens_ratio=saved_tokens_ratio,
            fee_micro_cny=fee,
            full_fee_micro_cny=snapshot.total_fee,
            saved_fee_micro_cny=saved_fee,
            same_best_count=same_best_count,
            same_best_rate=same_best_rate,
            changed_routes_count=changed_count,
            mean_relative_g_loss=mean_loss,
            max_relative_g_loss=max_loss,
            worst_route_id=worst_route_id,
            early_stopped_routes=sum(1 for r in replays if r.early_stopped),
            truncated_steps_total=sum(len(r.truncated_step_seqs) for r in replays),
            truncated_nodes_total=sum(len(r.truncated_nodes) for r in replays),
            truncated_backtracks_total=sum(len(r.truncated_backtracks) for r in replays),
            routes=route_map,
        ))

    return StoppingReport(snapshot=snapshot, policies=tuple(results))


# ---------- Layer 4: Structured Serialization, CSV, HTML & Export ----------

def _step_to_dict(step: StepRecord) -> dict:
    return {
        "seq": step.seq,
        "event": step.event,
        "outcome": step.outcome,
        "tokens": step.tokens,
        "cumulative_tokens": step.cumulative_tokens,
        "fee": step.fee,
        "cumulative_fee": step.cumulative_fee,
        "node": step.node,
        "parent": step.parent,
        "latest": step.latest,
        "back": step.back,
        "reused": step.reused,
        "g": step.g,
        "pair": list(step.pair) if step.pair is not None else None,
        "loads": list(step.loads) if step.loads is not None else None,
        "expected": step.expected,
        "actual": step.actual,
        "prior_best": step.prior_best,
        "prior_best_g": step.prior_best_g,
        "best": step.best,
        "best_g": step.best_g,
        "best_changed": step.best_changed,
        "stale_count": step.stale_count,
    }


def _route_replay_to_dict(item: RouteReplay) -> dict:
    return {
        "record_kind": "simulated_prefix_truncation",
        "policy_id": item.policy_id,
        "policy_label": item.policy_label,
        "route_id": item.route_id,
        "task": item.task,
        "repeat": item.repeat,
        "strategy": item.strategy,
        "stop_requests": item.stop_requests,
        "full_requests": item.full_requests,
        "saved_requests": item.saved_requests,
        "stop_tokens": item.stop_tokens,
        "full_tokens": item.full_tokens,
        "saved_tokens": item.saved_tokens,
        "stop_fee": item.stop_fee,
        "full_fee": item.full_fee,
        "saved_fee": item.saved_fee,
        "stop_best": item.stop_best,
        "full_best": item.full_best,
        "stop_best_g": item.stop_best_g,
        "full_best_g": item.full_best_g,
        "relative_g_loss": item.relative_g_loss,
        "same_best": item.same_best,
        "stop_reason": item.stop_reason,
        "early_stopped": item.early_stopped,
        "truncated_step_seqs": list(item.truncated_step_seqs),
        "truncated_nodes": list(item.truncated_nodes),
        "truncated_backtracks": list(item.truncated_backtracks),
        "missed_best_updates": item.missed_best_updates,
    }


def _build_spotlight(report: StoppingReport) -> dict | None:
    target = next((r for r in report.snapshot.started_routes if r.route_id == "D03-2C"), None)
    if target is None:
        return None
    backtrack_win = next((s for s in reversed(target.steps) if s.back and s.best_changed), None)
    if backtrack_win is None:
        backtrack_win = next((s for s in reversed(target.steps) if s.best_changed), target.steps[-1])
    comparisons = []
    for pr in report.policies:
        rr = pr.routes["D03-2C"]
        comparisons.append({
            "policy_id": pr.policy.id,
            "policy_label": pr.policy.label,
            "stop_requests": rr.stop_requests,
            "stop_tokens": rr.stop_tokens,
            "saved_tokens": rr.saved_tokens,
            "stop_best": rr.stop_best,
            "stop_best_g": rr.stop_best_g,
            "same_best": rr.same_best,
            "relative_g_loss": rr.relative_g_loss,
            "preserves_breakthrough": rr.stop_requests >= backtrack_win.seq,
            "truncated_step_seqs": list(rr.truncated_step_seqs),
        })
    return {
        "route_id": target.route_id,
        "task": target.task,
        "repeat": target.repeat,
        "strategy": target.strategy,
        "breakthrough_step": backtrack_win.seq,
        "breakthrough_node": backtrack_win.node,
        "breakthrough_parent": backtrack_win.parent,
        "breakthrough_from_latest": backtrack_win.latest,
        "breakthrough_g": backtrack_win.best_g,
        "prior_best": backtrack_win.prior_best,
        "prior_best_g": backtrack_win.prior_best_g,
        "policies": comparisons,
    }


def report_to_dict(report: StoppingReport) -> dict:
    """Convert a StoppingReport to its portable, JSON-serializable schema."""
    snap = report.snapshot
    improved_routes = sum(1 for r in snap.started_routes if r.improved)
    unimproved_routes = len(snap.started_routes) - improved_routes

    policies_payload = []
    matrix_payload = []
    for pr in report.policies:
        route_rows = [_route_replay_to_dict(pr.routes[r.route_id]) for r in snap.started_routes]
        matrix_payload.extend(route_rows)
        policies_payload.append({
            "id": pr.policy.id,
            "label": pr.policy.label,
            "csv_label": pr.policy.csv_label,
            "description": pr.policy.description,
            "max_requests": pr.policy.max_requests,
            "patience": pr.policy.patience,
            "planned_slots": pr.planned_slots,
            "started_routes": pr.started_routes,
            "not_started_slots": pr.not_started_slots,
            "requests": pr.requests,
            "full_requests": pr.full_requests,
            "saved_requests": pr.saved_requests,
            "saved_requests_ratio": pr.saved_requests_ratio,
            "tokens": pr.tokens,
            "full_tokens": pr.full_tokens,
            "saved_tokens": pr.saved_tokens,
            "saved_tokens_ratio": pr.saved_tokens_ratio,
            "fee_micro_cny": pr.fee_micro_cny,
            "full_fee_micro_cny": pr.full_fee_micro_cny,
            "saved_fee_micro_cny": pr.saved_fee_micro_cny,
            "same_best_count": pr.same_best_count,
            "same_best_rate": pr.same_best_rate,
            "changed_routes_count": pr.changed_routes_count,
            "mean_relative_g_loss": pr.mean_relative_g_loss,
            "max_relative_g_loss": pr.max_relative_g_loss,
            "worst_route_id": pr.worst_route_id,
            "early_stopped_routes": pr.early_stopped_routes,
            "truncated_steps_total": pr.truncated_steps_total,
            "truncated_nodes_total": pr.truncated_nodes_total,
            "truncated_backtracks_total": pr.truncated_backtracks_total,
            "routes": {r["route_id"]: r for r in route_rows},
        })

    routes_payload = [
        {
            "record_kind": "actual_history",
            "route_id": r.route_id,
            "task": r.task,
            "repeat": r.repeat,
            "group": r.group,
            "strategy": r.strategy,
            "status": r.status,
            "improved": r.improved,
            "total_requests": r.total_requests,
            "total_tokens": r.total_tokens,
            "total_fee": r.total_fee,
            "final_best": r.final_best,
            "final_g": r.final_g,
            "steps": [_step_to_dict(s) for s in r.steps],
        }
        for r in snap.started_routes
    ]

    not_started_payload = [
        {
            "record_kind": "not_started_slot",
            "route_id": slot.route_id,
            "task": slot.task,
            "repeat": slot.repeat,
            "group": slot.group,
            "strategy": slot.strategy,
            "status": slot.status,
            "reason": slot.reason,
            "control_loads": (
                [{"median": c.median, "iqr": c.iqr, "passed": c.passed} for c in slot.control_loads]
                if slot.control_loads is not None else None
            ),
        }
        for slot in snap.not_started_slots
    ]

    return {
        "schema": SCHEMA_VERSION,
        "evidence_scope": EVIDENCE_SCOPE,
        "disclaimer": (
            "离线历史前缀回放：所有指标仅基于快照中已发生的历史前缀重算，"
            "未发起新模型请求或新性能测量；不能据此直接断言重新搜索会获得相同节省或表现。"
        ),
        "source": {
            "format": snap.source_format,
            "label": snap.source_label,
            "source_sha256": snap.source_sha256,
            "snapshot_sha256": snap.snapshot_sha256,
        },
        "overview": {
            "planned_slots": snap.planned_slots,
            "started_routes": len(snap.started_routes),
            "not_started_slots": len(snap.not_started_slots),
            "improved_routes": improved_routes,
            "unimproved_started_routes": unimproved_routes,
            "total_requests": snap.total_requests,
            "total_tokens": snap.total_tokens,
            "total_fee_micro_cny": snap.total_fee,
            "outcome_counts": snap.outcome_counts,
        },
        "policies": policies_payload,
        "routes": routes_payload,
        "not_started": not_started_payload,
        "matrix": matrix_payload,
        "spotlight": _build_spotlight(report),
    }


def _safe_json_embed(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (
        raw.replace("&", r"\u0026")
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
        .replace("\u2028", r"\u2028")
        .replace("\u2029", r"\u2029")
    )


def render_html(report: StoppingReport) -> str:
    """Render a standalone, zero-external-request interactive HTML report."""
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    payload = report_to_dict(report)
    embedded = _safe_json_embed(payload)
    if "EVOLAB_STOPPING_PAYLOAD" not in template:
        raise ValueError("stopping HTML template is missing payload placeholder")
    return template.replace("EVOLAB_STOPPING_PAYLOAD", embedded, 1)


CSV_COLUMNS = (
    "policy_id",
    "policy_label",
    "csv_label",
    "route_id",
    "task",
    "repeat",
    "strategy",
    "stop_requests",
    "full_requests",
    "saved_requests",
    "stop_tokens",
    "full_tokens",
    "saved_tokens",
    "stop_best",
    "full_best",
    "stop_best_g",
    "full_best_g",
    "relative_g_loss",
    "same_best",
    "stop_reason",
    "truncated_steps",
    "missed_best_updates",
)


def _write_routes_csv(path: Path, report: StoppingReport) -> None:
    policy_lookup = {pr.policy.id: pr.policy for pr in report.policies}
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(CSV_COLUMNS)
        for route in report.snapshot.started_routes:
            for pr in report.policies:
                row = pr.routes[route.route_id]
                policy = policy_lookup[row.policy_id]
                writer.writerow([
                    row.policy_id,
                    row.policy_label,
                    policy.csv_label,
                    row.route_id,
                    row.task or "",
                    "" if row.repeat is None else row.repeat,
                    row.strategy or "",
                    row.stop_requests,
                    row.full_requests,
                    row.saved_requests,
                    row.stop_tokens,
                    row.full_tokens,
                    row.saved_tokens,
                    row.stop_best,
                    row.full_best,
                    row.stop_best_g,
                    row.full_best_g,
                    row.relative_g_loss,
                    int(row.same_best),
                    row.stop_reason,
                    len(row.truncated_step_seqs),
                    row.missed_best_updates,
                ])


def export(
    snapshot_path: Path,
    out_dir: Path,
    policies: Sequence[StoppingPolicy] = DEFAULT_POLICIES,
) -> dict:
    """Validate snapshot, compute offline stopping replay, and export summary.json, routes.csv, report.html."""
    if out_dir.exists():
        raise ValueError("output directory already exists")
    resolved_snap = snapshot_path.resolve()
    resolved_out = out_dir.resolve()
    if resolved_out == resolved_snap.parent or resolved_snap.is_relative_to(resolved_out):
        raise ValueError("refusing to write inside or over the snapshot source directory")
    if resolved_snap.parent.name == "docs" and resolved_out.is_relative_to(resolved_snap.parent):
        raise ValueError("refusing to write inside docs directory")

    # Validate and render completely in memory before touching the filesystem.
    snapshot = load_snapshot(snapshot_path)
    report = replay_snapshot(snapshot, policies)
    payload = report_to_dict(report)
    html = render_html(report)

    out_dir.mkdir(parents=True, exist_ok=False)
    write_once(out_dir / "summary.json", payload)
    _write_routes_csv(out_dir / "routes.csv", report)
    with (out_dir / "report.html").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(html)
    return payload
