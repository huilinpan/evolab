"""Explicit local engine integration. Only controlled diagnostic streams."""
import os

import pytest

from evolab import benchmark,repo_execution
from evolab.runner import supervisor

pytestmark=[pytest.mark.docker,pytest.mark.skipif(os.environ.get("EVOLAB_DOCKER_TESTS")!="1",
                                                  reason="requires local Docker")]


@pytest.mark.parametrize("program,reason", [
    ("import sys;sys.stdin.read();sys.stderr.write('a'*65537)", "output_limit"),
    ("import sys;sys.stdin.read();sys.stdout.write('a'*4194305)", "protocol_limit"),
    ("import time;time.sleep(30)", "timeout"),
    ("raise SystemExit(137)", "runtime_error"),
])
def test_bounded_transport_and_removal(monkeypatch,program,reason):
    with benchmark.exclusive():
        probe=supervisor.ready()
        monkeypatch.setattr(supervisor,"WORKER",program)
        event=supervisor.run(b"{}",probe["image_id"])
        assert event["instance"] and event["instance"]==event["cleanup_instance"]
        assert event["removed"] is True
        actual,_=repo_execution._envelope(event,probe["image_id"])
        print(reason,event["name"],actual,"removed",event["removed"])
        assert actual==reason
