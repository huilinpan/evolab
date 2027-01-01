"""EV-P28. No real model, credential, external network or host execution of candidates."""
import hashlib
import json
import socket
from contextlib import closing

import pytest

from evolab.agent.pipeline_journal import Journal
from evolab.generation import model_routing as routing, pipeline_archive as archive
from evolab.generation.function_workflow import FunctionProvider
from test_general_repair import BAD, GOOD, sha
from test_open_generation import FIXTURES, fixture, read, write
from test_pipeline_cli import fake, recording, run

SPEC = FIXTURES/"runs.json"
TAPE = FIXTURES/"runs.replay.json"


def profile(kind, **extra):
    return dict(kind=kind,model="demo",max_calls=2,**extra)


def config(kind="replay", **extra):
    return dict(version=1,plan="user_spec",roles=dict(generate=profile(kind,**extra)),
                max_tokens=128,output_budget=256,timeout_seconds=5)


def start(root,cfg,*args,record=None,flags=()):
    path = write(root/"route.json",cfg)
    return run("--spec",SPEC,"--routes",path,"--out",root/"job",*args,
               *(["--replay",record] if record else []),*flags)


def reply(value=GOOD, **extra):
    row=dict(choices=[dict(finish_reason="stop",message=dict(role="assistant",content=json.dumps({"source":value})))],
             model="demo",usage=dict(prompt_tokens=21,completion_tokens=12,total_tokens=33))
    row.update(extra)
    return json.dumps(row).encode()


def key(folder):
    return hashlib.sha256((folder/"index.json").read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    def forbidden(*a,**k):
        pytest.fail("unexpected network")
    monkeypatch.setattr(socket,"create_connection",forbidden)
    monkeypatch.setattr(socket.socket,"connect",forbidden)


def test_mixed_sources_confirmation_repair_search_verify_and_resume(tmp_path,fake,monkeypatch):
    cfg=config()
    cfg["plan"]="rules"
    cfg["roles"].update(repair=profile("local_fixture",port=8172),
                        search=profile("cloud_mock",fixture_credential=True))
    path=write(tmp_path/"routes.json",cfg)
    tape=recording(tmp_path,[("generate",None,BAD),("search",GOOD,GOOD+"\n")])
    job=tmp_path/"run"
    sent=[]
    def exchange(port,payload,timeout,fixture):
        assert (port,timeout,fixture)==(8172,5,True)
        sent.append(json.loads(payload))
        return reply()
    monkeypatch.setattr(routing,"exchange",exchange)
    assert run("--requirement",fixture("runs")["requirement"],"--routes",path,"--replay",tape,
               "--local-port",8172,"--out",job,"--auto-repair","--search",1)==0
    assert not sent and not fake
    token=read(job/"plan")["plan_sha256"]
    assert run("--resume",job,"--local-port",8172,"--confirm","0"*64)==2 and not sent
    assert run("--resume",job,"--local-port",8172,"--confirm",token,"--pause-after",1)==0
    assert not sent and not (job/"index.json").exists()
    path.write_text("{}")
    tape.write_text("{}")
    for flags in [(),("--local-port",8173),("--routes",path),("--replay",TAPE)]:
        assert run("--resume",job,*flags)==2 and not sent
    assert run("--resume",job,"--local-port",8172)==0
    assert len(sent)==1
    request=json.loads(sent[0]["messages"][1]["content"])
    assert request["operation"]=="repair" and request["source"]==BAD
    assert request["public_failure"]["reproduced"]
    assert not {"reference","unresolved","example_origin","examples"} & set(request["spec"])
    assert not {"holdout","tests","private","timing","routes","cost"} & set(request)
    report=read(job,"report.json")
    assert report["baseline"]=="n1" and report["ledger"]["spent"]==4
    assert report["routing"]["plan"]=="rules"
    assert report["requests"]==0 and report["replays"]==2
    assert report["routing"]["simulated_requests"]==2
    assert report["routing"]["output_reserved"]==140
    assert [r["origin"] for r in report["calls"]]==["replay","local_fixture","cloud_mock"]
    assert report["calls"][1]["parent_sha256"]==sha(BAD)
    assert report["calls"][2]["parent_sha256"]==sha(GOOD)
    text=(job/"report.md").read_text("utf8")
    assert "模拟" in text and "local_fixture" in text and "cloud_mock" in text
    assert run("--verify",job,"--expect",key(job))==0 and len(sent)==1
    assert run("--verify",job,"--expect",key(job),"--local-port",8172)==2


@pytest.mark.parametrize("mode",["unknown","extra","credential","address","unsafe_model","cloud",
    "model_blank","port","no_port","wrong_port","wrong_plan","role","role_missing","unneeded",
    "calls","oversized","timeout","boolean","duplicate","unused_replay","unused_port","no_tape"])
def test_invalid_config_does_not_dispatch(tmp_path,mode,fake,capsys):
    cfg=config()
    route=cfg["roles"]["generate"]
    flags=[]
    tape=TAPE
    if mode=="unknown": cfg["version"]=2
    if mode=="extra": cfg["allow_cloud"]=True
    if mode=="credential": route.update(kind="cloud_mock",api_key="NEVER_ECHO_THIS")
    if mode=="address": route["url"]="https://example.invalid"
    if mode=="unsafe_model": route["model"]="../bad"
    if mode=="model_blank": route["model"]=""
    if mode=="cloud": route["kind"]="cloud"
    if mode=="wrong_plan": cfg["plan"]="rules"
    if mode=="role": cfg["roles"]["review"]=profile("replay")
    if mode=="role_missing": flags=["--auto-repair"]
    if mode=="unneeded": cfg["roles"]["search"]=profile("replay")
    if mode=="calls": route["max_calls"]=0
    if mode=="oversized": cfg["max_tokens"]=8193
    if mode=="timeout": cfg["timeout_seconds"]=-2
    if mode=="boolean": cfg["version"]=True
    if mode=="unused_port": flags=["--local-port",8152]
    if mode=="no_tape": tape=None
    if mode in ("port","no_port","wrong_port","unused_replay"):
        route.update(kind="local_service",port=8172)
        flags=[] if mode=="no_port" else ["--local-port",8173 if mode=="wrong_port" else 8172]
        if mode=="port": route["port"]=False
        if mode!="unused_replay": tape=None
    if mode=="duplicate":
        path=tmp_path/"route.json"
        path.write_text('{"version":1,"version":1}')
        assert run("--spec",SPEC,"--routes",path,"--replay",TAPE,"--out",tmp_path/"job")==2
    else:
        assert start(tmp_path,cfg,record=tape,flags=flags)==2
    assert not fake and not (tmp_path/"job").exists()
    assert "NEVER_ECHO_THIS" not in capsys.readouterr().err


@pytest.mark.parametrize("mode,reason,spent",[
    ("credential","missing_credential",1),("budget","budget_exhausted",1),
    ("tokens","output_budget_exhausted",1),("limit","route_limit",2)])
def test_preflight_never_debits_a_denied_dispatch(tmp_path,fake,mode,reason,spent):
    cfg=config("cloud_mock",fixture_credential=mode!="credential")
    if mode=="tokens": cfg["output_budget"]=64
    if mode=="limit": cfg["roles"]["generate"]["max_calls"]=1
    rc=start(tmp_path,cfg,"--budget",1 if mode=="budget" else 6,"--samples",2,record=TAPE)
    assert rc==(0 if mode=="limit" else 1)
    r=read(tmp_path/"job","report.json")
    assert r["stop"]==reason and r["ledger"]["spent"]==spent
    assert r["ledger"]["not_started"]==["proposal-"+str(spent-1)]
    assert r["routing"]["simulated_requests"]==spent-1 and r["requests"]==0
    if mode!="limit": assert not fake


@pytest.mark.parametrize("kind",["local_fixture","local_service"])
def test_no_usage_stays_unknown_and_reserves_output(tmp_path,fake,monkeypatch,kind):
    cfg=config(kind,port=8172)
    cfg["output_budget"]=200
    sent=[]
    def exchange(*args):
        sent.append(args)
        return reply(usage=None)
    monkeypatch.setattr(routing,"exchange",exchange)
    assert start(tmp_path,cfg,"--local-port",8172,"--samples",2)==0
    r=read(tmp_path/"job","report.json")
    assert len(sent)==1 and r["ledger"]["attempts"][1]["usage_state"]=="unknown"
    assert r["routing"]["output_reserved"]==128 and r["requests"]==int(kind=="local_service")
    assert r["stop"]=="output_budget_exhausted" and r["baseline"]=="n0"


@pytest.mark.parametrize("bad",["duplicate","duplicate_content","overrun","boolean","truncated","missing",
    "unknown","bytes","wrong_model","injected","tool","second","malformed","failure","connect","model_error"])
def test_invalid_transport_stops_without_leaking_errors(tmp_path,monkeypatch,fake,bad,capsys):
    cfg=config("local_service",port=8172)
    def exchange(*args):
        obj=json.loads(reply())
        choice=obj["choices"][0]
        if bad=="duplicate": return b'{"choices":[],"choices":[]}'
        if bad=="duplicate_content": choice["message"]["content"]='{"source":"x","source":"x"}'
        if bad=="overrun": obj["usage"]["completion_tokens"]=129
        if bad=="boolean": obj["usage"]["completion_tokens"]=True
        if bad=="truncated": choice["finish_reason"]="length"
        if bad=="missing": del choice["message"]
        if bad=="unknown": obj["provider"]="replay"
        if bad=="bytes": return b"x"*131073
        if bad=="wrong_model": obj["model"]="different"
        if bad=="injected": choice["message"]["content"]='{"source":"x","origin":"rules"}'
        if bad=="tool": choice["message"]["tool_calls"]=[]
        if bad=="second": obj["choices"]*=2
        if bad=="malformed": return b"\xff"
        if bad=="failure": raise OSError("NEVER_ECHO_THIS")
        if bad=="connect": raise ConnectionRefusedError("NEVER_ECHO_THIS")
        if bad=="model_error": return b'{"error":"NEVER_ECHO_THIS"}'
        return json.dumps(obj).encode()
    monkeypatch.setattr(routing,"exchange",exchange)
    assert start(tmp_path,cfg,"--local-port",8172)==1
    job=tmp_path/"job"
    r=read(job,"report.json")
    assert r["stop"] in ("model_error","model_unavailable","invalid_response")
    assert r["requests"]==1 and not fake and not r["nodes"] and r["routing"]["failed"]==1
    assert all(b"NEVER_ECHO_THIS" not in f.read_bytes() for f in job.rglob("*") if f.is_file())
    assert "NEVER_ECHO_THIS" not in capsys.readouterr().err


def test_timeout_retry_keeps_prior_cost_and_exactly_one_result(tmp_path,monkeypatch,fake):
    sent=[]
    def call(*args):
        sent.append(args)
        if len(sent)==1: raise TimeoutError("NEVER_ECHO_THIS")
        return reply()
    monkeypatch.setattr(routing,"exchange",call)
    job=tmp_path/"job"
    assert start(tmp_path,config("local_fixture",port=8172),"--local-port",8172)==2
    assert run("--resume",job,"--local-port",8172)==2 and len(sent)==1
    assert run("--resume",job,"--local-port",8172,"--retry")==0
    r=read(job,"report.json")
    assert len(sent)==2 and r["routing"]["failed"]==1 and len(r["nodes"])==1
    assert r["routing"]["output_reserved"]==140
    costs=[a["cost"] for a in r["ledger"]["attempts"] if "cost" in a]
    assert len({x["call_id"] for x in costs})==2 and {x["run_id"] for x in costs}=={r["ledger"]["run_id"]}
    assert run("--verify",job,"--expect",key(job))==0 and len(sent)==2


def test_gguf_and_cloud_mock_never_switch_on_resume(tmp_path,fake,monkeypatch):
    gguf=tmp_path/"marker.gguf"
    gguf.write_bytes(b"GGUFfixture")
    cfg=config("local_model")
    cfg["roles"]["search"]=profile("cloud_mock",fixture_credential=True)
    tape=recording(tmp_path,[("search",GOOD,GOOD+"\n")])
    def infer(self,req,call):
        self.stats.update(requests=1,runtime="fixture",model_version=hashlib.sha256(gguf.read_bytes()).hexdigest())
        call["usage"]={"completion_tokens":16}
        return {"source":GOOD}
    monkeypatch.setattr(FunctionProvider,"_infer",infer)
    assert start(tmp_path,cfg,"--local-model",gguf,"--search",1,"--pause-after",1,record=tape)==0
    job=tmp_path/"job"
    gguf.write_bytes(b"GGUFother")
    assert run("--resume",job,"--local-model",gguf)==2 and not fake
    gguf.write_bytes(b"GGUFfixture")
    assert run("--resume",job,"--local-model",gguf)==0
    r=read(job,"report.json")
    assert r["requests"]==1 and r["replays"]==1 and r["routing"]["simulated_requests"]==1
    assert r["calls"][0]["runtime"]=="fixture" and r["calls"][1]["origin"]=="cloud_mock"
    assert str(gguf) not in (job/"run.json").read_text("utf8")


@pytest.mark.parametrize("field",["origin","usage","requests","parent_sha256","call_id","request_sha256","model","slot"])
def test_reindexed_synthetic_cost_is_rejected(tmp_path,fake,field):
    job=tmp_path/"job"
    assert start(tmp_path,config("cloud_mock",fixture_credential=True),record=TAPE)==0
    r=read(job,"report.json")
    for row in (r["calls"][0],r["ledger"]["attempts"][1]["cost"],r["nodes"][0]["cost"]):
        row[field]="tampered" if field!="requests" else 1
    write(job/"report.json",r)
    (job/"report.md").write_bytes(archive.render(r))
    write(job/"index.json",archive._inventory(job))
    assert run("--verify",job,"--expect",key(job))==2


def test_fixture_with_wrong_record_is_not_a_cloud_request(tmp_path,fake):
    rec=recording(tmp_path,[("repair",GOOD,BAD)])
    assert start(tmp_path,config("cloud_mock",fixture_credential=True),record=rec)==1
    r=read(tmp_path/"job","report.json")
    assert r["stop"]=="replay_miss" and not fake
    assert r["routing"]["simulated_requests"]==r["requests"]==r["replays"]==0


def test_confirmed_plan_selects_an_explicit_source(tmp_path,fake):
    from evolab import cli
    plan,job=tmp_path/"plan",tmp_path/"job"
    assert cli.main(["plan","--function-spec",str(SPEC),"--out",str(plan)])==0
    policy=config()
    policy["plan"]="confirmed_plan"
    assert run("--from-plan",plan,"--confirm",read(plan)["plan_sha256"],
               "--routes",write(tmp_path/"route",policy),"--replay",TAPE,"--out",job)==0
    assert read(job,"report.json")["routing"]["plan"]=="confirmed_plan"


def test_rejected_over_budget_retry_preserves_timed_out_reservation(tmp_path,fake,monkeypatch):
    cfg=config("local_service",port=8172)
    cfg["output_budget"]=128
    sent=[]
    def timeout(*unused):
        sent.append(1)
        raise TimeoutError
    monkeypatch.setattr(routing,"exchange",timeout)
    job=tmp_path/"job"
    assert start(tmp_path,cfg,"--local-port",8172)==2
    assert run("--resume",job,"--local-port",8172,"--retry")==1
    r=read(job,"report.json")
    assert sent==[1] and not fake and r["stop"]=="output_budget_exhausted"
    assert r["ledger"]["spent"]==2 and r["routing"]["failed"]==1
    assert r["routing"]["output_reserved"]==128 and r["routing"]["not_started"]==1


def test_no_consumption_after_cancel(tmp_path,monkeypatch,fake):
    cfg=config("local_fixture",port=8172)
    job=tmp_path/"job"
    def cancel(*args):
        with closing(Journal(job)) as db:
            db.cancel()
        return reply()
    monkeypatch.setattr(routing,"exchange",cancel)
    assert start(tmp_path,cfg,"--local-port",8172)==2
    assert run("--resume",job,"--retry","--local-port",8172)==2 and not fake
    with closing(Journal(job)) as db:
        assert db.state=="cancelled" and db.summary()["spent"]==2
        assert db.summary()["attempts"][-1]["status"]=="cancelled"
        assert db.events()[-1]["kind"]=="late"
    assert not (job/"versions").exists()


@pytest.mark.parametrize("kind",["local_fixture","local_service"])
def test_late_valid_reply_is_discarded(tmp_path,monkeypatch,fake,kind):
    clock=[10.0]
    def slow(*unused):
        clock[0]+=6
        return reply()
    monkeypatch.setattr(routing,"monotonic",lambda:clock[0])
    monkeypatch.setattr(routing,"exchange",slow)
    assert start(tmp_path,config(kind,port=8172),"--local-port",8172)==2
    with closing(Journal(tmp_path/"job")) as db:
        assert db.summary()["attempts"][-1]["status"]=="timeout"
    assert not fake


@pytest.mark.parametrize("mode",["replay","cloud_mock"])
def test_only_named_local_tapes_are_consumed(tmp_path,fake,mode):
    cfg=config(mode,**({"fixture_credential":True} if mode=="cloud_mock" else {}))
    assert start(tmp_path,cfg,record=TAPE)==0
    job=tmp_path/"job"
    r=read(job,"report.json")
    assert r["routing"]["cloud_requests"]==r["requests"]==0 and r["replays"]==1
    assert run("--verify",job,"--expect",key(job))==0


@pytest.mark.parametrize("mode",["different_report","new_ledger","extraneous_cost","false_status","extra_receipt"])
def test_reject_inconsistent_accounting_even_with_new_index(tmp_path,fake,mode):
    assert start(tmp_path,config("cloud_mock",fixture_credential=True),record=TAPE)==0
    job=tmp_path/"job"
    r=read(job,"report.json")
    if mode=="different_report": r["routing"]["cloud_requests"]=1
    if mode=="new_ledger": r["ledger"]["not_started"]=["proposal-9"]
    if mode=="extraneous_cost": r["ledger"]["attempts"][-1]["cost"]=r["calls"][0]
    if mode=="false_status": r["status"]="blocked"
    if mode=="extra_receipt":
        for c in (r["calls"][0],r["nodes"][0]["cost"],r["ledger"]["attempts"][1]["cost"]):
            c["authorization"]="extra"
    write(job/"report.json",r)
    (job/"report.md").write_bytes(archive.render(r))
    write(job/"index.json",archive._inventory(job))
    assert run("--verify",job,"--expect",key(job))==2


def test_untrusted_local_reply_does_not_inject_paths_or_credentials(tmp_path,fake,monkeypatch):
    cfg=config("local_service",port=8172)
    monkeypatch.setattr(routing,"exchange",lambda *a: reply("def count_runs(events):\n    # api_key = NEVER_ECHO_THIS\n    return []"))
    assert start(tmp_path,cfg,"--local-port",8172)==1
    assert not fake
    assert all(b"NEVER_ECHO_THIS" not in f.read_bytes() for f in (tmp_path/"job").rglob("*") if f.is_file())


def test_sensitive_record_is_rejected_before_freezing(tmp_path,fake,capsys):
    rec=read(FIXTURES,"runs.replay.json")
    rec["response"]["api_key"]="NEVER_ECHO_THIS"
    assert start(tmp_path,config(),record=write(tmp_path/"tape.json",rec))==2
    assert not (tmp_path/"job").exists() and not fake
    assert "NEVER_ECHO_THIS" not in capsys.readouterr().err


def test_local_service_path_is_fixed_and_authorization_is_not_forwarded(tmp_path,fake,monkeypatch):
    from email.message import Message
    from io import BytesIO
    sent=[]
    class Connection:
        def __init__(self,host,port,timeout):
            assert (host,port,timeout)==("127.0.0.1",8172,5)
        def request(self,method,path,body,headers):
            assert (method,path)==("POST","/v1/chat/completions")
            assert set(headers)=={"Content-Type","Accept","Connection"}
            sent.append(json.loads(body))
        def getresponse(self):
            data=BytesIO(reply())
            data.status=200
            data.headers=Message()
            data.headers["Content-Type"]="application/json"
            data.getheader=data.headers.get
            data.length=None
            return data
        def close(self):
            pass
    monkeypatch.setattr(routing.transport,"HTTPConnection",Connection)
    assert start(tmp_path,config("local_service",port=8172),"--local-port",8172)==0
    assert len(sent)==1 and sent[0]["model"]=="demo" and sent[0]["max_tokens"]==128
    assert [row["role"] for row in sent[0]["messages"]]==["system","user"]
    req=json.loads(sent[0]["messages"][1]["content"])
    assert set(req)=={"spec","examples","sample","operation","format"}
    assert "reference" not in req["spec"] and "holdout" not in req["spec"]
