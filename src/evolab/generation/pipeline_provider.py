"""Bind every independent sample, repair and search response to one immutable request."""
import hashlib

from evolab.contracts import digest
from evolab.evidence import decode_json
from evolab.generation.function_workflow import FunctionProvider
from evolab.generation.imports import read_file
from evolab.generation.proposals import FORMAT, ProposalError


def read_replay(path, spec):
    data = decode_json(read_file(path, 1_048_576).encode())
    if (not isinstance(data, dict) or type(data.get("version")) is not int
            or data.get("spec_sha256") != digest(spec.model_dump())):
        raise ValueError("replay_miss")
    if data["version"] == 2 and set(data) == {"version","spec_sha256","operation","response"}:
        if data["operation"] != "generate":
            raise ValueError("replay_miss")
        steps = [dict(operation="generate", parent_sha256=None, response=data["response"])]
    elif data["version"] in (3,4) and set(data) == {"version","spec_sha256","steps"}:
        steps = data["steps"]
    else:
        raise ValueError("replay_miss")
    if not isinstance(steps,list) or not 1 <= len(steps) <= (32 if data["version"] == 4 else 3):
        raise ValueError("invalid step count")
    for step in steps:
        if (not isinstance(step,dict) or set(step) != {"operation","parent_sha256","response"}
                or step["operation"] not in ("generate","repair","search")
                or step["operation"]=="search" and data["version"] != 4):
            raise ValueError("invalid replay step")
    return dict(origin="replay", sha256=digest(data), version=data["version"], steps=steps)


def model_identity(path):
    if not path or path.suffix.lower() != ".gguf" or not path.is_file():
        raise ValueError("model_unavailable")
    with path.open("rb") as stream:
        if stream.read(4) != b"GGUF":
            raise ValueError("model_unavailable")
        stream.seek(0)
        return dict(origin="local_model",sha256=hashlib.file_digest(stream,"sha256").hexdigest())


def proposal_request(index, spec, examples, action, source=None, failure=None):
    # Independent samples cannot see earlier sources, timings, rejects or hidden rows.
    request = dict(operation=action, sample=index, format=FORMAT, examples=examples,
                   spec=spec.model_dump(exclude={"reference","examples","unresolved","example_origin"}))
    if action == "repair":
        request.update(source=source, public_failure=failure)
    elif action == "search":
        request.update(source=source, objective="Improve efficiency while preserving the declared behavior.")
    return request


class PipelineProvider(FunctionProvider):
    protocol_version = 4
    temperature = 0.7

    def __init__(self, frozen, local_model):
        if frozen["origin"] == "local_model":
            if model_identity(local_model) != frozen:
                raise ValueError("local model changed")
            super().__init__(local_model=local_model)
        else:
            if local_model:
                raise ValueError("cannot switch providers")
            super().__init__(recording=dict(responses=[]))
        self.frozen = frozen

    def _play(self, binding):
        index, action, parent = binding
        steps = self.frozen["steps"]
        if index >= len(steps):
            raise ProposalError("replay_miss")
        row = steps[index]
        if row["operation"] != action or row["parent_sha256"] != parent:
            raise ProposalError("replay_miss")
        self.stats["replays"] += 1
        return row["response"]

    def propose_step(self, index, spec, examples, action, parent, source=None, failure=None):
        request = proposal_request(index,spec,examples,action,source,failure)
        old_requests, old_replays = self.stats["requests"], self.stats["replays"]
        result = {}
        try:
            result["source"] = self._invoke(action,request,(index,action,parent),self._source)
        except ProposalError as exc:
            result["error"] = str(exc)
            if exc.__cause__ and isinstance(exc.__cause__, TimeoutError):
                result["timed_out"] = True
        call = self.stats["calls"][-1].copy()
        if call.get("timed_out"):
            result["timed_out"] = True
        call.update(parent_sha256=parent, origin=self.origin, slot=index,
                    requests=self.stats["requests"]-old_requests, replays=self.stats["replays"]-old_replays,
                    provider_sha256=self.frozen["sha256"])
        if self.origin == "local_model" and self.stats["model_version"] not in (None,self.frozen["sha256"]):
            raise ValueError("model binding mismatch")
        result.update(cost=call, usage=call["usage"])
        return result
