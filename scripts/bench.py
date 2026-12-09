#!/usr/bin/env python
"""Benchmark runner for integration-test-data ``bench/`` (bead qfg-hcu43.7).

Follows ``integration-test-data/bench/README.md`` ("Rules for every runner"):

* loads ``bench/workspace`` through the public datadir loader, environment and
  global context from ``scenarios.yaml``;
* times the public typed getter only (``get_bool`` / ``get_string``); ``miss``
  calls ``get_bool(key, default=False)``, which returns the default (no
  exception is raised, so none is caught in the loop);
* checks every case once before warmup (log-level case ``c``: 200 times) and
  fails the run on a mismatch;
* telemetry ``off`` (no SDK key, ``collect_evaluation_summaries=False``,
  ``context_upload_mode="none"``) and ``default`` (SDK key
  ``123-production-bench-SDK`` and ``telemetry_url`` pointing at a local sink
  that answers 200; every other telemetry setting at its default, the SDK's own
  sender). For ``default`` the sink must have received a POST before
  measuring: the runner calls the public ``flush()`` once after the
  correctness check and fails if nothing arrived. sdk-python records nothing
  for a missing-key read, so for ``miss`` (whose window is empty) the runner
  first makes one read of ``bench.flag.static`` on the same client, before
  warmup, to prove the sender runs;
* context ``per_call`` (a fresh dict literal built inside the timed loop on
  every operation), ``reused`` (one dict built before the loop) and ``none``;
* single thread; warmup of at least 1 s and 10,000 operations; the median of
  at least 5 measured runs of at least 1 s each.

CPython has no exact allocation counter, so ``allocs_per_op`` and
``bytes_per_op`` are null and ``alloc_method`` is ``n/a``.

This is a tool a person runs, not a CI gate. Wall-clock numbers depend on the
machine and on what else it is doing.

Usage (from the sdk-python directory)::

    poetry run python scripts/bench.py                 # JSON lines on stdout
    poetry run python scripts/bench.py --out bench.jsonl
    poetry run python scripts/bench.py --scenario log-level --runs 7

integration-test-data is found the way the generated tests find it: a sibling
checkout at ``../integration-test-data``. ``--itd PATH`` or
``INTEGRATION_TEST_DATA_DIR`` overrides that.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from quonfig import Quonfig  # noqa: E402

BENCH_SDK_KEY = "123-production-bench-SDK"


class Sink:
    """Local telemetry endpoint: 200 to everything, body discarded."""

    def __init__(self) -> None:
        self.posts = 0
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                sink.posts += 1
                self._answer()

            def do_GET(self) -> None:  # noqa: N802
                self._answer()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def literal_builder(context: Dict[str, Any]) -> Callable[[], Dict[str, Any]]:
    """A function whose body is the context as a Python dict literal, so each
    call builds a fresh nested dict from literal values (README, per_call)."""
    return eval("lambda: " + repr(context))  # noqa: S307 - our own repr of YAML data


def cpu_name() -> str:
    name = ""
    try:
        if sys.platform == "darwin":
            name = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        elif os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("model name"):
                        name = line.split(":", 1)[1].strip()
                        break
    except OSError:
        pass
    return f"{name or platform.processor() or 'unknown'} {platform.machine()}".strip()


def sdk_version() -> str:
    version = "unknown"
    with open(os.path.join(REPO, "pyproject.toml"), encoding="utf-8") as f:
        for line in f:
            if line.startswith("version = "):
                version = line.split("=", 1)[1].strip().strip('"')
                break
    sha = subprocess.run(
        ["git", "-C", REPO, "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return f"{version}+{sha}" if sha else version


def check(scenario: Dict[str, Any], case: Dict[str, Any], value: Any) -> None:
    exp = case["expected"]
    where = f"{scenario['id']}/{case['id']}"
    if "value" in exp:
        ok = value == exp["value"] and type(value) is type(exp["value"])
    elif "one_of" in exp:
        ok = value in exp["one_of"]
    else:
        # found: false. get_bool(key, default=False) reports "not found" by
        # returning the default.
        ok = value is False
    if not ok:
        raise SystemExit(f"correctness check failed for {where}: got {value!r}, expected {exp}")


def time_runs(op: Callable[[int], None], runs: int, min_seconds: float) -> float:
    """Warm up, calibrate an op count so one run lasts >= min_seconds, then
    return the median ns/op over ``runs`` runs."""
    # Warmup: at least 1 s and 10,000 operations.
    n, start = 0, time.perf_counter()
    while n < 10_000 or time.perf_counter() - start < 1.0:
        op(1000)
        n += 1000
    # Calibrate.
    count = 1000
    while True:
        t0 = time.perf_counter_ns()
        op(count)
        elapsed = time.perf_counter_ns() - t0
        if elapsed >= min_seconds * 1e9:
            break
        count = int(count * max(2.0, 1.2 * min_seconds * 1e9 / max(elapsed, 1)))
    samples: List[float] = []
    for _ in range(runs):
        t0 = time.perf_counter_ns()
        op(count)
        samples.append((time.perf_counter_ns() - t0) / count)
    return statistics.median(samples)


def make_op(
    client: Quonfig,
    scenario: Dict[str, Any],
    context: Optional[Dict[str, Any]],
    mode: str,
) -> Callable[[int], None]:
    key = scenario["key"]
    if scenario["getter"] == "bool":
        getter = client.get_bool
    else:
        getter = client.get_string
    if scenario["id"] == "miss":

        def op(n: int) -> None:
            for _ in range(n):
                getter(key, False)

        return op
    if mode == "none":

        def op(n: int) -> None:
            for _ in range(n):
                getter(key)

        return op
    if mode == "reused":
        ctx = literal_builder(context or {})()

        def op(n: int) -> None:
            for _ in range(n):
                getter(key, contexts=ctx)

        return op
    build = literal_builder(context or {})

    def op(n: int) -> None:
        for _ in range(n):
            getter(key, contexts=build())

    return op


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--itd", default=os.environ.get("INTEGRATION_TEST_DATA_DIR"))
    parser.add_argument("--out", help="write JSON lines here instead of stdout")
    parser.add_argument("--scenario", action="append", help="only these scenario ids")
    parser.add_argument("--runs", type=int, default=5, help="measured runs (>= 5)")
    parser.add_argument("--min-seconds", type=float, default=1.0, help="per run (>= 1)")
    args = parser.parse_args()
    if args.runs < 5 or args.min_seconds < 1.0:
        parser.error("bench/README.md requires at least 5 runs of at least 1 s")

    itd = args.itd or os.path.join(REPO, "..", "integration-test-data")
    scenarios_file = os.path.join(itd, "bench", "scenarios.yaml")
    if not os.path.isfile(scenarios_file):
        raise SystemExit(f"{scenarios_file} not found (integration-test-data v2026.12.09+)")
    with open(scenarios_file, encoding="utf-8") as f:
        spec = yaml.safe_load(f)
    workspace = os.path.join(os.path.dirname(scenarios_file), spec["workspace"])

    # Same rule as the golden replay: no ambient QUONFIG_* setting (dev
    # context, domain, SDK key) may change what is measured.
    for name in [n for n in os.environ if n.startswith("QUONFIG_")]:
        del os.environ[name]

    common = {
        "sdk": "sdk-python",
        "sdk_version": sdk_version(),
        "runtime": f"{platform.python_implementation()} {platform.python_version()}",
        "cpu": cpu_name(),
    }
    out = open(args.out, "w", encoding="utf-8") if args.out else sys.stdout
    sink = Sink()
    try:
        for scenario in spec["scenarios"]:
            if args.scenario and scenario["id"] not in args.scenario:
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
                    kwargs["collect_evaluation_summaries"] = False
                    kwargs["context_upload_mode"] = "none"
                else:
                    kwargs["sdk_key"] = BENCH_SDK_KEY
                    kwargs["telemetry_url"] = sink.url
                client = Quonfig(**kwargs).init()
                try:
                    for case in scenario["cases"]:
                        context = case["context"]
                        times = 200 if "one_of" in case["expected"] else 1
                        for _ in range(times):
                            if scenario["id"] == "miss":
                                value = client.get_bool(scenario["key"], False)
                            elif context is None:
                                value = getattr(client, "get_" + scenario["getter"])(
                                    scenario["key"]
                                )
                            else:
                                value = getattr(client, "get_" + scenario["getter"])(
                                    scenario["key"], contexts=literal_builder(context)()
                                )
                            check(scenario, case, value)
                    if telemetry == "default":
                        before = sink.posts
                        client.flush()
                        if sink.posts <= before and scenario["id"] == "miss":
                            # sdk-python records no telemetry for a read of a
                            # missing key, so a miss-only window is empty and
                            # flush() sends nothing. Prove this client's sender
                            # runs with one read of an existing bench key.
                            client.get_bool("bench.flag.static", False)
                            client.flush()
                        if sink.posts <= before:
                            raise SystemExit("telemetry sink received no POST: not 'default'")
                    modes = (
                        ["none"]
                        if all(c["context"] is None for c in scenario["cases"])
                        else [
                            "per_call",
                            "reused",
                        ]
                    )
                    for case in scenario["cases"]:
                        for mode in modes:
                            op = make_op(client, scenario, case["context"], mode)
                            ns = time_runs(op, args.runs, args.min_seconds)
                            line = {
                                "scenario": scenario["id"],
                                "case": case["id"],
                                "telemetry": telemetry,
                                "context_mode": mode,
                                "ns_per_op": round(ns, 1),
                                "allocs_per_op": None,
                                "bytes_per_op": None,
                                "alloc_method": "n/a",
                                **common,
                                "date": datetime.datetime.now(datetime.timezone.utc)
                                .replace(microsecond=0)
                                .isoformat()
                                .replace("+00:00", "Z"),
                                "scenarios_version": spec["version"],
                            }
                            print(json.dumps(line), file=out, flush=True)
                            print(
                                f"{scenario['id']}/{case['id']} {telemetry} {mode}: {ns:.0f} ns/op",
                                file=sys.stderr,
                            )
                finally:
                    client.close()
    finally:
        sink.close()
        if out is not sys.stdout:
            out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
