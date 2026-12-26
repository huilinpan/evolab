"""The host owns task labels, expected values and verdicts."""
import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, computed_field, model_validator

Natural = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(gt=0)]


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Case(Contract):
    id: str
    events: tuple[tuple[Natural, Natural], ...]
    window: Positive
    expected: tuple[Natural, ...]

    @model_validator(mode="after")
    def valid_prefixes(self) -> Self:
        if len(self.expected) != len(self.events):
            raise ValueError("one answer per event required")
        if any(a[0] > b[0] for a, b in zip(self.events, self.events[1:])):
            raise ValueError("timestamps must be nondecreasing")
        return self


class TaskSpec(Contract):
    id: Literal["D01"]
    version: str
    entry: Literal["rolling_unique"]
    description: str
    seed: Natural
    random_count: Annotated[StrictInt, Field(ge=100, le=200)]
    examples: tuple[Case, ...]


class Candidate(Contract):
    id: str
    source: str

    @computed_field
    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()


class ExecutionResult(Contract):
    status: Literal["ok", "syntax_error", "runtime_error", "timeout",
                    "memory_limit", "output_limit", "protocol_error", "runner_unavailable"]
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None
    container: str = ""
    cleanup_verified: bool = False

    @classmethod
    def from_archive(cls, raw: object) -> Self:
        # Defaults serve the live transport only. A stored record must be complete.
        if not isinstance(raw, dict) or set(raw) != set(cls.model_fields):
            raise ValueError("incomplete execution evidence")
        result = cls.model_validate(raw, strict=True)
        if result.status != "runner_unavailable" and not result.container.strip():
            raise ValueError("missing container identity")
        if result.status == "ok" and result.returncode != 0:
            raise ValueError("successful transport requires exit code zero")
        return result


def validate_environment(env: dict, *, dual: bool) -> None:
    if env.get("status") not in ("ready", "runner_unavailable"):
        raise ValueError("invalid runner status")
    keys = ["wall_seconds", "stream_bytes"]
    if dual or "protocol_bytes" in env:
        keys.append("protocol_bytes")
    for key in keys:
        if type(env.get(key)) is not int or env[key] <= 0:
            raise ValueError(f"missing or invalid environment.{key}")
    if "probe_container" in env or "probe_cleanup_verified" in env:
        if (not isinstance(env.get("probe_container"), str) or not env["probe_container"].strip()
                or type(env.get("probe_cleanup_verified")) is not bool
                or (env["status"] == "ready" and not env["probe_cleanup_verified"])):
            raise ValueError("invalid probe cleanup evidence")


class Verdict(Contract):
    status: Literal["eligible", "wrong_answer", "invalid_type", "input_mutated",
                    "syntax_error", "runtime_error", "timeout", "memory_limit",
                    "output_limit", "protocol_error", "runner_unavailable"]
    case_id: str | None = None
    index: int | None = None
    detail: str = ""
    actual: object = None
