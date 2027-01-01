"""One local, resumable entry point for typed function generation and comparison."""
from contextlib import closing
from pathlib import Path

from evolab import benchmark
from evolab.runner.docker import DockerRunner
from evolab.agent.pipeline_journal import Journal, Stop, lease
from evolab.contracts import digest
from evolab.evaluator.paired import fingerprints
from evolab.generation import function_spec, function_workflow, generated_timing, oracle_policy, plan_files
from evolab.generation import pipeline_archive as archive
from evolab.generation.pipeline_provider import PipelineProvider, model_identity, read_replay
from evolab.generation.pipeline_search import PipelineSearch


def configure(commands):
    cmd = commands.add_parser("pipeline",help="generate, review, branch and compare typed Python functions")
    mode = cmd.add_mutually_exclusive_group(required=True)
    mode.add_argument("--spec",type=Path,help="already reviewed typed JSON contract")
    mode.add_argument("--requirement",help="create a registered Chinese draft, then resume with --confirm")
    mode.add_argument("--from-plan",type=Path)
    mode.add_argument("--resume",type=Path)
    mode.add_argument("--cancel",type=Path)
    mode.add_argument("--verify",type=Path)
    cmd.add_argument("--replay",type=Path)
    cmd.add_argument("--local-model",type=Path,help="explicit local GGUF, also required when resuming local work")
    cmd.add_argument("--routes",type=Path,help="explicit typed pipeline role policy")
    cmd.add_argument("--local-port",type=int,help="authorize only this frozen 127.0.0.1 port for this invocation")
    cmd.add_argument("--out",type=Path)
    cmd.add_argument("--confirm")
    cmd.add_argument("--expect")
    cmd.add_argument("--samples",type=int,choices=range(1,5))
    cmd.add_argument("--search",type=int,choices=range(0,9),help="additional parent-derived proposals")
    cmd.add_argument("--budget",type=int,help="1..64 dispatches including planning and retries")
    cmd.add_argument("--review",action="store_true")
    cmd.add_argument("--auto-repair",action="store_true")
    cmd.add_argument("--optimize",action="store_true",help="screen then compare the selected challenger")
    cmd.add_argument("--pause-after",type=int,help="pause before the next charge after N new reservations")
    cmd.add_argument("--retry",action="store_true",help="explicit retry of an interrupted or timed-out attempt")


def _inputs(spec):
    public, private, policy = oracle_policy.freeze(spec)
    tests = [r.model_dump() for r in public]
    manifest = function_workflow._manifest(spec,tests,private,policy)
    workloads = {k:fingerprints(generated_timing.groups(spec,k)) for k in ("development","final")}
    workloads["protocol"] = generated_timing.PROTOCOL
    return public, private, tests, manifest, workloads


def _start(args):
    if not args.out or args.retry or args.expect or (not args.routes and
            (args.local_port is not None or bool(args.replay)==bool(args.local_model))):
        raise ValueError("specify a new --out with --routes or a single --replay or --local-model")
    if args.confirm is not None and not args.from_plan:
        raise ValueError("confirm a draft with --from-plan or --resume")
    if args.budget is not None and not 1<=args.budget<=64:
        raise ValueError("budget must be between 1 and 64")
    approved = None
    if args.spec:
        spec = function_spec.load_spec(args.spec)
    elif args.from_plan:
        spec, approved = plan_files.confirmed(args.from_plan,args.confirm)
    else:
        spec = function_spec.registered(args.requirement)
    if not isinstance(spec,function_spec.FunctionSpec):
        raise ValueError("pipeline requires a typed function contract or registered requirement")
    if spec.unresolved or spec.example_origin!="user" or not (spec.reference or spec.examples):
        raise ValueError("resolve questions and provide independent expectations first")
    if args.routes:
        from evolab.generation.model_routing import freeze
        provider = freeze(args,spec)
    else:
        provider = read_replay(args.replay,spec) if args.replay else model_identity(args.local_model)
    _, _, _, manifest, workloads = _inputs(spec)
    config = dict(schema="pipeline-v1",spec=spec.model_dump(),approved=approved,
                  confirmation_required=args.requirement is not None, budget=args.budget or 16,
                  provider=provider,samples=args.samples or 1,search=args.search or 0,
                  review=args.review or args.auto_repair,repair=args.auto_repair,optimize=args.optimize,
                  workloads=workloads,acceptance=digest(manifest))
    args.out.mkdir(parents=True)
    return config


def _planning(folder, db, spec, token):
    config = db.config
    def plan():
        if config["confirmation_required"]:
            return function_spec.draft(spec,origin="rules")
        return dict(plan_sha256=(config["approved"] or {}).get("plan_sha256"),
                    origin="confirmed_plan" if config["approved"] else "user_spec")
    draft = db.take("plan","plan",dict(spec=digest(spec.model_dump())),plan)
    if config["confirmation_required"]:
        for name, data in (("plan.json",archive.encode(draft)),("calls.json",archive.encode(draft["planning"])),
                           ("plan.md",plan_files._markdown(draft))):
            archive.publish(folder,"plan/"+name,data)
        key = draft["plan_sha256"]
        previous = db.cached("approval","confirm",key)
        if token is None and not previous:
            print(f"awaiting_confirmation | {folder/'plan/plan.md'} | {key}")
            raise Stop("awaiting_confirmation")
        plan_files.confirmed(folder/"plan",key if token is None else token)
        db.take("approval","confirm",key,lambda:dict(confirmed=key),units=0)
    elif token is not None and token != draft["plan_sha256"]:
        raise ValueError("confirmation mismatch")
    return draft["plan_sha256"]


def _drive(folder, db, args):
    config = db.config
    if config["schema"] != "pipeline-v1":
        raise ValueError("unrecognized pipeline")
    routed = config["provider"]["origin"]=="routed"
    if not routed and args.local_port is not None:
        raise ValueError("local port requires a routed pipeline")
    if db.state=="complete":
        result = db.cached("delivery","delivery",db.binding)
        if not result:
            raise ValueError("incomplete ledger")
    else:
        if routed:
            from evolab.generation.model_routing import Router
            provider = Router(config,args.local_port,args.local_model)
        if args.resume:
            db.recover()
            if args.retry and benchmark.timing_lock().exists() and any(
                    a["status"]=="interrupted" and a["stage"] in
                    ("review","development","accept","comparison","screen")
                    for a in db.summary()["attempts"]):
                DockerRunner().confirm_idle()
                with benchmark.exclusive(reclaim=True):
                    db.checkpoint()
        db.retry, db.pause_after = args.retry, args.pause_after
        spec = function_spec.parse(config["spec"])
        public, private, tests, manifest, workloads = _inputs(spec)
        if digest(manifest)!=config["acceptance"] or digest(workloads)!=digest(config["workloads"]):
            raise ValueError("acceptance or timing plan changed")
        token = _planning(folder,db,spec,args.confirm)
        if not routed:
            provider = PipelineProvider(config["provider"],args.local_model)
        def publish(name, data):
            archive.publish(folder,name,data)
        for name, data in (("spec.json",config["spec"]),("tests.json",tests),
                           ("function_manifest.json",manifest)):
            publish(name,archive.encode(data))
        result = db.cached("delivery","delivery",db.binding)
        if result is None:
            controller = PipelineSearch(db,provider,spec,public,private,publish)
            outcome = dict(controller.run(),plan_sha256=token)
            result = db.take("delivery","delivery",db.binding,lambda:outcome,units=0)
        db.finish()
    fingerprint = archive.deliver(folder,db,result)
    report = archive.verify(folder,fingerprint)
    print(f"{report['status']} | {folder/'report.md'} | index SHA-256 {fingerprint}")
    return 0 if report["deliverable"] else 1


def execute(args, *, on_open=None):
    # Pre-V5 web callers pass a Namespace without transport options.
    args.routes = getattr(args,"routes",None)
    args.local_port = getattr(args,"local_port",None)
    if args.pause_after is not None and args.pause_after<1:
        raise ValueError("pause-after must be positive")
    if args.resume or args.cancel or args.verify:
        if any((args.out,args.routes,args.replay,args.review,args.auto_repair,args.optimize)) or any(
                v is not None for v in (args.budget,args.samples,args.search)):
            raise ValueError("cannot override frozen settings")
    if args.verify or args.cancel:
        if args.retry or args.pause_after or args.local_model or args.local_port is not None or args.confirm is not None:
            raise ValueError("invalid verification or cancellation flags")
    if args.verify:
        report = archive.verify(args.verify,args.expect)
        print(f"archive verified | {report['status']} | {args.expect}")
        return 0
    if args.expect is not None:
        raise ValueError("--expect requires --verify")
    if args.cancel:
        with closing(Journal(args.cancel)) as db:
            db.cancel()
            print(db.state)
        return 0
    config = None if args.resume else _start(args)
    folder = args.resume or args.out
    if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
        raise ValueError("invalid pipeline directory")
    try:
        with lease(folder), closing(Journal(folder) if args.resume else Journal.create(folder,config)) as db:
            if on_open is not None:
                on_open(db)
            return _drive(folder,db,args)
    except Stop as exc:
        if str(exc)!="awaiting_confirmation":
            print(f"{exc} | {folder}")
        return 0 if str(exc) in ("awaiting_confirmation","paused") else 2
