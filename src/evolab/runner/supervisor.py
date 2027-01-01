"""Single-use, locally supervised Linux container. No host execution fallback."""
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import threading
import time
from uuid import uuid4

from evolab.runner import docker

WORKER = Path(__file__).with_name("repo_live.txt").read_text("utf8")
PROJECT_WORKER = Path(__file__).with_name("project_live.txt").read_text("utf8")
OBSERVE = Path(__file__).with_name("resource_window.txt").read_text("utf8")
OPTIONS = [o for o in docker.OPTIONS if not o.startswith("--label=")] + ["--label=evolab.scope=repo"]
ID = re.compile(r"[a-f0-9]{64}")


def ready():
    runner = docker.DockerRunner()
    runner.confirm_idle()
    if docker._docker("ps","-aq","--filter","label=evolab.scope=repo"):
        raise docker.Unavailable("unresolved repository containers")
    probe = runner.doctor()
    docker.validate_probe(probe)
    if probe["status"] != "ready":
        raise docker.Unavailable("repository environment unavailable: "+probe["error"])
    return probe


def _attach(container, payload, *, timeout=docker.WALL_SECONDS):
    """Continuously drain two bounded streams. Never accept late or truncated data."""
    completed = threading.Event()
    abort = threading.Event()
    errors = []
    buffers = [bytearray(),bytearray()]
    start = time.monotonic()
    proc = subprocess.Popen(["docker","start","-i","-a",container], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,stderr=subprocess.PIPE)

    def pump(stream,buf,cap):
        try:
            with stream:
                while chunk := stream.read1(8192):
                    buf.extend(chunk[:cap+1-len(buf)])
                    if len(buf)>cap:
                        abort.set()
                        break
        except OSError:
            errors.append("read")
            abort.set()

    def send():
        try:
            with proc.stdin:
                proc.stdin.write(payload)
        except OSError:
            errors.append("write")
            abort.set()

    def wait():
        proc.wait()
        completed.set()

    threads = [threading.Thread(target=pump,args=(proc.stdout,buffers[0],docker.PROTOCOL_BYTES)),
               threading.Thread(target=pump,args=(proc.stderr,buffers[1],docker.OUTPUT_BYTES)),
               threading.Thread(target=send),threading.Thread(target=wait)]
    expired = False
    try:
        for thread in threads:
            thread.start()
        while not abort.is_set():
            remaining = timeout - (time.monotonic()-start)
            if remaining<=0 or completed.wait(min(.02,remaining)):
                expired = time.monotonic()-start >= timeout
                break
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=2)
        if any(t.is_alive() for t in threads):
            raise docker.Unavailable("repository stream did not close")
    out,log = buffers
    return dict(timed_out=expired, attach_code=proc.returncode, io_error=bool(errors),
                protocol_b64=b64encode(out).decode("ascii"),log_bytes=len(log),
                log_sha256=sha256(log).hexdigest())


def _find(name,scope="repo"):
    value=docker._docker("ps","-aq","--no-trunc","--filter",f"name=^/{name}$",
                         "--filter",f"label=evolab.scope={scope}")
    if value and not ID.fullmatch(value):
        raise docker.Unavailable("ambiguous repository instance")
    return value


def run(payload, image_id, *, observe=False, project=False):
    if len(payload)>docker.PROTOCOL_BYTES:
        raise ValueError("oversized repository input")
    name = "evolab-repo-"+uuid4().hex
    options,worker,scope=(docker.OPTIONS,OBSERVE,"d01") if observe else (OPTIONS,WORKER,"repo")
    if project:
        if observe:
            raise ValueError("choose one isolated worker")
        worker = PROJECT_WORKER
    cid = None
    result = dict(name=name,instance=None,image_id=None,state=None,exchange=None,
                  cleanup_instance=None,removed=False,failure=None)
    try:
        created = docker._docker("create","-i","--name",name,*options,docker.IMAGE,
                                 "python","-I","-S","-B","-c",worker)
        if not ID.fullmatch(created):
            raise docker.Unavailable("invalid repository instance")
        cid = result["instance"] = created
        result["image_id"] = docker._docker("inspect","--format","{{.Image}}",cid)
        if result["image_id"] != image_id:
            raise docker.Unavailable("repository image changed")
        result["exchange"] = _attach(cid,payload)
        state = json.loads(docker._docker("inspect","--format","{{json .State}}",cid))
        result["state"] = dict(status=state["Status"],oom=state["OOMKilled"],
                               exit_code=state["ExitCode"],error=bool(state["Error"]))
    except (docker.Unavailable,OSError,subprocess.SubprocessError,ValueError,TypeError,KeyError) as exc:
        result["failure"] = type(exc).__name__
    finally:
        try:
            if cid is None:
                cid=result["instance"]=_find(name,scope) or None
            if cid:
                removed=docker._docker("rm","-f",cid)
                result["cleanup_instance"]=removed
                result["removed"]=removed==cid and not _find(name,scope)
        except (docker.Unavailable,OSError):
            result["removed"]=False
    return result
