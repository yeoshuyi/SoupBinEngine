"""Start the longest board simulations early on separate xdist workers."""

import os

import pytest

LONG_TESTS = (
    "tb/top/test_top_feed.py::test_sim_wrap_feed_port_",
    "tb/top/test_top_t2t_golden.py::test_top_t2t_golden[",
    "tb/top/test_top_t2t_mux.py::test_top_t2t_mux",
)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    if workers < 2:
        return
    # xdist's default load scheduler hands out consecutive chunks. Grouping
    # all slow items at the front would give them to the same worker.
    chunk = 1 if len(items) < 2 * workers else max(2, len(items) // (4 * workers))
    long = [item for item in items if item.nodeid.startswith(LONG_TESTS)]
    for item in long:
        items.remove(item)
    for i, item in enumerate(long):
        items.insert(i * chunk, item)
