"""Nightly synthetic simulation and the separate self-hosted capture replay."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tools.pcap_replay import test_source

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "nightly.yml"


def load() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text())
    return data


def test_it_runs_on_a_schedule_and_by_hand_only() -> None:
    triggers = load()[True]  # YAML 1.1 reads the key `on` as a boolean
    assert set(triggers) == {"schedule", "workflow_dispatch"}


def test_it_runs_on_the_capture_runner_when_the_repository_has_one() -> None:
    job = load()["jobs"]["long-replay"]
    assert job["runs-on"] == ["self-hosted", "linux", "testdata"]
    assert job["if"] == "vars.NIGHTLY_RUNNER == 'true'"
    assert load()["permissions"] == {"contents": "read"}


def test_it_runs_the_long_feed_and_every_capture() -> None:
    steps = {s.get("name"): s for s in load()["jobs"]["long-replay"]["steps"]}
    feed = steps["Feed decode, a million messages per port"]
    assert int(feed["env"]["FEED_MESSAGES"]) >= 1_000_000
    assert "tb/top/test_top_feed.py" in feed["run"]
    captures = steps["Every capture through the decode"]["run"]
    assert "tools/pcap_replay/test_source.py -k capture_day" in captures
    assert hasattr(test_source, "test_capture_day_into_sim_wrap_feed")


def test_hosted_job_is_independent_of_the_capture_runner() -> None:
    workflow = load()
    job = workflow["jobs"]["synthetic"]
    assert job["runs-on"] == "ubuntu-latest"
    assert "if" not in job and "needs" not in job
    assert "TESTDATA_DIR" not in str(job) and "capture_day" not in str(job)
    assert job["timeout-minutes"] and workflow["concurrency"]
    assert job["env"]["GOLDEN_FULL_WAITS"] == "1"
    assert "GOLDEN_SYNTH_EVENTS" not in str(job)
    assert job["env"]["T2T_EXTRA_OFFSET"] == "1"
    assert int(job["env"]["T2T_RANDOM_PACKETS"]) == 5000
    commands = "\n".join(s.get("run", "") for s in job["steps"])
    step_env = [s.get("env", {}) for s in job["steps"]]
    assert {"GOLDEN_LANE": "4"} in step_env and {"GOLDEN_FEED_PORT": "1"} in step_env
    assert "T2T_RANDOM_SEED" in commands and "date -u" in commands
    for path in (
        "tb/top/test_top_t2t_golden.py",
        "tb/top/test_top_t2t_trigger.py",
        "tb/l5_t2t/test_t2t_top_trigger.py",
    ):
        assert path in commands and (ROOT / path).is_file()
    upload = job["steps"][-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert "coverage-*.yaml" in upload["with"]["path"]
    assert "latency.json" in upload["with"]["path"]
