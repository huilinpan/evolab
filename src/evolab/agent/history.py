"""CLI for local SQLite evidence. Read commands never dispatch external work."""
import json
from pathlib import Path

from evolab.agent.archive import render, save
from evolab.agent.model import encode
from evolab.agent.storage import database, ingest, recover, _run
from evolab.contracts import digest


def configure(commands):
    parser = commands.add_parser("history", help="import, inspect or reconstruct SQLite runs")
    parser.add_argument("--db", type=Path, default=Path("runs/search/history.sqlite3"))
    modes = parser.add_subparsers(dest="operation", required=True)
    modes.add_parser("list")
    modes.add_parser("import").add_argument("folders", nargs="+", type=Path)
    for name in ("events", "replay", "export", "recovery"):
        mode = modes.add_parser(name)
        mode.add_argument("run_id")
        if name == "events":
            mode.add_argument("--after", type=int, default=-1)
        if name == "export":
            mode.add_argument("--out", type=Path, required=True)


def events(db, run_id, after=-1):
    _, sealed = _run(db, run_id)
    task, version = db.execute("SELECT task,version FROM task_versions JOIN runs USING(fingerprint) "
                               "WHERE run_id=?", (run_id,)).fetchone()
    if after < -1:
        raise ValueError("invalid cursor")
    rows = db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,))
    expected_version = db.execute("PRAGMA user_version").fetchone()[0]
    result = []
    last = None
    for seq, row in enumerate(rows):
        if seq != row[1] or row[2] != expected_version or digest(row[:-1]) != row[-1]:
            raise ValueError("invalid history event")
        last = row[3]
        if seq > after:
            result.append(dict(task=task, task_version=version, run_id=run_id, seq=seq,
                               version=row[2], kind=row[3], strategy=row[4],
                               node=row[5], observation=row[6], body=json.loads(row[7]), sha=row[8]))
    if last is None or (last == "finished") != bool(sealed):
        raise ValueError("missing history event")
    return result


def execute(args):
    if args.operation == "import":
        with database(args.db) as db:
            for folder in args.folders:
                print(ingest(db, folder), folder.name)
        return 0

    # Finish the consistent read before touching a potentially blocked pipe or filesystem.
    with database(args.db, readonly=True) as db:
        if args.operation == "list":
            sql = """SELECT run_id,task,version,state,r.stop,archive_sha IS NOT NULL,
                     strategy,used,selected,decision FROM runs r JOIN task_versions USING(fingerprint)
                     LEFT JOIN routes USING(run_id) ORDER BY run_id,strategy"""
            rows = db.execute(sql).fetchall()
        elif args.operation == "events":
            rows = events(db, args.run_id, args.after)
        elif args.operation == "recovery":
            from evolab.agent.recovery import inspect
            plan = inspect(db, args.run_id)
        else:
            record = recover(db, args.run_id)
    if args.operation == "list":
        for run,task,version,state,stop,sealed,strategy,used,selected,decision in rows:
            print(encode(dict(run_id=run, task=task, version=version, state=state, stop=stop,
                              sealed=bool(sealed), strategy=strategy, selected=selected,
                              decision=decision, used=json.loads(used) if used else None)))
    elif args.operation == "events":
        for event in rows:
            print(encode(event))
    elif args.operation == "recovery":
        print(encode(plan))
    elif args.operation == "export":
        print(save(record,args.out))
    else:
        print(render(record), end="")
        return 0 if record["result"]["status"] == "completed" else 2
    return 0
