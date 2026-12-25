"""The nightly long-replay workflow: it runs only on the self-hosted capture runner, never for a
pull request, and its steps select tests that exist."""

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
