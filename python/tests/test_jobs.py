"""Claude's jobs directory, read-only: saved respawn flags and pins."""

import json
from pathlib import Path

from agent_sessions.claude import jobs


def write_job(home: Path, job_id: str, **fields: object) -> None:
    folder = jobs.jobs_dir(home) / job_id
    folder.mkdir(parents=True)
    (folder / "state.json").write_text(json.dumps(fields))


def test_not_present(home: Path) -> None:
    assert jobs.read_jobs(home) == jobs.JobsRead(status="not present")


def test_jobs_and_pins(home: Path) -> None:
    write_job(
        home,
        "0a0a0a0a",
        state="blocked",
        detail="idle",
        sessionId="00000000-0000-4000-8000-00000000000a",
        cwd="/home/user/project",
        respawnFlags=["--remote-control", "demo", "--permission-mode", "plan", 7],
    )
    write_job(home, "0b0b0b0b", state="done")
    (jobs.jobs_dir(home) / "pins.json").write_text(json.dumps(["0a0a0a0a", 3]))
    read = jobs.read_jobs(home)
    assert read.status == "ok"
    assert read.pins == ("0a0a0a0a",)
    assert read.jobs["0a0a0a0a"].respawn_flags == (
        "--remote-control",
        "demo",
        "--permission-mode",
        "plan",
    )
    assert read.jobs["0a0a0a0a"].cwd == "/home/user/project"
    assert read.jobs["0b0b0b0b"].respawn_flags == ()


def test_broken_files_are_reported(home: Path) -> None:
    folder = jobs.jobs_dir(home) / "0c0c0c0c"
    folder.mkdir(parents=True)
    (folder / "state.json").write_text("{bad")
    write_job(home, "0d0d0d0d", state="done")
    (jobs.jobs_dir(home) / "0e0e0e0e").mkdir()
    (jobs.jobs_dir(home) / "0e0e0e0e" / "state.json").write_text("[]")
    read = jobs.read_jobs(home)
    assert read.status == "cannot read: state.json of 0c0c0c0c, 0e0e0e0e"
    assert set(read.jobs) == {"0d0d0d0d"}
    (jobs.jobs_dir(home) / "pins.json").write_text("nope")
    assert jobs.read_jobs(home).status.endswith("pins.json is not JSON")
    (jobs.jobs_dir(home) / "pins.json").write_text("{}")
    assert jobs.read_jobs(home).status.endswith("pins.json is not a list")
