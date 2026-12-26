"""Small read-only projections. Never trust a materialized selection in isolation."""
from contextlib import contextmanager
import json
import sqlite3

from evolab.agent.history import events
from evolab.agent.recovery import inspect
from evolab.agent.storage import database, recover
from evolab.benchmarks.tasks import TASKS
from evolab.web.tree import ledger

EVIDENCE_ERRORS = (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError,
                   SyntaxError, RecursionError, sqlite3.Error)


@contextmanager
def snapshot(path):
    # Release the source before replay, serialization, or waiting for a browser.
    db = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with database(path, readonly=True) as source:
            source.backup(db)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        yield db
    finally:
        db.close()


def catalog(path):
    with database(path, readonly=True) as db:
        return inventory_rows(db)


def inventory_rows(db):
    rows = db.execute("""SELECT run_id,task,version,config,state,stop,archive_sha IS NOT NULL
                         FROM runs JOIN task_versions USING(fingerprint) ORDER BY run_id DESC""").fetchall()
    return [dict(id=key, task=task, version=version, strategy=json.loads(config)["strategy"],
                 original_state=state, original_stop=stop, sealed=bool(sealed))
            for key,task,version,config,state,stop,sealed in rows]


def event_line(event):
    # The full body can contain code, request context and private worker output.
    line = {field:event[field] for field in ("seq","kind","strategy","node")}
    body = event["body"]
    kind = event["kind"]
    if kind == "clock":
        line["time_ns"] = body["value"][0]
    if kind == "decision":
        line["outcome"] = body["outcome"]
    if kind == "proposed":
        line["idea"] = body["action"].get("hypothesis")
    return line


def budgets(stream):
    # A route starts on its opening clock. Its deadline is anchored one clock
    # earlier at the handoff. Only shared setup follows us into the next route.
    now = previous = 0
    setup = None
    routes = {}
    active = None
    for event in stream:
        kind = event["kind"]
        if kind == "clock":
            previous, now = now, event["body"]["value"][0]
        if kind == "route_started":
            if setup is None:
                setup = previous
            limit = event["body"]["seconds"] * 10**9
            active = dict(start_ns=now, handoff_ns=previous, limit_ns=limit,
                          deadline_ns=previous+limit-setup, setup_ns=setup)
            routes[event["strategy"]] = active
        if active is not None:
            active.update(elapsed_ns=now-active["start_ns"], charged_ns=now-active["handoff_ns"]+setup,
                          remaining_ns=max(0, active["deadline_ns"]-now))
        if kind == "route_closed":
            active = None
    return now, routes


def node_view(node, idea):
    timing = node.get("timing", {})
    feedback = node["feedback"]
    return dict(id=node["id"], parent=node["parent_id"], status=feedback["status"],
                idea=idea, example=feedback.get("example"), samples=timing.get("prefixes", []),
                retest=timing.get("summary", {}).get("retest"))


def detail(db, key):
    raw, state, stop, sha = db.execute(
        "SELECT config,state,stop,archive_sha FROM runs WHERE run_id=?", (key,)).fetchone()
    config = json.loads(raw)
    task = config.get("task", "D01")
    view = dict(id=key, task=task, entry=TASKS[task].entry, strategy=config["strategy"],
                origin=config["origin"], model=config["model"], original_state=state,
                original_stop=stop, sealed=sha is not None, certification="rejected",
                routes=[], events=[], total_ns=None, recovery=None, limits=config["limits"])
    try:
        stream = events(db, key)
        probe = next((e["body"]["value"] for e in stream if e["kind"] == "probe"), {})
        view["probe"] = probe.get("probe_container")
        record = recover(db, key) if sha is not None else None
        plan = inspect(db, key) if not record else None
        total, times = budgets(stream)
        data = {r["strategy"]:r for r in record["result"]["runs"]} if record else {}
        routes = []
        for strategy, clock in times.items():
            limits, used = db.execute("SELECT limits_json,used FROM routes WHERE run_id=? AND strategy=?",
                                      (key,strategy)).fetchone()
            route = dict(strategy=strategy, clock=clock, limits=json.loads(limits), used=json.loads(used),
                         nodes=[], selected=None, decision=None, stop=None)
            if record:
                r = data[strategy]
                if r["elapsed_ns"] != clock["elapsed_ns"] or record["result"]["setup_ns"] != clock["setup_ns"]:
                    raise ValueError("route clock mismatch")
                ideas = {s["node"]:s["action"]["hypothesis"] for s in r["steps"] if "node" in s}
                route.update(selected=r["selected"], decision=r["decision"], stop=r["stop"],
                             ledger=ledger(r["steps"]),
                             nodes=[node_view(n, ideas.get(n["id"])) for n in r["nodes"]])
                if config["origin"] == "provider":
                    from evolab.agent.deepseek import INPUT, OUTPUT
                    usage = route["used"]
                    route["upper_micro_cny"] = (None if any(s["held"] for s in route["ledger"]) else
                                                INPUT * usage["input_tokens"] + OUTPUT * usage["output_tokens"])
            routes.append(route)
        if record and record["result"]["elapsed_ns"] != total:
            raise ValueError("total clock mismatch")
        restart_count = 0
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='recovery_log'").fetchone():
            restart_count, = db.execute("SELECT count(*) FROM recovery_log WHERE run_id=?", (key,)).fetchone()
        view.update(certification="verified" if record else "prefix", routes=routes,
                    events=[event_line(e) for e in stream], total_ns=total, restarts=restart_count,
                    recovery=plan and {k:plan[k] for k in ("status","review","seq","node","unsettled") if k in plan})
    except EVIDENCE_ERRORS:
        # Keep original database state visible, suppress every unverified score.
        return view
    return view
