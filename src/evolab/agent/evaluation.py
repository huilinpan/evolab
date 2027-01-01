"""Capture external observations once, re-run the same decisions on read-only replay."""
from time import monotonic_ns

from evolab import benchmark as bench
from evolab.benchmarks.tasks import load_task
from evolab.contracts import Candidate, ExecutionResult, digest
from evolab.evaluator.judge import judge
from evolab.evaluator.paired import PROTOCOL, fingerprints
from evolab.evaluator.timing import check_trial, claim
from evolab.runner.docker import IMAGE, OPTIONS, worker_for, validate_probe


class Journal:
    """Only external observations go here. Derived fields are checked by reconstruction."""

    def __init__(self, events=None, *, clock=monotonic_ns, cancelled=lambda: False, recorder=None):
        self.recorder = recorder
        self.saved = iter(events) if events is not None else None
        self.events = []
        self.clock = clock
        self.cancelled = cancelled
        self.start = clock() if events is None else 0
        self.now = 0
        self.cancel = False
        self._stop_cancel = None
        self.abandoned_key = None

    def take(self, kind, key, produce, *, subject=None):
        seq = len(self.events)
        if self.recorder and kind in ("gate", "timing"):
            self.recorder.dispatch(kind, subject, key)
        if self.saved is None:
            value = produce()
        else:
            event = next(self.saved, None)
            if not isinstance(event, dict):
                raise ValueError("missing search observation")
            value = event["value"]
        item = dict(seq=seq, kind=kind, key=key, value=value)
        if self.saved is not None and digest(item) != digest(event):
            raise ValueError("unexpected search observation or request digest")
        self.events.append(item)
        # A model observation is committed together with its settlement in _search.
        if self.recorder and kind != "model":
            self.recorder.observe(item, subject)
        return value

    def tick(self):
        # A later signal must not relabel an already interrupted pair while
        # teardown, persistence or another scheduled job is still in progress.
        def sample_clock():
            cancelled = self._stop_cancel
            return [self.clock() - self.start, bool(self.cancelled()) if cancelled is None else cancelled]

        sample = self.take("clock", "", sample_clock)
        self._stop_cancel = None
        now, cancel = sample
        if (type(now) is not int or now < self.now or type(cancel) is not bool
                or (self.cancel and not cancel)):
            raise ValueError("invalid search clock")
        self.now, self.cancel = now, cancel
        return now

    def stop(self, deadline):
        if self.cancel:
            return "cancelled"
        if self.now >= deadline:
            return "time_limit"
        return None

    def checkpoint(self, deadline):
        # Called only by live measurement, outside the timed interval.
        if self.cancelled():
            self._stop_cancel = True
            raise bench.MeasurementStopped("cancelled")
        if self.clock() - self.start >= deadline:
            self._stop_cancel = False
            raise bench.MeasurementStopped("time_limit")

    def seal(self):
        if self.saved is not None and any(True for _ in self.saved):
            raise ValueError("unused search observations")


class Evaluation:
    def __init__(self, journal, runner, baseline, run_id, task="D01"):
        self.io, self.runner = journal, runner
        self.spec, self.cases, self.groups = load_task(task)
        self.baseline = baseline
        self.manifest = dict(task=self.spec.id, version=self.spec.version,
                             task_hash=bench._task_hash(self.spec, self.cases),
                             inputs=fingerprints(self.groups), protocol=PROTOCOL,
                             worker=digest(worker_for(task)), image=IMAGE, options=OPTIONS)
        self.key = digest([run_id, self.manifest, baseline])
        self.pilots = {}
        self.seen = set()
        self.measured_ns = 0

    def probe(self):
        env = self.io.take("probe", self.key, lambda: self.runner.doctor())
        if env == {"status": "not_started"}:
            return env
        validate_probe(env)
        if "probe_container" in env:
            claim(self.seen, env["probe_container"])
        return env

    def gate(self, name, source):
        candidate = Candidate(id=name, source=source)
        seq = len(self.io.events)
        raw = self.io.take("gate", digest([self.key, name, candidate.sha256]),
                           lambda: self.runner.execute(candidate, self.cases).model_dump(), subject=name)
        if raw == {"status": "not_started"}:
            return dict(event=seq, sha256=candidate.sha256, status="not_started",
                        feedback={"status": "cancelled"})
        execution = ExecutionResult.from_archive(raw)
        if execution.container:
            claim(self.seen, execution.container)
        verdict = judge(execution, self.cases)
        status = verdict.status if execution.cleanup_verified else "runner_unavailable"
        public = {"status": status}
        # Never forward raw logs, hidden/random cases, exception text or performance inputs.
        if status == "wrong_answer":
            for case in self.spec.examples:
                if verdict.case_id == case.id:
                    public["example"] = dict(case.model_dump(mode="json"), index=verdict.index,
                                             actual=verdict.actual[:len(case.expected) + 1])
        return dict(event=seq, sha256=candidate.sha256, status=status, feedback=public)

    def pair(self, name, source, gate, deadline):
        calibration = name == "identical"
        pilots = self.pilots.copy()
        key = digest([self.key, name, gate, self.io.events[gate["event"]], pilots])

        def measure():
            entry = dict(name=name, attempts=[])
            if self.io.abandoned_key == key:
                entry["attempts"].append(dict(state="abandoned", reason="process_interruption", samples=[]))
            bench._measure(entry, self.groups, pilots, baseline=self.baseline, candidate=source, task=self.spec.id,
                           checkpoint=lambda: self.io.checkpoint(deadline),
                           before_retry=self.io.recorder.retry if self.io.recorder else None)
            for trial in entry["attempts"]:
                trial["binding"] = digest([key, trial])
            return entry["attempts"]

        seq = len(self.io.events)
        trials = self.io.take("timing", key, measure, subject=name)
        if not isinstance(trials, list) or not 1 <= len(trials) <= 2:
            raise ValueError("invalid search timing attempts")
        total = 0
        abandoned = trials[0]["state"] == "abandoned"
        for index, trial in enumerate(trials):
            body = {k: v for k, v in trial.items() if k != "binding"}
            if digest([key, body]) != trial["binding"]:
                raise ValueError("unbound search timing")
            if abandoned and index == 0:
                if len(trials) != 2 or body != dict(state="abandoned", reason="process_interruption", samples=[]):
                    raise ValueError("invalid interrupted pair")
                continue
            total += check_trial(name, trial, self.pilots, self.seen, search=True)
        start = self.io.now
        self.io.tick()
        if total > self.io.now - start:
            raise ValueError("search wall time shorter than measured work")
        self.measured_ns += total
        summary = bench.analyze(dict(name=name, gate="eligible", attempts=trials[1:] if abandoned else trials),
                                self.pilots, candidate=source, baseline=self.baseline, interrupted_first=abandoned)
        failure = trials[-1].get("failure", {})
        if failure.get("kind") == "control" and self.io.stop(deadline) != failure["detail"]:
            raise ValueError("inconsistent controller interruption")
        if calibration and source != self.baseline:
            raise ValueError("invalid control source")
        return dict(event=seq, summary=summary, prefixes=[len(t["samples"]) for t in trials],
                    failure_code=failure.get("code"))


def public_timing(timing):
    s = timing["summary"]
    feedback = {"status": s["decision"]}
    if timing["failure_code"]:
        feedback["code"] = timing["failure_code"]
    if "retest" in s:
        result = s["retest"]
        feedback.update(G=result["G"], worst=result["worst"], interval=result["interval"],
                        loads={k: v["median"] for k, v in result["loads"].items()})
    return feedback


def head_to_head(task, incumbent_source, challenger_source, *, incumbent_id="incumbent",
                 challenger_id="challenger", runner=None):
    """Independent incumbent-vs-challenger paired comparison entry point for agents."""
    from evolab.evaluator.head_to_head import run_comparison
    return run_comparison(
        task,
        incumbent_source,
        challenger_source,
        incumbent_id=incumbent_id,
        challenger_id=challenger_id,
        runner=runner,
    )
