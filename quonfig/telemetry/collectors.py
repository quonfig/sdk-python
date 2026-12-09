from __future__ import annotations

import datetime
import decimal
import math
import threading
import time
import uuid
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from ..reason import field_type_for_value, marshal_selected_value
from ..types import Contexts, EvalResult
from .models import (
    ContextShape,
    ContextShapes,
    EvalSummaries,
    EvaluationCounter,
    EvaluationSummary,
    ExampleContext,
    ExampleContexts,
    Failover,
    TelemetryEvent,
)


def _millis() -> int:
    return int(time.time() * 1000)


_DROP = object()
# Deeper than any real context value; stops a pathological nesting from
# raising RecursionError on the evaluating thread.
_MAX_TELEMETRY_DEPTH = 32


def telemetry_context_value(value: Any) -> Any:
    """Return a copy of a context value that is safe to keep for example-context
    telemetry, or ``_DROP`` when the value is a kind telemetry cannot send
    (qfg-goi1.2.36).

    The copy is taken at record time so the flush never sees the caller's own
    objects (a later mutation does not change the example) and the window
    always serializes with ``json.dumps(allow_nan=False)``: one non-JSON value
    used to drop the whole window. Dicts, lists and tuples are copied; value
    types that have a canonical string form are rendered to it (``uuid.UUID``,
    ``datetime``/``date``/``time`` as ISO 8601, ``Decimal``), so a UUID-typed
    key still identifies the example. Dropped: NaN/Infinity, a container that
    closes a reference cycle, nesting deeper than 32, and any other object.
    Dict keys are rendered with ``str``. Mirrors sdk-go
    ``telemetryContextValue`` (qfg-goi1.2.44, qfg-goi1.2.46).
    """
    return _telemetry_value_on_path(value, ())


def _telemetry_value_on_path(value: Any, path: Tuple[int, ...]) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _DROP
    if isinstance(value, (datetime.date, datetime.time)):
        # datetime.datetime is a datetime.date subclass.
        return value.isoformat()
    if isinstance(value, (uuid.UUID, decimal.Decimal)):
        if isinstance(value, decimal.Decimal) and not value.is_finite():
            return _DROP
        return str(value)
    if isinstance(value, (dict, list, tuple)):
        ref = id(value)
        if ref in path or len(path) >= _MAX_TELEMETRY_DEPTH:
            return _DROP
        child_path = path + (ref,)
        if isinstance(value, dict):
            out: Dict[str, Any] = {}
            for k, v in value.items():
                c = _telemetry_value_on_path(v, child_path)
                if c is not _DROP:
                    out[str(k)] = c
            return out
        items = []
        for v in value:
            c = _telemetry_value_on_path(v, child_path)
            if c is not _DROP:
                items.append(c)
        return items
    return _DROP


# Context-telemetry fast path (qfg-hcu43.7). When a read's context adds nothing
# (every field's shape is already recorded; the example is inside its rate
# limit), the collectors return before taking their lock, without computing
# type codes or copying anything. Only tests turn it off, to check that the
# flushed payloads are byte-identical with and without it
# (tests/unit/test_context_telemetry_fast_path.py).
_CONTEXT_FAST_PATH = True


def _copy_contexts_for_telemetry(contexts: Contexts) -> Contexts:
    out: Contexts = {}
    for ns, vals in contexts.items():
        if not isinstance(vals, dict):
            continue
        # Start from a fresh top-level copy of the namespace, as the client's
        # merged context always was before the evaluation path stopped
        # copying namespaces (qfg-hcu43.7). It only matters for the cycle
        # check: a value that refers back to the namespace dict itself is
        # copied once more before the cycle is cut, exactly as before.
        copied = telemetry_context_value(dict(vals))
        if copied is not _DROP:
            out[ns] = copied
    return out


class EvaluationSummaryCollector:
    """Aggregates evaluation events into per-key counters with reason + selectedValue."""

    def __init__(self, enabled: bool = True, max_data_size: int = 10_000) -> None:
        self._enabled = enabled
        self._max_data_size = max_data_size
        self._lock = threading.Lock()
        # (config_key, config_type) -> counter_key -> {count, meta}
        self._data: Dict[Tuple, Dict[str, dict]] = defaultdict(dict)
        self._start_millis = _millis()

    def is_enabled(self) -> bool:
        return self._enabled

    def disable(self) -> None:
        """Stop aggregating and discard the window (telemetry disabled on 401/403/404)."""
        with self._lock:
            self._enabled = False
            self._data.clear()

    def record(self, result: EvalResult) -> None:
        if not self._enabled:
            return
        if result.config_id is None:
            return
        if result.config_type == "log_level":
            return
        if result.resolved_value is None and result.reason in ("MISSING", "ERROR"):
            return

        resolved = result.resolved_value
        display_value = marshal_selected_value(resolved)
        # Wire selected_value is the redacted form for confidential /
        # encrypted values. Mirrors Reforge SDK's reportable_wrapped_value
        # (sdk_reforge/config_value_unwrapper.py:69-78). When not redacted,
        # selected_value == display_value.
        if result.reportable_value is not None:
            selected_value = marshal_selected_value(result.reportable_value)
        else:
            selected_value = display_value

        wv_idx = result.weighted_value_index if result.weighted_value_index >= 0 else None
        counter_key = (
            result.config_id,
            result.row_index or 0,
            wv_idx,
            str(selected_value),
        )
        group_key = (result.config_key, result.config_type)

        with self._lock:
            if len(self._data) >= self._max_data_size and group_key not in self._data:
                return
            group = self._data[group_key]
            ck = str(counter_key)
            if ck not in group:
                group[ck] = {
                    "config_id": result.config_id,
                    "conditional_value_index": result.row_index or 0,
                    "config_row_index": 0,
                    "selected_value": selected_value,
                    "display_value": display_value,
                    "reason": result.telemetry_reason,
                    "weighted_value_index": wv_idx,
                    "count": 0,
                }
            group[ck]["count"] += 1

    def drain(self) -> Optional[TelemetryEvent]:
        with self._lock:
            if not self._data:
                return None
            data = dict(self._data)
            start = self._start_millis
            self._data.clear()
            self._start_millis = _millis()

        end = _millis()
        summaries: List[EvaluationSummary] = []
        for (config_key, config_type), group in data.items():
            counters = [
                EvaluationCounter(
                    config_id=meta["config_id"],
                    conditional_value_index=meta["conditional_value_index"],
                    config_row_index=meta["config_row_index"],
                    selected_value=meta["selected_value"],
                    count=meta["count"],
                    reason=meta["reason"],
                    weighted_value_index=meta["weighted_value_index"],
                    display_value=meta.get("display_value", meta["selected_value"]),
                )
                for meta in group.values()
            ]
            summaries.append(EvaluationSummary(key=config_key, type=config_type, counters=counters))

        return TelemetryEvent(summaries=EvalSummaries(start=start, end=end, summaries=summaries))


class ContextShapeCollector:
    """Tracks field names and their type codes per context namespace.

    ``max_data_size`` caps the distinct ``(namespace, field)`` pairs per window
    (P6, qfg-y8je.7): a new pair beyond the cap is not recorded, pairs already
    present are untouched.
    """

    def __init__(
        self, context_upload_mode: str = "periodic_example", max_data_size: int = 10_000
    ) -> None:
        self._enabled = context_upload_mode != "none"
        self._max_data_size = max_data_size
        self._lock = threading.Lock()
        self._shapes: Dict[str, Dict[str, int]] = defaultdict(dict)
        self._field_count = 0
        # Reads answered by the fast path (test visibility only).
        self.fast_path_hits = 0

    def is_enabled(self) -> bool:
        return self._enabled

    def disable(self) -> None:
        """Stop aggregating and discard the window (telemetry disabled on 401/403/404)."""
        with self._lock:
            self._enabled = False
            self._shapes.clear()
            self._field_count = 0

    def record(self, contexts: Contexts) -> None:
        if not self._enabled:
            return
        if _CONTEXT_FAST_PATH and self._all_known(contexts):
            # Nothing new: the locked loop below would change nothing.
            self.fast_path_hits += 1
            return
        with self._lock:
            for namespace, values in contexts.items():
                if not isinstance(values, dict):
                    continue
                shape = self._shapes.get(namespace)
                for field_name, value in values.items():
                    if shape is not None and field_name in shape:
                        continue
                    if self._field_count >= self._max_data_size:
                        break
                    if shape is None:
                        shape = self._shapes[namespace]
                    shape[field_name] = field_type_for_value(value)
                    self._field_count += 1

    def _all_known(self, contexts: Contexts) -> bool:
        """True when every field of every dict namespace is already in the
        window. Reads without the lock: each lookup is atomic, and a drain
        racing with it orders the read before the drain, as the lock would."""
        shapes = self._shapes
        for namespace, values in contexts.items():
            if not isinstance(values, dict) or not values:
                continue
            shape = shapes.get(namespace)
            if shape is None:
                return False
            for field_name in values:
                if field_name not in shape:
                    return False
        return True

    def drain(self) -> Optional[TelemetryEvent]:
        with self._lock:
            if not self._shapes:
                return None
            shapes = {ns: dict(ft) for ns, ft in self._shapes.items()}
            self._shapes.clear()
            self._field_count = 0

        if not shapes:
            return None

        return TelemetryEvent(
            context_shapes=ContextShapes(
                shapes=[ContextShape(name=ns, field_types=ft) for ns, ft in shapes.items()]
            )
        )


class ExampleContextCollector:
    """Collects sampled example contexts, deduplicating by key value."""

    def __init__(
        self,
        context_upload_mode: str = "periodic_example",
        max_data_size: int = 10_000,
        rate_limit_ms: int = 3_600_000,
        max_seen: int = 100_000,
    ) -> None:
        self._enabled = context_upload_mode == "periodic_example"
        self._max_data_size = max_data_size
        self._rate_limit_ms = rate_limit_ms
        # Bound on the rate-limit map (P6, qfg-y8je.7): it outlives the window,
        # so without a cap it grows with distinct context keys per hour.
        self._max_seen = max_seen
        self._lock = threading.Lock()
        self._examples: List[Tuple[int, Contexts]] = []
        self._seen: Dict[str, int] = {}
        # Reads answered by the fast path (test visibility only).
        self.fast_path_hits = 0

    def is_enabled(self) -> bool:
        return self._enabled

    def disable(self) -> None:
        """Stop aggregating and discard the window (telemetry disabled on 401/403/404)."""
        with self._lock:
            self._enabled = False
            self._examples.clear()
            self._seen.clear()

    def record(self, contexts: Contexts) -> None:
        if not self._enabled:
            return
        key = self._group_key(contexts)
        if not key:
            return
        now = _millis()
        if _CONTEXT_FAST_PATH:
            # Already recorded within the rate limit: the locked check below
            # would return too. Read without the lock (one atomic lookup).
            last = self._seen.get(key)
            if last is not None and now - last < self._rate_limit_ms:
                self.fast_path_hits += 1
                return
        with self._lock:
            if len(self._examples) >= self._max_data_size:
                return
            last_seen = self._seen.get(key)
            if last_seen is not None and now - last_seen < self._rate_limit_ms:
                return
            if last_seen is None and len(self._seen) >= self._max_seen:
                self._prune_cache()
                if len(self._seen) >= self._max_seen:
                    return  # drop newest
            # Copy at record time, never at flush (qfg-goi1.2.36).
            self._examples.append((now, _copy_contexts_for_telemetry(contexts)))
            self._seen[key] = now

    def drain(self) -> Optional[TelemetryEvent]:
        with self._lock:
            if not self._examples:
                return None
            examples = list(self._examples)
            self._examples.clear()
            self._prune_cache()

        result: List[ExampleContext] = []
        for timestamp, contexts in examples:
            context_list = [
                {"type": ns, "values": dict(vals)}
                for ns, vals in contexts.items()
                if isinstance(vals, dict)
            ]
            result.append(
                ExampleContext(
                    timestamp=timestamp,
                    context_set={"contexts": context_list},
                )
            )

        return TelemetryEvent(example_contexts=ExampleContexts(examples=result))

    def _group_key(self, contexts: Contexts) -> str:
        parts = []
        for ctx in contexts.values():
            if not isinstance(ctx, dict):
                continue
            key = ctx.get("key") or ctx.get("tracking_id")
            if key is not None:
                parts.append(str(key))
        if len(parts) < 2:
            # Same string as the join below, without the sort.
            return parts[0] if parts else ""
        return "|".join(sorted(parts))

    def _prune_cache(self) -> None:
        now = _millis()
        self._seen = {k: v for k, v in self._seen.items() if now - v < self._rate_limit_ms}


class FailoverCollector:
    """Accumulates failover-behavior counters over a flush window (qfg-41nh.18).

    Tracks how many config-fetch cycles fired the parallel hedge's secondary leg
    (``hedge_fired``), how many STRICTLY OLDER payloads the reject-older
    ordering guard dropped (``guard_rejected`` — an equal-generation
    re-delivery is a silent no-op and is NOT counted, qfg-rr5b), and which
    upstream leg served each successful HTTP install
    (``resolved_from_primary`` / ``resolved_from_secondary``). Every
    counter is additive and carries no user data. The collector is independently
    thread-safe (its own lock) and is written directly from the failover call
    sites rather than through a queue — the call rate is per-config-refresh, not
    per-evaluation, so a plain lock has negligible overhead. Mirrors sdk-go's
    ``FailoverAggregator``.

    ``resolved_from_lkg`` is reserved (last-known-good resolution) and is always
    0 for backend SDKs; it exists to keep the wire shape identical across SDKs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = True
        self._start = 0  # unix millis; set on the first record of a window
        self._hedge_fired = 0
        self._guard_rejected = 0
        self._resolved_from_primary = 0
        self._resolved_from_secondary = 0
        self._resolved_from_lkg = 0

    def disable(self) -> None:
        """Stop counting (telemetry disabled on 401/403/404)."""
        with self._lock:
            self._enabled = False

    def _ensure_start(self) -> None:
        """Stamp the window start on the first record. Caller holds the lock."""
        if self._start == 0:
            self._start = _millis()

    def record_hedge_fired(self) -> None:
        """Count one config-fetch cycle whose hedge fired the secondary leg
        (the primary was slow or errored)."""
        with self._lock:
            if not self._enabled:
                return
            self._ensure_start()
            self._hedge_fired += 1

    def record_guard_rejected(self) -> None:
        """Count one install dropped by the reject-older ordering guard (an
        equal-or-older snapshot on any install path, HTTP or SSE)."""
        with self._lock:
            if not self._enabled:
                return
            self._ensure_start()
            self._guard_rejected += 1

    def record_resolved_from(self, source_index: int) -> None:
        """Count one successful HTTP install by the leg that served it:
        ``source_index`` 0 is the primary, any index > 0 is a
        failover/secondary leg. A negative index (SSE/datadir install with no
        HTTP leg) is ignored."""
        if source_index < 0:
            return
        with self._lock:
            if not self._enabled:
                return
            self._ensure_start()
            if source_index == 0:
                self._resolved_from_primary += 1
            else:
                self._resolved_from_secondary += 1

    def drain(self) -> Optional[TelemetryEvent]:
        """Return the window's counters as a TelemetryEvent and reset state.
        Returns ``None`` if no failover activity occurred (every counter zero),
        so a healthy steady-state client emits no failover event at all."""
        with self._lock:
            if (
                self._hedge_fired == 0
                and self._guard_rejected == 0
                and self._resolved_from_primary == 0
                and self._resolved_from_secondary == 0
                and self._resolved_from_lkg == 0
            ):
                return None

            event = TelemetryEvent(
                failover=Failover(
                    start=self._start,
                    end=_millis(),
                    hedge_fired=self._hedge_fired,
                    guard_rejected=self._guard_rejected,
                    resolved_from_primary=self._resolved_from_primary,
                    resolved_from_secondary=self._resolved_from_secondary,
                    resolved_from_lkg=self._resolved_from_lkg,
                )
            )

            self._start = 0
            self._hedge_fired = 0
            self._guard_rejected = 0
            self._resolved_from_primary = 0
            self._resolved_from_secondary = 0
            self._resolved_from_lkg = 0

            return event
