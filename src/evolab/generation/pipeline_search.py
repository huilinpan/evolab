"""Deterministic controller. All effects pass through a durable dispatch slot."""
from evolab.agent.pipeline_journal import Stop
from evolab.contracts import digest
from evolab.generation import function_repair, function_runner, generated_timing as timing
from evolab.generation.generated_tree import GeneratedTree, sha
from evolab.generation.repair import LIMIT


class PipelineSearch:
    def __init__(self, journal, provider, spec, public, private, publish):
        self.log, self.provider, self.publish = journal, provider, publish
        self.spec, self.public, self.private = spec, public, private
        self.examples = [row.model_dump() for row in public]
        self.config = journal.config
        self.tree = GeneratedTree(spec)
        self.calls = []
        self.stop = None
        self.comparison = None
        self.selected = None

    def check(self, key, source, *, final=False):
        phase = "accept" if final else "development"
        def run():
            return function_runner.verify(self.spec,source,self.public,self.private if final else [],
                                          self.log.checkpoint)
        return self.log.take(phase+"-"+key,phase,dict(source=sha(source),plan=self.config["acceptance"]),
                             run, units=0)

    def submit(self, action, parent=None, failure=None):
        index = len(self.calls)
        parent_id = parent["id"] if parent else None
        identity = parent["sha256"] if parent else None
        def dispatch(*ticket):
            return self.provider.propose_step(index,self.spec,self.examples,action,identity,
                                             self.tree.source(parent_id) if parent else None,failure,*ticket)
        request = dict(binding=self.log.binding,index=index,action=action,parent=identity,
                       parent_id=parent_id,feedback=digest(failure))
        try:
            proposal = self.log.take(f"proposal-{index}",action,request,dispatch,
                                     preflight=getattr(self.provider,"preflight",None))
        except Stop as exc:
            if str(exc) not in ("budget_exhausted","route_limit","output_budget_exhausted","missing_credential"):
                raise
            self.stop = str(exc)
            return None
        self.calls.append(proposal["cost"])
        if "error" in proposal:
            self.stop = proposal["error"]
            return None
        node = self.tree.add(proposal["source"],action,parent_id,proposal["cost"],self.check)
        self.publish(node["path"],proposal["source"].encode())
        if node["status"] in {"runner_unavailable","cleanup_failed","protocol_error","timeout","memory_limit"}:
            self.stop = node["status"]
        return node

    def sample(self):
        node = self.submit("generate")
        previous = None
        for attempt in range(LIMIT+1):
            if not node or self.stop or node["status"] not in function_repair.REPAIRABLE:
                return
            result = node["development"]
            failed = {row["id"] for row in result["public"] if row["status"] != "passed"}
            if previous is not None and not failed < previous:
                node["regressions"] = sorted(failed - previous)
                self.stop = "regression" if node["regressions"] else "no_progress"
                return
            if not self.config["review"] or not failed or not result.get("counterexample"):
                return
            def review():
                receipts = []
                finding, stop = function_repair._reproduce(
                    self.spec,self.tree.source(node["id"]),self.public,result["counterexample"],receipts,node["id"])
                return dict(finding=finding,stop=stop,executions=receipts)
            node["review"] = self.log.take("review-"+node["id"],"review",dict(source=node["sha256"],
                case=digest(result["counterexample"])),review,units=0)
            if node["review"]["stop"]:
                self.stop = node["review"]["stop"]
                return
            if not self.config["repair"] or attempt == LIMIT:
                return
            previous = failed
            node = self.submit("repair",node,node["review"]["finding"])

    def qualify(self, node):
        # Commit the chosen identity before opening the holdout. Never feed it to the model.
        self.log.take("select-"+node["id"],"selection",node["sha256"],
                      lambda:dict(id=node["id"],sha256=node["sha256"]),units=0)
        verdict = self.check(node["id"], self.tree.source(node["id"]), final=True)
        self.tree.seal(node, verdict)
        if self.tree.closed:
            self.stop = ("holdout_failed" if verdict["holdout"]["status"]!="not_started" else verdict["status"])
            return False
        return True

    def explore(self, baseline):
        parent = baseline
        for i in range(self.config["search"]):
            if self.stop:
                return
            node = self.submit("search",parent if i%2 else baseline)
            if node and node["status"]=="development_passed":
                parent = node

    def compare(self, baseline):
        if not self.config["workloads"]["final"]:
            self.stop = "no_workload"
            return
        candidates = self.tree.eligible()
        if not candidates:
            self.stop = "no_challenger"
            return
        for node in candidates:
            source = self.tree.source(node["id"])
            node["screen"] = self.log.take("screen-"+node["id"],"screen",
                dict(source=node["sha256"],loads=self.config["workloads"]["development"]),
                lambda:timing.screen(self.spec,source,checkpoint=self.log.checkpoint),units=0)
            if node["screen"]["status"]!="complete":
                self.stop = node["screen"]["status"]
                return
        challenger = min(candidates,key=lambda n:timing.score(n["screen"]))
        self.selected = challenger["id"]
        if not self.qualify(challenger):
            return
        first, last = self.tree.source(baseline["id"]), self.tree.source(self.selected)
        binding = dict(first=sha(first),challenger=sha(last),plan=self.config["workloads"])
        self.comparison = self.log.take("paired","comparison",binding,
            lambda:timing.compare(self.spec,first,last,checkpoint=self.log.checkpoint),units=0)
        timing.audit(self.spec,first,last,self.comparison)
        self.stop = self.comparison["summary"]["reason"]

    def run(self):
        for _ in range(self.config["samples"]):
            self.sample()
            if self.stop:
                break
        eligible = self.tree.eligible()
        if not eligible:
            self.stop = self.stop or "no_eligible_candidate"
        elif not self.private:
            self.stop = "examples_only"
        elif self.stop in (None,"budget_exhausted","replay_miss","route_limit","output_budget_exhausted"):
            baseline = eligible[0]
            if self.qualify(baseline):
                self.publish("baseline.py",self.tree.source(baseline["id"]).encode())
                self.explore(baseline)
                if not self.stop and self.config["optimize"]:
                    self.compare(baseline)
        chosen = self.tree.baseline
        if self.comparison and self.comparison["summary"]["winner"]=="challenger":
            chosen = self.selected
        return dict(nodes=self.tree.nodes, calls=self.calls, baseline=self.tree.baseline, challenger=self.selected,
                    recommended=chosen, stop=self.stop or "verified", timing=self.comparison)
