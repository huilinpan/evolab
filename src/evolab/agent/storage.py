"""Single-writer SQLite event log for local, offline search. No model or Docker dispatch."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from evolab.agent.archive import render, replay
from evolab.agent.evaluation import Journal
from evolab.agent.model import encode
from evolab.agent.search import _drive
from evolab.contracts import digest

VERSION = 2
APP = 0x45564C42
SCHEMA = """
CREATE TABLE task_versions(
    fingerprint TEXT PRIMARY KEY, task TEXT NOT NULL, version TEXT NOT NULL,
    seed INTEGER NOT NULL, baseline_sha TEXT NOT NULL, manifest TEXT NOT NULL
);
CREATE TABLE runs(
    run_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL REFERENCES task_versions,
    config TEXT NOT NULL, state TEXT NOT NULL, stop TEXT, archive_sha TEXT, archive_schema INTEGER
);
CREATE TABLE routes(
    run_id TEXT REFERENCES runs, strategy TEXT, limits_json TEXT NOT NULL, used TEXT NOT NULL,
    selected TEXT, decision TEXT, stop TEXT, PRIMARY KEY(run_id,strategy)
);
CREATE TABLE events(
    run_id TEXT REFERENCES runs, seq INTEGER, version INTEGER NOT NULL, kind TEXT NOT NULL,
    strategy TEXT, node TEXT, observation INTEGER, body TEXT NOT NULL, sha TEXT NOT NULL,
    PRIMARY KEY(run_id,seq), UNIQUE(run_id,observation)
);
CREATE TABLE candidates(
    run_id TEXT, strategy TEXT, node TEXT, parent TEXT, source_sha TEXT NOT NULL,
    hypothesis TEXT, status TEXT NOT NULL, evidence TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY(run_id,strategy,node), FOREIGN KEY(run_id,strategy) REFERENCES routes,
    FOREIGN KEY(run_id,seq) REFERENCES events
);
CREATE TABLE attempts(
    run_id TEXT, strategy TEXT, turn INTEGER, request_sha TEXT NOT NULL, reserved INTEGER NOT NULL,
    state TEXT NOT NULL, usage TEXT, error TEXT, intent_seq INTEGER, response_seq INTEGER,
    PRIMARY KEY(run_id,strategy,turn), FOREIGN KEY(run_id,strategy) REFERENCES routes,
    FOREIGN KEY(run_id,intent_seq) REFERENCES events, FOREIGN KEY(run_id,response_seq) REFERENCES events
);
CREATE TABLE measurements(
    run_id TEXT, strategy TEXT, node TEXT, attempt INTEGER, sample INTEGER,
    side TEXT, stage TEXT, phase TEXT, load TEXT, pair_no INTEGER, repeats INTEGER,
    ns INTEGER, valid INTEGER, seq INTEGER, environment_sha TEXT,
    PRIMARY KEY(run_id,strategy,node,attempt,sample), FOREIGN KEY(run_id,seq) REFERENCES events
);
CREATE TABLE artifacts(
    run_id TEXT REFERENCES runs, path TEXT, sha TEXT NOT NULL, visibility TEXT NOT NULL,
    PRIMARY KEY(run_id,path)
)
"""


@contextmanager
def database(path=None, *, readonly=False, version=VERSION):
    if version not in (1, VERSION):
        raise ValueError("unsupported history format")
    if path is None:
        uri = ":memory:"
    else:
        path = Path(path).resolve()
        if not readonly:
            path.parent.mkdir(parents=True, exist_ok=True)
        uri = path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    db = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if not readonly:
            db.execute("PRAGMA synchronous=FULL")
        current = db.execute("PRAGMA user_version").fetchone()[0]
        app = db.execute("PRAGMA application_id").fetchone()[0]
        if not readonly and current == app == 0 and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            db.executescript(f"BEGIN IMMEDIATE; {SCHEMA}; PRAGMA application_id={APP}; "
                             f"PRAGMA user_version={version}; COMMIT;")
        elif app != APP or (current != VERSION and not (readonly and current == 1)):
            raise ValueError("unsupported EvoLab history database")
        if readonly:
            db.execute("BEGIN")
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db):
    # Imports enclose the entire run in one outer transaction.
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def artifacts(record):
    # Hash canonical LF text so the catalog also works across platforms.
    yield "search.json", json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False)
    yield "checksum.txt", digest(record) + "\n"
    yield "report.md", render(record)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _wire(value):
    # Observations and config participate in the original, insertion-ordered JSON export.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Recorder:
    def __init__(self, db):
        self.db = db
        self.version = db.execute("PRAGMA user_version").fetchone()[0]
        self.strategy = None
        self.seq = 0
        self.environment = None

    def _event(self, kind, data, node=None, observation=None):
        seq = self.seq
        row = (self.run_id, seq, self.version, kind, self.strategy, node, observation, _wire(data))
        self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (*row, digest(row)))
        self.seq += 1
        return seq

    def start(self, config, manifest, seed):
        self.run_id = config["id"]
        baseline = _sha(config["baseline"])
        key = digest([manifest, seed, baseline])
        with transaction(self.db):
            self.db.execute("INSERT OR IGNORE INTO task_versions VALUES(?,?,?,?,?,?)",
                            (key, manifest["task"], manifest["version"], seed, baseline, encode(manifest)))
            self.db.execute("INSERT INTO runs VALUES(?,?,?,'baselining',NULL,NULL,NULL)",
                            (self.run_id, key, _wire(config)))
            self._event("started", dict(fingerprint=key, config=config))

    def dispatch(self, kind, subject, key):
        if self.version >= 2:
            with transaction(self.db):
                seq = self._event(kind + "_started", {"key":key}, subject.split("-")[-1])
                if kind == "timing":
                    # Dispatch and the two-attempt ceiling survive a hard exit.
                    self.db.execute("""CREATE TABLE IF NOT EXISTS timing_budget(
                        run_id TEXT, seq INTEGER, request TEXT, retry TEXT,
                        PRIMARY KEY(run_id,seq), FOREIGN KEY(run_id,seq) REFERENCES events)""")
                    self.db.execute("INSERT INTO timing_budget VALUES(?,?,?,NULL)", (self.run_id,seq,key))

    def retry(self, previous):
        with transaction(self.db):
            changed = self.db.execute("""UPDATE timing_budget SET retry=?
                WHERE run_id=? AND seq=? AND retry IS NULL""",
                (_wire(previous), self.run_id, self.seq-1))
            if changed.rowcount != 1:
                raise ValueError("timing retry exhausted")

    def propose(self, step, node, used):
        if self.version >= 2:
            with transaction(self.db):
                self._event("proposed", dict(turn=step["turn"], action=step["action"],
                            source_sha=node["sha256"], used=used), node["id"])
                self._usage(used)

    def observe(self, event, subject):
        kind = event["kind"]
        node = subject.split("-")[-1] if subject else None
        with transaction(self.db):
            seq = self._event(kind, event, node, event["seq"])
            if kind == "probe":
                self.environment = digest(event["value"])
            if kind == "timing":
                if self.version >= 2 and len(event["value"]) == 2:
                    first = dict(event["value"][0])
                    first.pop("binding")
                    self.db.execute("""UPDATE timing_budget SET retry=?
                        WHERE run_id=? AND seq=? AND retry IS NULL""", (_wire(first), self.run_id, seq-1))
                for attempt, trial in enumerate(event["value"], 1):
                    valid = int(trial["state"] == "complete" and all(trial["cleanup_verified"]))
                    self.db.executemany("INSERT INTO measurements VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ((self.run_id, self.strategy or "shared", node, attempt, index, *row["step"],
                          row["ns"], valid, seq, self.environment)
                         for index, row in enumerate(trial["samples"])))

    def _candidate(self, seq, node, hypothesis):
        self.db.execute("INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?)",
                        (self.run_id, self.strategy, node["id"], node["parent_id"], node["sha256"],
                         hypothesis, node["feedback"]["status"], encode(node), seq))

    def route(self, strategy, limits, root, used):
        self.strategy = strategy
        with transaction(self.db):
            seq = self._event("route_started", limits, "n0")
            self.db.execute("UPDATE runs SET state='exploring' WHERE run_id=?", (self.run_id,))
            self.db.execute("INSERT INTO routes VALUES(?,?,?,?,NULL,NULL,NULL)",
                            (self.run_id, strategy, encode(limits), encode(used)))
            self._candidate(seq, root, None)

    def _usage(self, used):
        self.db.execute("UPDATE routes SET used=? WHERE run_id=? AND strategy=?",
                        (encode(used), self.run_id, self.strategy))

    def reserve(self, step, used):
        # Treat a committed intent conservatively until a known response settles it.
        with transaction(self.db):
            seq = self._event("model_intent", dict(step=step, used=used))
            self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,'pending',NULL,NULL,?,NULL)",
                            (self.run_id, self.strategy, step["turn"], step["request_hash"],
                             step["reserved"], seq))
            self._usage(used)
            self.db.execute("UPDATE runs SET state='paused_unknown' WHERE run_id=?", (self.run_id,))

    def settle(self, event, step, used):
        error = step.get("outcome")
        unknown = error in ("usage_unknown", "usage_overrun")
        usage = event["value"]["usage"]
        with transaction(self.db):
            seq = self._event("model", event, observation=event["seq"])
            changed = self.db.execute(
                "UPDATE attempts SET state=?,usage=?,error=?,response_seq=? "
                "WHERE run_id=? AND strategy=? AND turn=? AND request_sha=? AND state='pending'",
                ("unknown" if unknown else "settled", encode(usage) if usage else None, error, seq,
                 self.run_id, self.strategy, step["turn"], event["key"]))
            if changed.rowcount != 1:
                raise ValueError("missing or settled intent")
            self._usage(used)
            if not unknown:
                self.db.execute("UPDATE runs SET state='exploring' WHERE run_id=?", (self.run_id,))

    def step(self, step, node):
        with transaction(self.db):
            seq = self._event("decision", dict(turn=step["turn"], outcome=step["outcome"],
                              best=step["best_after"], used=step["used"]), step.get("node"))
            if node:
                self._candidate(seq, node, step["action"]["hypothesis"])
            self._usage(step["used"])

    def lock_route(self, result):
        with transaction(self.db):
            summary = {k: result[k] for k in ("selected","decision","stop")}
            self._event("route_closed", summary, result["selected"])
            self.db.execute("UPDATE routes SET selected=?,decision=?,stop=? WHERE run_id=? AND strategy=?",
                            (result["selected"], result["decision"], result["stop"], self.run_id, self.strategy))

    def finish(self, record):
        self.strategy = None
        result = record["result"]
        stop = result["stop"]
        state = result["status"]
        if self.db.execute("SELECT 1 FROM attempts WHERE run_id=? AND state!='settled'",
                           (self.run_id,)).fetchone():
            state = "paused_unknown"
        elif stop == "cancelled":
            state = stop
        checksum = digest(record)
        with transaction(self.db):
            self._event("finished", dict(state=state, stop=stop, checksum=checksum))
            self.db.execute("UPDATE runs SET state=?,stop=?,archive_sha=?,archive_schema=? WHERE run_id=?",
                            (state, stop, checksum, record["schema"], self.run_id))
            self.db.executemany("INSERT INTO artifacts VALUES(?,?,?,'local_unredacted')",
                                ((self.run_id, path, _sha(text)) for path,text in artifacts(record)))


def _run(db, run_id):
    row = db.execute("SELECT config,archive_sha FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        raise ValueError("unknown run")
    return row


def _rows(db, run_id):
    for table, keys in (("runs",1), ("routes",2), ("events",2), ("candidates",3), ("attempts",3),
                        ("measurements",5), ("artifacts",2)):
        order = ",".join(map(str,range(1,keys+1)))
        rows = db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY {order}", (run_id,))
        yield table, list(rows)
    yield "task_versions", list(db.execute("SELECT v.* FROM task_versions v JOIN runs USING(fingerprint) "
                                         "WHERE run_id=?", (run_id,)))


def check_timing_budget(db, check, key, *, pending=None):
    # Old v2 databases predate this operational table. Existing rows must
    # correspond to real dispatches and the observed first attempt, if any.
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='timing_budget'").fetchone():
        return
    for seq, request, retry in db.execute("SELECT seq,request,retry FROM timing_budget WHERE run_id=?", (key,)):
        if not check.execute("SELECT 1 FROM sqlite_schema WHERE name='timing_budget'").fetchone():
            raise ValueError("unexpected timing budget")
        row = check.execute("SELECT request,retry FROM timing_budget WHERE run_id=? AND seq=?",
                            (key,seq)).fetchone()
        if not row or row[0] != request or (seq != pending and row[1] != retry):
            raise ValueError("inconsistent timing budget")


def recover(db, run_id, *, comparison=False):
    """Recompute from observations alone, then compare every persisted projection."""
    config, checksum = _run(db, run_id)
    if not checksum:
        raise ValueError("unfinished run, inspect events only")
    observations = [json.loads(raw) for raw, in db.execute(
        "SELECT body FROM events WHERE run_id=? AND observation IS NOT NULL ORDER BY observation", (run_id,))]
    config = json.loads(config)
    if config["id"] != run_id:
        raise ValueError("history identity mismatch")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    with database(version=version) as check:
        rebuilt = _drive(config, Journal(observations, recorder=Recorder(check)), comparison=comparison)
        if digest(rebuilt) != checksum:
            raise ValueError("history checksum mismatch")
        check_timing_budget(db, check, run_id)
        for (name, actual), (_, expected) in zip(_rows(db,run_id), _rows(check,run_id), strict=True):
            if actual != expected:
                raise ValueError(f"inconsistent history table {name}")
    return rebuilt


def ingest(db, folder):
    record = replay(folder.parent, folder.name)
    key = record["config"]["id"]
    for path, text in artifacts(record):
        if (folder/path).read_text("utf8") != text:
            raise ValueError(f"inconsistent artifact {path}")
    with transaction(db):
        row = db.execute("SELECT archive_sha FROM runs WHERE run_id=?", (key,)).fetchone()
        if row:
            if row[0] != digest(record):
                raise ValueError("conflicting or incomplete run ID")
            recover(db, key)
            return "unchanged"
        rebuilt = _drive(record["config"], Journal(record["events"], recorder=Recorder(db)))
        if digest(rebuilt) != digest(record):
            raise ValueError("import differs from archive")
        recover(db, key)
    return "imported"
