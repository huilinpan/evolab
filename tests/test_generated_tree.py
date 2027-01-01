"""Generated functions have independent roots and immutable verified baselines."""
import pytest

from test_general_repair import BAD, GOOD, MID
from test_open_generation import fixture
from evolab.generation.function_spec import parse


@pytest.fixture
def tree():
    from evolab.generation.generated_tree import GeneratedTree
    return GeneratedTree(parse(fixture("runs")))


def insert(tree, source, *, action="generate", parent=None, status="examples_passed", seen=None):
    def gate(key, text):
        if seen is not None:
            seen.append(key)
        return dict(status=status, executions=[])
    return tree.add(source, action, parent, {"origin":"replay","slot":len(tree.nodes)}, gate)


def test_independent_samples_repair_and_derivation(tree):
    first=insert(tree, BAD, status="wrong_answer")
    fixed=insert(tree, GOOD, action="repair", parent=first["id"])
    another=insert(tree, MID)
    assert first["parent_id"] is another["parent_id"] is None
    assert fixed["parent_sha256"]==first["sha256"]
    assert tree.eligible()==[fixed,another]
    tree.seal(fixed, {"status":"verified","deliverable":True})
    child=insert(tree, GOOD.replace("+= 1","+= 2"),action="search",parent=fixed["id"])
    tree.seal(child, {"status":"verified","deliverable":True})
    assert tree.baseline==fixed["id"] and tree.source(fixed["id"])==GOOD
    assert child["parent_sha256"]==fixed["sha256"]
    assert tree.nodes[0]["cost"]["slot"]==0


@pytest.mark.parametrize("action,parent",[("generate","n0"),("search",None),("repair",None),
    ("repair","n9"),("search","n0"),("unexpected","n0")])
def test_invalid_parents_never_dispatched(tree,action,parent):
    insert(tree,BAD,status="wrong_answer")
    with pytest.raises(ValueError):
        insert(tree,GOOD,action=action,parent=parent)
    assert len(tree.nodes)==1


def test_duplicate_ast_across_branches_is_not_a_trial(tree):
    seen=[]
    root=insert(tree,GOOD,seen=seen)
    duplicate=insert(tree,"# same function\n"+GOOD+"\n",seen=seen)
    assert duplicate["reused"]==root["id"] and duplicate["status"]=="duplicate"
    assert len(seen)==1 and tree.eligible()==[root]
    tree.seal(root,dict(status="verified",deliverable=True))
    repeated=insert(tree,GOOD,action="search",parent=root["id"],seen=seen)
    assert repeated["reused"]==root["id"] and len(seen)==1


def test_invalid_or_wrong_cannot_qualify(tree):
    seen=[]
    invalid=insert(tree,"def wrong(x): return x",seen=seen)
    assert invalid["status"]=="invalid_source" and seen==[]
    wrong=insert(tree,BAD,status="wrong_answer")
    for node in (wrong,invalid):
        with pytest.raises(ValueError):
            tree.seal(node, {"status":"verified","deliverable":True})
    assert tree.baseline is None


@pytest.mark.parametrize("status",["wrong_answer","examples_passed","runner_unavailable","cleanup_failed"])
def test_no_second_chance_after_private_failure(tree,status):
    chosen=insert(tree,GOOD)
    tree.seal(chosen,dict(status=status,deliverable=False))
    assert tree.baseline is None and tree.closed
    with pytest.raises(ValueError):
        insert(tree,MID)


def test_wrong_challenger_does_not_replace_first(tree):
    base=insert(tree,GOOD)
    tree.seal(base,dict(status="verified",deliverable=True))
    bad=insert(tree,BAD,action="search",parent=base["id"])
    tree.seal(bad,dict(status="wrong_answer",deliverable=False))
    assert tree.closed and tree.baseline==base["id"]
    assert not tree.eligible()
