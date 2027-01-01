"""Explicit per-role routes for the typed pipeline, with no automatic provider fallback."""
import re
from time import monotonic
from typing import Literal

from pydantic import Field

from evolab.contracts import Contract, digest
from evolab.evidence import decode_json
from evolab.generation import local_transport as transport
from evolab.generation.generated_tree import sha
from evolab.generation.imports import read_file
from evolab.generation.local_transport import exchange
from evolab.generation.pipeline_provider import PipelineProvider, model_identity, proposal_request, read_replay
from evolab.generation.proposals import ProposalError
from evolab.project_import import MATERIAL

TAPED = {"replay","cloud_mock"}
LOOPBACK = {"local_fixture","local_service"}
SIMULATED = {"cloud_mock","local_fixture"}
ACTIONS = {"generate","repair","search"}
HOST_PATH = re.compile(r"(?i)(?:\b[a-z]:[\\/]|/(?:home|users|root)/|(?:authorization|bearer)\s*[:=]\s*\S+)")


def sensitive(value):
    if isinstance(value,str):
        return bool(MATERIAL.search(value) or HOST_PATH.search(value))
    if isinstance(value,dict):
        return any(sensitive(k) or MATERIAL.search(k+":") or k.casefold()=="authorization"
                   or sensitive(v) for k,v in value.items())
    if isinstance(value,list):
        return any(sensitive(v) for v in value)
    return False


class Role(Contract):
    kind: Literal["local_service","local_fixture","local_model","replay","cloud_mock"]
    model: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$")
    max_calls: int = Field(ge=1,le=64)
    port: int | None = Field(default=None,ge=1024,le=65535)
    fixture_credential: bool = False


class Policy(Contract):
    version: int = Field(ge=1,le=1)
    plan: Literal["rules","user_spec","confirmed_plan"]
    roles: dict[str,Role]
    max_tokens: int = Field(ge=1,le=8192)
    output_budget: int = Field(ge=1,le=524288)
    timeout_seconds: int = Field(ge=1,le=120)


def validate(raw, plan, repair, search):
    try:
        policy = Policy.model_validate(raw,strict=True)
        expected = {"generate"}
        if repair:
            expected.add("repair")
        if search:
            expected.add("search")
        if policy.plan!=plan or set(policy.roles)!=expected:
            raise ValueError
        for role in policy.roles.values():
            if ((role.kind in LOOPBACK)!=(role.port is not None)
                    or role.kind!="cloud_mock" and role.fixture_credential
                    or role.model.lower().startswith(("sk-","ghp_","github_pat_"))):
                raise ValueError
        return policy.model_dump(exclude_none=True)
    except (ValueError,TypeError,RecursionError):
        # Never emit a validation exception containing raw user data.
        raise ValueError("invalid model routing policy") from None


def runtime(policy, local_port, model):
    ports = {r["port"] for r in policy["roles"].values() if r["kind"] in LOOPBACK}
    if ports!=({local_port} if local_port is not None else set()):
        raise ValueError("specify only the approved loopback --local-port on start and resume")
    needs_model = any(r["kind"]=="local_model" for r in policy["roles"].values())
    if needs_model!=(model is not None):
        raise ValueError("model_unavailable" if needs_model else "unexpected local model")
    try:
        return model_identity(model) if model is not None else None
    except OSError:
        raise ValueError("model_unavailable") from None


def freeze(args,spec):
    try:
        raw = decode_json(read_file(args.routes,16384).encode())
    except (OSError,ValueError,RecursionError):
        raise ValueError("invalid model routing file") from None
    origin = "rules" if args.requirement is not None else "confirmed_plan" if args.from_plan else "user_spec"
    policy = validate(raw,origin,args.auto_repair,args.search)
    identity = runtime(policy,args.local_port,args.local_model)
    needs_tape = any(r["kind"] in TAPED for r in policy["roles"].values())
    if needs_tape!=(args.replay is not None):
        raise ValueError("provide --replay only for recorded roles")
    try:
        tape = read_replay(args.replay,spec) if needs_tape else None
    except (OSError,ValueError,RecursionError):
        raise ValueError("replay_miss") from None
    if sensitive(spec.model_dump()) or sensitive(tape):
        raise ValueError("sensitive routing input")
    data = dict(policy=policy,local_model=identity,recording=tape)
    return dict(origin="routed",sha256=digest(data),**data)


def policy_for(config):
    frozen = config["provider"]
    data = {key:frozen[key] for key in ("policy","local_model","recording")}
    origin = "rules" if config["confirmation_required"] else "confirmed_plan" if config["approved"] else "user_spec"
    policy = validate(data["policy"],origin,config["repair"],config["search"])
    kinds = {r["kind"] for r in policy["roles"].values()}
    if (digest(frozen)!=digest(dict(origin="routed",sha256=digest(data),**data))
            or digest(data["policy"])!=digest(policy)
            or bool(kinds&TAPED)!=(data["recording"] is not None)
            or ("local_model" in kinds)!=(data["local_model"] is not None)):
        raise ValueError("routing binding changed")
    return policy


def reserved(policy,rows):
    total = 0
    for row in rows:
        if row["stage"] in ACTIONS and policy["roles"][row["stage"]]["kind"]!="replay":
            usage = transport.usage_fields(row["usage"],policy["max_tokens"])
            total += (usage or {}).get("completion_tokens",policy["max_tokens"])
    return total


def denied(policy,stage,rows):
    role = policy["roles"][stage]
    if role["kind"]=="cloud_mock" and not role["fixture_credential"]:
        return "missing_credential"
    if sum(row["stage"]==stage for row in rows)>=role["max_calls"]:
        return "route_limit"
    if role["kind"]!="replay" and reserved(policy,rows)+policy["max_tokens"]>policy["output_budget"]:
        return "output_budget_exhausted"
    return None


def recorded(frozen,index,action,parent):
    steps = frozen["recording"]["steps"]
    if index>=len(steps):
        raise ProposalError("replay_miss")
    item = steps[index]
    if item["operation"]!=action or item["parent_sha256"]!=parent:
        raise ProposalError("replay_miss")
    return item["response"]


def metadata(frozen,run_id,attempt,index,request,parent):
    policy = frozen["policy"]
    action = request["operation"]
    role = policy["roles"][action]
    return dict(provider_sha256=frozen["sha256"],provider=role["kind"],origin=role["kind"],
                model=role["model"],protocol_version=4,prompt_sha256=digest(PipelineProvider.system),
                run_id=run_id,call_id=run_id+"-"+attempt,slot=index,action=action,operation=action,
                parent_sha256=parent,request_sha256=digest(request),max_tokens=policy["max_tokens"],
                timeout_seconds=policy["timeout_seconds"])


class Router:
    def __init__(self,config,local_port,model):
        self.frozen = config["provider"]
        self.policy = policy_for(config)
        identity = runtime(self.policy,local_port,model)
        if identity!=self.frozen["local_model"]:
            raise ValueError("local model changed")
        self.local = PipelineProvider(identity,model) if identity else None
        self.tape_index = 0

    def preflight(self,stage,rows):
        # Cached steps never consume a second tape record. Interrupted retries keep their logical slot.
        self.tape_index = sum(r["stage"] in ACTIONS and r["status"]=="done"
                              and self.policy["roles"][r["stage"]]["kind"] in TAPED for r in rows)
        return denied(self.policy,stage,rows)

    def _send(self,request,call):
        kind,action = call["origin"],call["action"]
        if kind in TAPED:
            data = recorded(self.frozen,self.tape_index,action,call["parent_sha256"])
            call["replays"] = 1
            if kind=="replay":
                return data
        if kind=="local_model":
            self.local.timeout_seconds = call["timeout_seconds"]
            self.local.max_tokens = call["max_tokens"]
            before = self.local.stats["requests"]
            try:
                return self.local._infer(request,call)
            finally:
                call["requests"] = self.local.stats["requests"]-before
                call["runtime"] = self.local.stats.get("runtime")
                if self.local.stats["model_version"] not in (None,self.frozen["local_model"]["sha256"]):
                    raise ProposalError("model_unavailable")
        body = transport.payload(call["model"],request,call["max_tokens"])
        call["simulated_requests"] = int(kind in SIMULATED)
        if kind=="cloud_mock":
            raw = transport.simulate(body,data)
        elif kind in LOOPBACK:
            call["requests"] = int(kind=="local_service")
            port = self.policy["roles"][action]["port"]
            raw = exchange(port,body,call["timeout_seconds"],kind=="local_fixture")
        else:
            raise ProposalError("model_unavailable")
        return transport.parse_response(raw,call["model"],call["max_tokens"],call)

    def propose_step(self,index,spec,examples,action,parent,source,failure,ticket):
        request = proposal_request(index,spec,examples,action,source,failure)
        call = metadata(self.frozen,ticket.run_id,ticket.generation,index,request,parent)
        call.update(requests=0,replays=0,simulated_requests=0,usage=None)
        start = monotonic()
        try:
            if sensitive(request):
                raise ProposalError("sensitive_input")
            raw = self._send(request,call)
            if monotonic()-start>call["timeout_seconds"]:
                raise TimeoutError
            call["usage"] = transport.usage_fields(call["usage"],call["max_tokens"])
            candidate = PipelineProvider._source(raw)
            if sensitive(candidate):
                raise ValueError("sensitive reply")
            call.update(status="proposed",source_sha256=sha(candidate))
        except TimeoutError:
            call["status"] = "timeout"
        except ProposalError as exc:
            call["status"] = "timeout" if isinstance(exc.__cause__,TimeoutError) else str(exc)
        except ConnectionRefusedError:
            call["status"] = "model_unavailable"
        except OSError:
            call["status"] = "model_error"
        except (TypeError,ValueError,KeyError,RecursionError,OverflowError):
            call["status"] = "invalid_response"
        try:
            call["usage"] = transport.usage_fields(call["usage"],call["max_tokens"])
        except ValueError:
            call["usage"] = None
            call["status"] = "invalid_response"
        call["elapsed_ms"] = round((monotonic()-start)*1000)
        result = dict(cost=call,usage=call["usage"])
        if call["status"]=="proposed":
            result["source"] = candidate
        else:
            result["error"] = call["status"]
            if call["status"]=="timeout":
                result["timed_out"] = True
        return result
