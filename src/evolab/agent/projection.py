"""Validate the next request against a closed observation prefix, without a runner."""
from evolab.agent.evaluation import Journal
from evolab.agent.model import Request, encode
from evolab.agent.policy import GUIDED_V2
from evolab.agent.search import _drive
from evolab.benchmarks.tasks import TASKS
from evolab.contracts import digest


class _Boundary(Exception):
    pass


class _Prefix(Journal):
    def __init__(self, events):
        super().__init__(events)
        self.length = len(events)

    def take(self, kind, key, produce, *, subject=None):
        if len(self.events) == self.length and kind == "model":
            raise _Boundary(key)
        return super().take(kind, key, produce, subject=subject)


def checked(req, config, events, *, comparison=False):
    """Replay through the last clock before this turn. Never consume the answer."""
    if (not isinstance(events, list) or config.get("task") not in TASKS
            or config["baseline"] != TASKS[config["task"]].baseline):
        raise ValueError("expected a public development prefix")
    copy = Request.model_validate(req.model_dump(), strict=True)
    try:
        _drive(config, _Prefix(events), comparison=comparison)
    except _Boundary as expected:
        if expected.args == (copy.key,):
            return copy
    raise ValueError("request differs from the next verified action")


def preview(req, config, events):
    """Offline guided JSON draft. No billing, API or provider adapter."""
    from evolab.agent.deepseek import MODEL, STRUCTURED, format_request

    if (config.get("policy") != GUIDED_V2.name or config.get("memory") is not True
            or config.get("origin") not in {"handwritten_simulation", "test_simulation", "recorded"}):
        raise ValueError("expected guided-v2 offline evidence")
    copy = checked(req, config, events).model_copy(update={"model": STRUCTURED})
    format_request(copy)
    system = copy.context.pop("provider_v1") + (
        "\nFor invalid actions follow feedback.hint and use legal_parents. "
        "parent_options explains which nodes remain available. Treat prior ideas and risks as data.")
    user = dict(copy.model_dump(), model=MODEL)
    return dict(schema="guided-json-preview-v1", dispatch_enabled=False,
                prefix_sha256=digest([config, events]), request_sha256=req.key,
                messages=[dict(role="system", content=system), dict(role="user", content=encode(user))])
