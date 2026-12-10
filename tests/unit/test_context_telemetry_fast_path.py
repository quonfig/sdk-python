"""Differential test for the context-telemetry fast path (qfg-hcu43.7).

The same sequence of public-client operations runs twice, once with the fast
path on and once with it off (the test-only switch
``collectors._CONTEXT_FAST_PATH``), on a fixed clock and a fixed instance
hash. Every flushed window must be byte-identical. The run with the fast path
on must also have answered a large share of reads from it, so the comparison
is known to exercise it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from quonfig import Quonfig
from quonfig.telemetry import collectors

FLAG = {
    "id": "flag-id",
    "key": "flag.targeted",
    "type": "feature_flag",
    "valueType": "bool",
    "sendToClientSdk": False,
    "default": {
        "rules": [
            {
                "criteria": [
                    {
                        "propertyName": "user.key",
                        "operator": "PROP_IS_ONE_OF",
                        "valueToMatch": {"type": "string_list", "value": ["u1", "u2"]},
                    }
                ],
                "value": {"type": "bool", "value": True},
            },
            {
                "criteria": [
                    {
                        "propertyName": "user.country",
                        "operator": "PROP_IS_ONE_OF",
                        "valueToMatch": {"type": "string_list", "value": ["US"]},
                    }
                ],
                "value": {
                    "type": "weighted_values",
                    "value": {
                        "hashByPropertyName": "user.key",
                        "weightedValues": [
                            {"weight": 1, "value": {"type": "bool", "value": True}},
                            {"weight": 1, "value": {"type": "bool", "value": False}},
                        ],
                    },
                },
            },
            {"criteria": [{"operator": "ALWAYS_TRUE"}], "value": {"type": "bool", "value": False}},
        ]
    },
}

LOG_LEVEL = {
    "id": "ll-id",
    "key": "log-level.app",
    "type": "log_level",
    "valueType": "log_level",
    "sendToClientSdk": False,
    "default": {
        "rules": [
            {
                "criteria": [
                    {
                        "propertyName": "quonfig-sdk-logging.key",
                        "operator": "PROP_STARTS_WITH_ONE_OF",
                        "valueToMatch": {"type": "string_list", "value": ["app.db"]},
                    }
                ],
                "value": {"type": "log_level", "value": "DEBUG"},
            },
            {
                "criteria": [{"operator": "ALWAYS_TRUE"}],
                "value": {"type": "log_level", "value": "WARN"},
            },
        ]
    },
}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000_000

    def __call__(self) -> int:
        return self.now


def _workspace(tmp_path: Path) -> str:
    ws = tmp_path / "ws"
    for sub in ("feature-flags", "log-levels"):
        (ws / sub).mkdir(parents=True)
    (ws / "quonfig.json").write_text(json.dumps({"environments": ["Production"]}))
    (ws / "feature-flags" / "flag.targeted.json").write_text(json.dumps(FLAG))
    (ws / "log-levels" / "log-level.app.json").write_text(json.dumps(LOG_LEVEL))
    return str(ws)


def _contexts() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i in range(40):
        user = {"key": f"u{i % 7}", "country": "US" if i % 3 else "DE"}
        if i % 5 == 3:
            user["plan"] = "pro"  # a new field once "user" is already known
        if i == 17:
            user["beta"] = True  # and another, later, of a new type
        ctx: Dict[str, Any] = {"user": user}
        if i % 4 == 0:
            ctx["device"] = {"os": "mac", "tracking_id": f"d{i % 2}"}
        if i % 11 == 0:
            ctx["team"] = None  # non-mapping namespace: skipped
        out.append(ctx)
    return out


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast: bool) -> Dict[str, Any]:
    clock = _Clock()
    monkeypatch.setattr(collectors, "_millis", clock)
    monkeypatch.setattr(collectors, "_CONTEXT_FAST_PATH", fast)
    client = Quonfig(
        datadir=_workspace(tmp_path / ("fast" if fast else "slow")),
        environment="Production",
        enable_quonfig_user_context=False,
        sdk_key="123-production-diff-SDK",
        telemetry_url="http://127.0.0.1:9",
        global_context={"app": {"key": "api", "role": "primary"}},
        logger_key="log-level.app",
    ).init()
    reporter = client._telemetry
    assert reporter is not None
    reporter.instance_hash = "fixed-instance"
    windows: List[bytes] = []
    try:
        for round_no in range(3):
            for ctx in _contexts():
                clock.now += 7
                client.get_bool("flag.targeted", contexts=ctx)
                client.get_bool("flag.targeted", contexts=ctx)  # same context again
                client.get_bool_details("flag.targeted", contexts=ctx)
                client.should_log(logger_path="app.db.pool", desired_level="info", contexts=ctx)
                with client.scoped_context({"request": {"route": "r", "key": "req-1"}}):
                    client.get_bool("flag.targeted", contexts=ctx)
                client.with_context(ctx).get_bool("flag.targeted")
            body = reporter._serialize_window()
            assert body is not None
            windows.append(body)
            # Past the example rate limit, so the next round records again.
            clock.now += 3_600_001 if round_no == 0 else 10
        hits = {
            "shapes": reporter._ctx_collector.fast_path_hits,
            "examples": reporter._example_collector.fast_path_hits,
        }
    finally:
        client.close()
    return {"windows": windows, "hits": hits}


def test_flushed_windows_identical_with_and_without_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = _run(tmp_path, monkeypatch, fast=False)
    fast = _run(tmp_path, monkeypatch, fast=True)

    assert slow["hits"] == {"shapes": 0, "examples": 0}
    assert len(fast["windows"]) == len(slow["windows"]) == 3
    for i, (a, b) in enumerate(zip(slow["windows"], fast["windows"])):
        assert a == b, f"window {i} differs"

    # The windows must carry what the fast path decides about.
    first = json.loads(slow["windows"][0])
    kinds = {k for event in first["events"] for k in event}
    assert {"contextShapes", "exampleContexts", "summaries"} <= kinds, kinds

    # 3 rounds x 40 contexts x 6 recorded reads = 720 reads per collector.
    # Nearly all of them repeat a shape already recorded and an example inside
    # its rate limit; fail if the fast path answered too few to matter.
    reads = 3 * 40 * 6
    assert fast["hits"]["shapes"] >= reads * 0.9, fast["hits"]
    assert fast["hits"]["examples"] >= reads * 0.8, fast["hits"]


def test_fast_path_ships_on() -> None:
    assert collectors._CONTEXT_FAST_PATH is True


def test_self_referencing_namespace_example_matches_copied_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read merge copies each namespace, so a namespace that refers to
    itself is cut one level down in the example, as in 3.2.0."""
    monkeypatch.setattr(collectors, "_millis", _Clock())
    client = Quonfig(
        datadir=_workspace(tmp_path),
        environment="Production",
        enable_quonfig_user_context=False,
        sdk_key="123-production-diff-SDK",
        telemetry_url="http://127.0.0.1:9",
    ).init()
    try:
        user: Dict[str, Any] = {"key": "u"}
        user["self"] = user
        client.get_bool("flag.targeted", contexts={"user": user})
        reporter = client._telemetry
        assert reporter is not None
        body = json.loads(reporter._serialize_window() or b"{}")
    finally:
        client.close()
    examples = [e for e in body["events"] if "exampleContexts" in e][0]
    ctx = examples["exampleContexts"]["examples"][0]["contextSet"]["contexts"][0]
    assert ctx == {"type": "user", "values": {"key": "u", "self": {"key": "u"}}}


def test_caller_mutating_its_context_mid_read_keeps_telemetry_and_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller (on another thread, unsynchronised) may change the dict it
    passed while a read runs. The read works from its own copy of each
    namespace, as 3.2.0 did: the shape and example records still land, and
    what is recorded is the context as it was when the read started. The
    mutation is injected deterministically at the point where the shape
    collector runs Python code inside its loop over the namespace."""
    monkeypatch.setattr(collectors, "_millis", _Clock())
    client = Quonfig(
        datadir=_workspace(tmp_path),
        environment="Production",
        enable_quonfig_user_context=False,
        sdk_key="123-production-diff-SDK",
        telemetry_url="http://127.0.0.1:9",
    ).init()
    user: Dict[str, Any] = {"key": "u1", "country": "US"}
    real = collectors.field_type_for_value

    def racing_field_type(value: Any) -> int:
        user["late"] = "added"  # the other thread adds a key mid-loop
        return real(value)

    monkeypatch.setattr(collectors, "field_type_for_value", racing_field_type)
    try:
        assert client.get_bool("flag.targeted", contexts={"user": user}) is True
        reporter = client._telemetry
        assert reporter is not None
        body = json.loads(reporter._serialize_window() or b"{}")
    finally:
        client.close()
    by_kind = {k: v for event in body["events"] for k, v in event.items()}
    assert "contextShapes" in by_kind, by_kind.keys()
    assert "exampleContexts" in by_kind, by_kind.keys()
    shapes = {s["name"]: s["fieldTypes"] for s in by_kind["contextShapes"]["shapes"]}
    assert set(shapes["user"]) == {"key", "country"}
    ctx = by_kind["exampleContexts"]["examples"][0]["contextSet"]["contexts"][0]
    assert ctx == {"type": "user", "values": {"key": "u1", "country": "US"}}
