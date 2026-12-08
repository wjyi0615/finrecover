import json
import os
import shutil
import subprocess
from pathlib import Path


def test_launcher_rejects_targets_links_and_stale_success(tmp_path):
    demo = tmp_path / "demo"
    demo.mkdir()
    script = shutil.copy(Path(__file__).parents[2] / "demo/run-recovery-drill.sh", demo)
    # Simulate a startup failure without touching a real Docker daemon.
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o700)

    def launch(*args):
        return subprocess.run(
            [script, *args],
            cwd=tmp_path,
            env={"PATH": f"{tmp_path}:{os.defpath}"},
            capture_output=True,
            timeout=5,
        )

    report = tmp_path / "recovery-report.json"
    assert launch("--target", "private-canary").returncode == 2
    assert not report.exists()
    report.write_text("keep")
    assert launch().returncode == 1 and report.read_text() == "keep"
    report.rename(tmp_path / "other")
    report.symlink_to(tmp_path / "other")
    assert launch().returncode == 1 and report.is_symlink()
    report.unlink()
    report.write_text(json.dumps(dict(demo="finrecover-synthetic-v1", status="passed")))
    failed = launch()
    assert failed.returncode == 1 and b"completed" not in failed.stdout
    assert json.loads(report.read_text())["status"] == "incomplete"
    assert not (tmp_path / ".recovery-report.lock").exists()
