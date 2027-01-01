"""A forest of independently sampled functions, with a single retained baseline."""
import hashlib

from evolab.generation.function_runner import check_source
from evolab.generation.function_repair import REPAIRABLE


def sha(source):
    return hashlib.sha256(source.encode()).hexdigest()


class GeneratedTree:
    def __init__(self, spec):
        self.spec = spec
        self.nodes = []
        self._by_id = {}
        self._sources = {}
        self._seen = {}
        self.baseline = None
        self.closed = False

    def source(self, node_id):
        return self._sources[node_id]

    def eligible(self):
        return [n for n in self.nodes if n["status"] == "development_passed"] if not self.closed else []

    def add(self, source, action, parent_id, cost, gate):
        parent = self._by_id.get(parent_id)
        if self.closed or not (
            action == "generate" and parent_id is None and self.baseline is None
            or action == "repair" and parent and parent["status"] in REPAIRABLE and not self.baseline
            or action == "search" and self.baseline and parent and parent["status"] in ("verified", "development_passed")
        ):
            raise ValueError("illegal parent or closed tree")
        key = f"n{len(self.nodes)}"
        node = dict(id=key, action=action, parent_id=parent_id,
                    parent_sha256=parent["sha256"] if parent else None,
                    sha256=sha(source), cost=cost, path=f"versions/{key}.py")
        try:
            identifier = check_source(self.spec, source)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            node.update(status="invalid_source")
        else:
            node.update(ast_sha256=identifier)
            if identifier in self._seen:
                node.update(status="duplicate", reused=self._seen[identifier])
            else:
                development = gate(key, source)
                status = development["status"]
                node.update(development=development,
                            status="development_passed" if status=="examples_passed" else status)
                self._seen[identifier] = key
        self.nodes.append(node)
        self._by_id[key] = node
        self._sources[key] = source
        return node

    def seal(self, node, result):
        if (self.closed or self._by_id.get(node["id"]) is not node
                or node["status"] != "development_passed"):
            raise ValueError("only a selected development version can be judged")
        node["acceptance"] = result
        if result["status"] == "verified" and result["deliverable"] is True:
            node["status"] = "verified"
            if self.baseline is None:
                self.baseline = node["id"]
        else:
            node["status"] = result["status"]
            self.closed = True
