from pathlib import Path

from evolab.verification import replay


def simulated_probe():
    env = replay(Path(__file__).resolve().parents[1] / "examples", "latest")["environment"]
    return dict(env, protocol_bytes=4194304, probe_container="test-probe", probe_cleanup_verified=True)
