"""Read-path cost guard (qfg-hcu43.7).

CPython has no exact allocation counter, so the guard pins two deterministic
proxies for one typed read, after warmup, on the integration-test-data bench
workload (``bench/scenarios.yaml``: log-level and flag-targeted, every case,
telemetry off and at defaults):

* Python-level function calls made by the read (``sys.setprofile`` ``call``
  events);
* the tracemalloc peak, in bytes above the starting level, of that one read.

The per-call context is built before measuring, as the bench's ``per_call``
mode builds it fresh for each read. Ceilings sit just above what the code
needs today and only apply on the pinned CPython minor (other minors run the
measurement, so it cannot rot, but do not compare it). Wall-clock time is
never asserted here; ``scripts/bench.py`` records it.

What this guard catches: the per-install derivations (property paths, one-of
sets, regexes, weighted variants), the string fast path for one-of, the read
merge's cheap type check, and anything that adds Python-level work or
allocation to a read. What it cannot see, because the work is C-level or
skipped work makes no extra Python calls: the context-telemetry fast path
(guarded by the fast-path hit ratio in ``test_context_telemetry_fast_path.py``)
and lock-free store reads (guarded by ``test_store_snapshot.py``, which holds
the lock on another thread).

To re-pin after a deliberate change, run with ``READ_COST_PRINT=1`` and
``-s`` on the pinned minor and copy the printed table. If the pin moves to
3.12 or later, ``sys.monitoring`` is the cheaper counter there; the numbers
would need re-measuring either way.
"""

from __future__ import annotations

import os
import sys
import tracemalloc
from typing import Any, Callable, Dict, Tuple

import pytest
import yaml

from quonfig import Quonfig

PINNED_MINOR = (3, 11)

ITD_DIR = os.environ.get("INTEGRATION_TEST_DATA_DIR") or os.path.join(
    os.path.dirname(__file__), "../../../integration-test-data"
)
SCENARIOS = os.path.join(ITD_DIR, "bench", "scenarios.yaml")

# (scenario/case, telemetry) -> (max Python calls, max peak bytes).
# Measured on CPython 3.11.5 at this change: actual calls + 3, actual bytes
# rounded up to the next 128 above +15%. The log-level byte ceilings were
# re-pinned (896 -> 1,280; measured 688 -> 1,056) when the read merge went
# back to copying each namespace, so a read works from its own snapshot. Before the change (3.2.0) log-level/d
# made 67 / 76 calls and peaked at 1,752 bytes; flag-targeted/default made
# 141 / 151 calls and peaked at 3,904 bytes.
CEILINGS: Dict[Tuple[str, str], Tuple[int, int]] = {
    ("flag-targeted/listed", "off"): (25, 896),
    ("flag-targeted/segment", "off"): (37, 1024),
    ("flag-targeted/rollout-in", "off"): (42, 1024),
    ("flag-targeted/rollout-out", "off"): (42, 1024),
    ("flag-targeted/default", "off"): (37, 1024),
    ("flag-targeted/listed", "default"): (36, 896),
    ("flag-targeted/segment", "default"): (48, 1024),
    ("flag-targeted/rollout-in", "default"): (55, 1024),
    ("flag-targeted/rollout-out", "default"): (55, 1024),
    ("flag-targeted/default", "default"): (48, 1024),
    ("log-level/a", "off"): (28, 1280),
    ("log-level/b", "off"): (28, 1280),
    ("log-level/c", "off"): (34, 1280),
    ("log-level/d", "off"): (30, 1280),
    ("log-level/a", "default"): (36, 1280),
    ("log-level/b", "default"): (36, 1280),
    ("log-level/c", "default"): (42, 1280),
    ("log-level/d", "default"): (38, 1280),
}


def _python_calls(fn: Callable[[], Any]) -> int:
    calls = 0

    def profiler(frame: Any, event: str, arg: Any) -> None:
        nonlocal calls
        if event == "call":
            calls += 1

    sys.setprofile(profiler)
    try:
        fn()
    finally:
        sys.setprofile(None)
    return calls


def _peak_bytes(fn: Callable[[], Any]) -> int:
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base, _ = tracemalloc.get_traced_memory()
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak - base


def _fresh(context: Dict[str, Any]) -> Dict[str, Any]:
    return {name: dict(values) for name, values in context.items()}


def _measure(monkeypatch: pytest.MonkeyPatch) -> Dict[Tuple[str, str], Tuple[int, int]]:
    if not os.path.isfile(SCENARIOS):
        pytest.fail(
            f"{SCENARIOS} not found: check out integration-test-data v2026.12.09+ next to "
            "sdk-python or set INTEGRATION_TEST_DATA_DIR. This test never skips."
        )
    for name in [n for n in os.environ if n.startswith("QUONFIG_")]:
        monkeypatch.delenv(name)
    with open(SCENARIOS, encoding="utf-8") as f:
        spec = yaml.safe_load(f)
    workspace = os.path.join(os.path.dirname(SCENARIOS), spec["workspace"])
    measured: Dict[Tuple[str, str], Tuple[int, int]] = {}
    for scenario in spec["scenarios"]:
        if scenario["id"] not in ("log-level", "flag-targeted"):
            continue
        for telemetry in ("off", "default"):
            kwargs: Dict[str, Any] = {
                "datadir": workspace,
                "environment": spec["environment"],
                "enable_quonfig_user_context": False,
            }
            if scenario.get("global_context") is not None:
                kwargs["global_context"] = scenario["global_context"]
            if telemetry == "off":
                kwargs.update(collect_evaluation_summaries=False, context_upload_mode="none")
            else:
                kwargs.update(
                    sdk_key="123-production-bench-SDK", telemetry_url="http://127.0.0.1:9"
                )
            client = Quonfig(**kwargs).init()
            try:
                getter = getattr(client, "get_" + scenario["getter"])
                key = scenario["key"]
                for case in scenario["cases"]:
                    for _ in range(50):  # steady state: caches, dedup, rate limits
                        getter(key, contexts=_fresh(case["context"]))
                    ctx_a, ctx_b = _fresh(case["context"]), _fresh(case["context"])
                    calls = _python_calls(lambda: getter(key, contexts=ctx_a)) - 1  # the lambda
                    peak = _peak_bytes(lambda: getter(key, contexts=ctx_b))
                    measured[(f"{scenario['id']}/{case['id']}", telemetry)] = (calls, peak)
            finally:
                client.close()
    return measured


def test_read_path_cost_within_ceilings(monkeypatch: pytest.MonkeyPatch) -> None:
    measured = _measure(monkeypatch)
    if os.environ.get("READ_COST_PRINT"):
        for k, v in sorted(measured.items()):
            print(f"    {k!r}: {v},")
    assert set(measured) == set(CEILINGS), "bench scenarios changed: re-pin CEILINGS"
    if sys.version_info[:2] != PINNED_MINOR:
        return  # measured, but ceilings are only for the pinned minor
    over = {
        k: (got, CEILINGS[k])
        for k, got in measured.items()
        if got[0] > CEILINGS[k][0] or got[1] > CEILINGS[k][1]
    }
    assert not over, f"read-path cost above ceiling (got, ceiling): {over}"
