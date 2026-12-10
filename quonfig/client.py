from __future__ import annotations

import contextlib
import datetime
import logging
import math
import os
import random
import re
import threading
import time
import uuid
import warnings
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

    from .bound_client import BoundQuonfig
    from .types import ConfigEnvelope, ConfigResponse

from ._fork import register_instance
from .context import (
    get_thread_context,
    merge_contexts,
    merge_contexts_for_read,
    pop_scoped_context,
    push_scoped_context,
)
from .evaluator import Evaluator
from .exceptions import (
    QuonfigEnvVarCoerceError,
    QuonfigError,
    QuonfigInitError,
    QuonfigInitTimeoutError,
    QuonfigKeyNotFoundError,
    QuonfigTypeMismatchError,
)
from .resolver import LOG_LEVEL_ORDER, Resolver, compute_reportable_value_for
from .store import ConfigStore
from .transport import (
    CycleOutcome,
    FallbackPoller,
    Transport,
    is_auth_class_status,
    is_timeout_error,
)
from .types import (
    QUONFIG_SDK_LOGGING_CONTEXT_KEY_PROP,
    QUONFIG_SDK_LOGGING_CONTEXT_NAME,
    Contexts,
    EvalResult,
    EvaluationDetails,
)

logger = logging.getLogger(__name__)

_NO_DEFAULT = object()

# Outcome text for the never-raising ``*_details`` reads.
_DETAILS_ERROR_OUTCOME = 'returning reason "ERROR" with no value'


# Largest integer a double holds exactly (2^53-1). An int read of a stored
# double succeeds only within +/- this bound, matching the int grammar
# ``qfg verify`` enforces and sdk-go's ``maxSafeInt``.
_MAX_SAFE_INT = 2**53 - 1

# Outcomes of ``_typed_value`` other than success.
_MISMATCH = "mismatch"
_MALFORMED = "malformed"

# Getter vocabulary -> the config type named in a type-mismatch message.
_EXPECTED_TYPE_NAMES = {
    "string": "string",
    "bool": "bool",
    "int": "int",
    "float": "double",
    "string_list": "string_list",
    "json": "json",
    "duration": "duration",
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _typed_value(value: Any, value_type: str, expected: str) -> tuple[Any, Optional[str]]:
    """The typed-getter contract (qfg-zvyy), shared by the plain and
    ``*_details`` getters so they always agree.

    ``value`` is the resolved native value, ``value_type`` the config type of
    the Value it came from, and ``expected`` the getter's type. Returns
    ``(value, None)`` on success, or ``(None, _MISMATCH)`` /
    ``(None, _MALFORMED)``. There is no string coercion: a stored ``"false"``
    is never a bool and ``"3"`` is never an int. The only conversions are the
    safe int <-> double ones: a double getter reads an int (30 -> 30.0), and
    an int getter reads a double only when it is whole and within
    +/-(2^53-1) (3.0 -> 3). It never truncates.
    """
    if expected == "any":
        return value, None
    if expected == "string":
        if value_type in ("string", "log_level") and isinstance(value, str):
            return value, None
        return None, _MISMATCH
    if expected == "bool":
        if value_type == "bool" and isinstance(value, bool):
            return value, None
        return None, _MISMATCH
    if expected == "int":
        if value_type == "int":
            if isinstance(value, int) and not isinstance(value, bool):
                return value, None
            return None, _MALFORMED
        if value_type == "double":
            if not _is_number(value):
                return None, _MALFORMED
            f = float(value)
            if math.isfinite(f) and f.is_integer() and abs(f) <= _MAX_SAFE_INT:
                return int(f), None
            return None, _MISMATCH
        return None, _MISMATCH
    if expected == "float":
        if value_type in ("double", "int"):
            if not _is_number(value) or (value_type == "int" and not isinstance(value, int)):
                return None, _MALFORMED
            try:
                return float(value), None
            except OverflowError:
                # An int too large for a double has no safe conversion.
                return None, _MISMATCH
        return None, _MISMATCH
    if expected == "string_list":
        if value_type == "string_list" and isinstance(value, list):
            return [str(x) for x in value], None
        return None, _MISMATCH
    if expected == "json":
        if value_type == "json":
            return value, None
        return None, _MISMATCH
    if expected == "duration":
        if value_type == "duration" and _is_number(value):
            try:
                return float(value), None
            except OverflowError:
                return None, _MISMATCH
        return None, _MISMATCH
    return value, None


def _resolved_value_type(result: EvalResult) -> str:
    """Config type of the Value a read resolved to: the selected variant of a
    weighted value, or the config's declared ``valueType`` for an ENV_VAR
    (``provided``) value or a Value without a type."""
    value = result.value
    vtype = getattr(value, "type", "") or ""
    if vtype == "weighted_values":
        vtype = ""
        raw = value.value
        variants = raw.get("weightedValues") if isinstance(raw, dict) else None
        idx = result.weighted_value_index
        if isinstance(variants, list) and 0 <= idx < len(variants):
            entry = variants[idx]
            selected = entry.get("value") if isinstance(entry, dict) else None
            if isinstance(selected, dict):
                vtype = str(selected.get("type") or "")
    if vtype in ("", "provided", "weighted_values"):
        vtype = result.value_type or ""
    return vtype


def _typed_read_error(key: str, value_type: str, expected: str, kind: str) -> QuonfigError:
    """The error for a failed typed read. Names the key and the types, never
    the value (it may be a secret)."""
    want = _EXPECTED_TYPE_NAMES.get(expected, expected)
    if kind == _MALFORMED:
        return QuonfigEnvVarCoerceError(f'Config "{key}" has a malformed {value_type} value')
    return QuonfigTypeMismatchError(
        f'Config "{key}" has type {value_type or "unknown"}, expected {want}'
    )


# Default domain that governs the api/sse/telemetry URL defaults. A single
# `QUONFIG_DOMAIN` env var lets ops point staging-hosted services at the
# staging control plane without per-URL overrides — this mirrors the CLI
# (`cli/src/util/domain-urls.ts`) and the rest of the SDK fleet.
_DEFAULT_DOMAIN = "quonfig.com"


# on_init_failure (qfg-9p4i.8, 2.0.0). Spec:
# project/plans/2026-10-05-init-failure-design.md sections B.1-B.3.
_INIT_FAILURE_MODES = ("fail", "wait", "continue")
# Deprecated 1.x spellings, accepted with a one-time WARN (B.2).
_INIT_FAILURE_ALIASES = {"raise": "fail", "return": "continue", "return_zero_value": "continue"}
# Aliases already warned about in this process (one WARN each, not per client).
_WARNED_INIT_ALIASES: Set[str] = set()
_WARNED_INIT_ALIASES_LOCK = threading.Lock()


def _normalize_on_init_failure(value: Optional[str]) -> str:
    """Canonical mode for an ``on_init_failure`` spelling. A leading ``:``
    (the old YAML / Ruby-symbol form) and case are ignored. Unknown values
    raise ``ValueError`` so a typo cannot silently select a mode."""
    raw = "fail" if value is None else str(value)
    spelled = raw.lstrip(":").strip().lower()
    if spelled in _INIT_FAILURE_MODES:
        return spelled
    if spelled in _INIT_FAILURE_ALIASES:
        canonical = _INIT_FAILURE_ALIASES[spelled]
        with _WARNED_INIT_ALIASES_LOCK:
            first = spelled not in _WARNED_INIT_ALIASES
            _WARNED_INIT_ALIASES.add(spelled)
        if first:
            logger.warning(
                '[quonfig] on_init_failure="%s" is deprecated; use "%s"',
                spelled,
                canonical,
                extra={"event": "quonfig.init.deprecated_option"},
            )
        return canonical
    raise ValueError(
        f"on_init_failure must be one of fail, wait, continue (got {value!r}); "
        "raise, return and return_zero_value are deprecated aliases"
    )


def _fmt_seconds(ms: int) -> str:
    """``10000`` -> ``10s``, ``500`` -> ``0.5s`` (log-line timeout rendering)."""
    secs = ms / 1000.0
    return f"{secs:.0f}s" if secs == int(secs) else f"{secs:g}s"


def _fmt_since(seconds: float) -> str:
    """``42`` -> ``42s``, ``330`` -> ``5m30s``."""
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    return f"{whole // 60}m{whole % 60:02d}s"


def _host_of(url: str) -> str:
    """host[:port] of a base URL (no userinfo, path or query), for log lines."""
    parts = urlsplit(url)
    if not parts.hostname:
        return url
    return f"{parts.hostname}:{parts.port}" if parts.port is not None else parts.hostname


_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/?#\s]*@")


def _redact_userinfo(text: str) -> str:
    """Strip ``user:pass@`` from any URL in ``text`` (init log lines and the
    init error carry hosts only; design Decision 9)."""
    return _USERINFO_RE.sub(r"\1", text)


def _derive_defaults(domain: str) -> tuple[List[str], str]:
    """Derive (api_urls, telemetry_url) from a domain.

    Two api_urls (primary + secondary) so the transport's failover loop has
    something to fail over to. SSE URLs are derived from api_urls at use
    time by `Transport._current_stream_url` — no separate domain-derived
    SSE URL is stored.
    """
    api_urls = [f"https://primary.{domain}", f"https://secondary.{domain}"]
    telemetry_url = f"https://telemetry.{domain}"
    return api_urls, telemetry_url


class Quonfig:
    """
    Main Quonfig SDK client.

    Usage:
        client = Quonfig(sdk_key="sdk-...")
        client.init()
        value = client.get_string("my.key", default="fallback")
        enabled = client.is_feature_enabled("my.flag")
    """

    # Private test seam (qfg-y8je.7): the telemetry transport contract tests
    # swap in a manual clock here; ``None`` means the wall clock.
    _telemetry_clock: Optional[Any] = None

    def __init__(
        self,
        sdk_key: Optional[str] = None,
        *,
        api_urls: Optional[List[str]] = None,
        # qfg-o8zr: canonical init timeout is `init_timeout_ms` (milliseconds,
        # default 10_000). Mirrors sdk-ruby's `init_timeout_ms` (qfg-39za) and
        # sdk-node's `initTimeout` so all SDKs settle on ms. The legacy
        # `init_timeout` (seconds, float) and `initialization_timeout_sec`
        # (seconds, float) kwargs are kept as deprecated aliases for one
        # minor cycle — each emits a `DeprecationWarning` and is forwarded
        # as `value * 1000` into `_init_timeout_ms`. The canonical kwarg
        # wins when more than one is passed.
        # A value <= 0 runs exactly ONE fetch attempt (bounded by the per-leg
        # hedge abort), then applies on_init_failure: it is never "no
        # deadline" and never decides before an attempt completes.
        init_timeout_ms: int = 10_000,
        init_timeout: Optional[float] = None,
        initialization_timeout_sec: Optional[float] = None,
        # What init() does when no config loads within init_timeout_ms
        # (qfg-9p4i.8, 2.0.0): "fail" (default) raises QuonfigInitError,
        # "wait" keeps blocking, "continue" starts on code defaults. The 1.x
        # spellings "raise" / "return" / "return_zero_value" are deprecated
        # aliases of fail / continue.
        on_init_failure: str = "fail",
        global_context: Optional[Contexts] = None,
        environment: Optional[str] = None,
        telemetry_url: Optional[str] = None,
        collect_evaluation_summaries: bool = True,
        # "none" | "shapes_only" | "periodic_example"
        context_upload_mode: str = "periodic_example",
        on_no_default: str = "error",  # "error" | "warn" | "ignore"
        datadir: Optional[str] = None,
        logger_key: Optional[str] = None,
        # Real-time SSE update channel (qfg-0xj3.1). Default ``True`` — the
        # historical (and only) behavior, so existing callers are unaffected.
        # Pass ``False`` on hosts where a long-lived stream is useless or
        # harmful (serverless / Lambda, short-lived batch jobs, environments
        # that block streaming responses). Mirrors sdk-node's ``enableSSE``.
        #
        #   * ``True`` + ``fallback_poll_enabled=True`` (default): SSE is the
        #     primary channel; the Layer 2 poller engages only when SSE fails.
        #   * ``False`` + ``fallback_poll_enabled=True``: no SSE client is
        #     constructed at all and the fallback poller becomes the PRIMARY
        #     update channel — engaged right after the initial fetch is kicked
        #     off, since the SSE state edges that normally engage it never
        #     arrive.
        #   * ``False`` + ``fallback_poll_enabled=False``: initial fetch only.
        #     Config then moves only via ``refresh()`` /
        #     ``update_if_staler_than()``.
        #
        # The chosen channel is logged once at init.
        enable_sse: bool = True,
        # Layer 2 HTTP fallback poller. Off-by-default-when-SSE-is-up: only
        # engages on initial-SSE-failure or after a sustained disconnect
        # (`fallback_poll_interval_ms` * 2 grace). Replaces the previous
        # always-on parallel poll (qfg-47c2.8).
        fallback_poll_enabled: bool = True,
        fallback_poll_interval_ms: int = 60000,
        # Per-URL config-fetch deadline (qfg-7h5d.1.8). Bounds a single per-leg
        # config-fetch attempt — the initial fetch and every fallback-poller
        # fetch alike — so a hung primary aborts fast and the secondary is
        # reached inside ``init_timeout_ms`` instead of being starved until it.
        # Additive and backward-compatible: the ~3s default already makes a hung
        # upstream fail over, so existing callers need not set this. Raise it
        # only if a healthy upstream legitimately takes longer than 3s to answer
        # a config fetch; lower it to fail over even faster. Mirrors sdk-go's
        # WithConfigFetchTimeout. Applies to the HTTP config path only — the
        # long-lived SSE stream keeps its own read deadline.
        config_fetch_timeout_ms: int = 3000,
        # Parallel-failover hedge timings (qfg-7h5d.1.14). The HTTP config-fetch
        # is now a hedge: fire the primary first, and only if it is slow past
        # ``hedge_delay_ms`` OR errors fast, ALSO fire the secondary in parallel
        # (without cancelling the primary). A healthy sub-second primary answers
        # well inside the delay, so the secondary stays a cold standby and a
        # healthy system adds zero secondary load. Both are additive and
        # backward-compatible; mirror sdk-go's WithConfigFetchHedgeDelay /
        # WithConfigFetchHedgeAbort.
        #
        #   * ``hedge_delay_ms`` (~2000): how long to wait for the primary before
        #     also firing the secondary in parallel.
        #   * ``config_fetch_hedge_abort_ms`` (~6000): the per-leg hard-abort
        #     deadline on the hedged path. It MUST exceed the longest healable
        #     primary latency (so a late-but-newer primary heals forward rather
        #     than aborting) and SHOULD be < ``init_timeout_ms`` (so the init-path
        #     heal leg is not clipped) — the client logs a warning at construction
        #     if ``init_timeout_ms <= config_fetch_hedge_abort_ms``.
        hedge_delay_ms: int = 2000,
        config_fetch_hedge_abort_ms: int = 6000,
        # Cross-SDK observability hooks (mirror sdk-go's WithOnConfigUpdate /
        # WithSSEStateCallback and sdk-node's onConfigUpdate /
        # onSSEConnectionStateChange). Fire on each successful config install
        # and each SSE connection-state edge respectively. Exceptions thrown by
        # caller callbacks are caught by the SDK supervisor (chaos scenario 10).
        on_config_update: "Optional[Callable[[], None]]" = None,
        on_sse_connection_state_change: "Optional[Callable[[str], None]]" = None,
        # Opt-in datadir auto-reload (qfg-mol-3gy). When ``True`` in datadir
        # mode, the SDK watches the resolved datadir via ``watchfiles`` and
        # re-runs ``load_datadir`` on debounced bursts. Behavior:
        #
        #   * Default ``False`` — datadir mode stays silent until callers
        #     opt in. Mirrors sdk-node's ``dataDirAutoReload``.
        #   * Parse-then-swap: a mid-write / truncated envelope logs and is
        #     dropped; the previously-installed envelope keeps serving and
        #     ``on_config_update`` does NOT fire on parse failure.
        #   * Graceful degrade on read-only / immutable filesystems: if
        #     watcher registration fails (missing path, read-only fs), the
        #     SDK logs a warning and continues without auto-reload — it
        #     does NOT raise from ``init()``.
        #   * ``close()`` signals the watcher's stop event and joins the
        #     daemon thread (≤2s); no separate handle to manage.
        #   * Symlinked datadirs are resolved at start time — edits to the
        #     real target are detected; atomic retargets of the link itself
        #     are not.
        data_dir_auto_reload: bool = False,
        # Debounce window (ms) for ``data_dir_auto_reload``. Default ``200`` —
        # long enough to coalesce the 3–5 events editors emit on an atomic
        # save, short enough that interactive edits feel immediate. Has no
        # effect when ``data_dir_auto_reload`` is ``False``. See the README
        # "Datadir mode: auto-reload on file changes" section and
        # https://docs.quonfig.com/docs/how-tos/open-source-local for the
        # cross-SDK story.
        data_dir_auto_reload_debounce_ms: int = 200,
        # Dev-only: when true (or env var ``QUONFIG_DEV_CONTEXT=true``),
        # the SDK reads the per-domain tokens file written by ``qfg login``
        # (``~/.quonfig/tokens.json`` for production,
        # ``tokens-<domain-with-dashes>.json`` for staging) and merges
        # ``{"quonfig-user": {"email": ...}}`` into the global context.
        # Customer-supplied ``quonfig-user`` keys win on collision.
        # Mirrors sdk-node/sdk-go/sdk-ruby.
        #
        # Tri-state (``None`` = unset). Default ON, gated only by the
        # presence of the tokens file: production servers do not have it, so
        # injection is a no-op there by construction. Precedence: this
        # explicit option (if not ``None``) wins, else ``QUONFIG_DEV_CONTEXT``
        # (``"true"``/``"false"``), else ``True``. Pass ``False`` (or
        # ``QUONFIG_DEV_CONTEXT=false``) to opt out.
        enable_quonfig_user_context: Optional[bool] = None,
        # Telemetry transport (qfg-y8je.7; policy P1-P10 in
        # project/plans/2026-09-24-sdk-telemetry-transport-policy.md). All
        # optional; ``None`` (or a non-positive value) means the default.
        #
        #   * ``telemetry_flush_interval_ms`` (60000): one POST per interval.
        #   * ``telemetry_timeout_ms`` (15000): read timeout per POST; a server
        #     that never answers is abandoned after this long.
        #   * ``telemetry_connect_timeout_ms`` (5000): TCP connect + TLS.
        #   * ``telemetry_max_retained_batches`` (5) /
        #     ``telemetry_max_retained_bytes`` (2097152) /
        #     ``telemetry_max_retained_age_ms`` (300000): failed batches kept
        #     byte-for-byte for resend; oldest dropped past the caps.
        #   * ``telemetry_max_evaluation_summaries`` /
        #     ``telemetry_max_context_shape_fields`` /
        #     ``telemetry_max_example_contexts`` (10000 each): per-window
        #     aggregator caps; keys already recorded keep counting at the cap.
        telemetry_flush_interval_ms: Optional[int] = None,
        telemetry_timeout_ms: Optional[int] = None,
        telemetry_connect_timeout_ms: Optional[int] = None,
        telemetry_max_retained_batches: Optional[int] = None,
        telemetry_max_retained_bytes: Optional[int] = None,
        telemetry_max_retained_age_ms: Optional[int] = None,
        telemetry_max_evaluation_summaries: Optional[int] = None,
        telemetry_max_context_shape_fields: Optional[int] = None,
        telemetry_max_example_contexts: Optional[int] = None,
    ) -> None:
        # Resolve configuration from params or env vars
        # `QUONFIG_BACKEND_SDK_KEY` is the canonical auto-load var shared by
        # every Quonfig SDK (go/node/ruby/java) and the `qfg run` CLI.
        self._sdk_key = sdk_key or os.environ.get("QUONFIG_BACKEND_SDK_KEY", "")
        self._environment = environment or os.environ.get("QUONFIG_ENVIRONMENT", "")
        self._datadir = datadir or os.environ.get("QUONFIG_DIR")

        # `QUONFIG_DOMAIN` governs both api_urls and telemetry_url defaults
        # so a single env var flips a service between prod and staging.
        # Explicit kwargs (`api_urls=`, `telemetry_url=`) remain the local-dev
        # escape hatch and supersede the env-derived defaults.
        domain = os.environ.get("QUONFIG_DOMAIN", "").strip() or _DEFAULT_DOMAIN
        default_api_urls, default_telemetry_url = _derive_defaults(domain)

        explicit_api_urls = bool(api_urls)
        if api_urls:
            self._api_urls = api_urls
        else:
            self._api_urls = default_api_urls

        self._telemetry_url = telemetry_url or default_telemetry_url
        # qfg-o8zr: canonical option is `init_timeout_ms` (milliseconds). When
        # the caller passes `init_timeout_ms` explicitly it wins. Otherwise
        # the legacy seconds-based aliases (in priority order
        # `init_timeout` → `initialization_timeout_sec`) are forwarded with
        # transparent `* 1000` multiplication and emit a DeprecationWarning.
        if init_timeout is not None:
            warnings.warn(
                "Quonfig: `init_timeout` (seconds) is deprecated; use "
                "`init_timeout_ms` (milliseconds) instead. Forwarding as "
                f"init_timeout_ms={int(float(init_timeout) * 1000)}.",
                DeprecationWarning,
                stacklevel=2,
            )
        if initialization_timeout_sec is not None:
            warnings.warn(
                "Quonfig: `initialization_timeout_sec` (seconds) is deprecated; "
                "use `init_timeout_ms` (milliseconds) instead. Forwarding as "
                f"init_timeout_ms={int(float(initialization_timeout_sec) * 1000)}.",
                DeprecationWarning,
                stacklevel=2,
            )
        if init_timeout_ms != 10_000:
            # Canonical kwarg was set explicitly — it wins outright.
            self._init_timeout_ms = int(init_timeout_ms)
        elif init_timeout is not None:
            self._init_timeout_ms = int(float(init_timeout) * 1000)
        elif initialization_timeout_sec is not None:
            self._init_timeout_ms = int(float(initialization_timeout_sec) * 1000)
        else:
            self._init_timeout_ms = int(init_timeout_ms)

        self._on_init_failure = _normalize_on_init_failure(on_init_failure)
        self._on_no_default = on_no_default
        # Dev-context injection (qfg-jopa): mirror sdk-node/go/ruby behavior.
        # Customer-supplied `global_context` wins on collision because it
        # passes second to merge_contexts (later-wins).
        if enable_quonfig_user_context is not None:
            dev_context_enabled = enable_quonfig_user_context
        else:
            env_dev_context = os.environ.get("QUONFIG_DEV_CONTEXT")
            if env_dev_context == "true":
                dev_context_enabled = True
            elif env_dev_context == "false":
                dev_context_enabled = False
            else:
                dev_context_enabled = True
        dev_context: Optional[Contexts] = None
        if dev_context_enabled:
            from .dev_context import load_quonfig_user_context

            dev_context = load_quonfig_user_context(self._api_urls)
        self._global_context = merge_contexts(dev_context or {}, global_context or {})
        self._logger_key = logger_key

        self._store = ConfigStore()
        self._shutdown = threading.Event()
        self._initialized = threading.Event()
        self._init_error: Optional[Exception] = None
        # Blocking init (qfg-9p4i.8). ``_ready`` is set by the first config
        # install on any path; ``_init_wake`` wakes the init() caller when the
        # retry loop learns something; ``_init_loop_stop`` ends the init retry
        # loop once init() resolves and an update channel takes over.
        self._reset_init_state(ready=False)
        # Getter-before-init() WARN, once per client.
        self._warned_get_before_init = False
        # Polling mode: engage the poller when init() resolves.
        self._poll_engage_pending = False
        # ``init()`` has been called at least once. Read by the at-fork hook:
        # a client that was constructed but never started has no background
        # components to rebuild, and must not be started behind the caller's
        # back in the child (qfg-lv4n.2).
        self._started = False

        # Will be set after init
        self._evaluator: Optional[Evaluator] = None
        self._resolver = Resolver(self._store)
        # Config keys already warned about a weighted rollout whose hash
        # property was missing from context (qfg-9dxb.8). One warning per key
        # per client; bounded by the number of flags.
        self._hash_missing_warned: Set[str] = set()
        # Config keys already warned about a failed read: type mismatch,
        # malformed value, unset ENV_VAR, decryption failure, or (for
        # is_feature_enabled) a missing key. One WARN per key per client
        # (qfg-zvyy).
        self._read_failure_warned: Set[str] = set()
        self._read_failure_lock = threading.Lock()

        # Telemetry (optional).
        #
        # The SDK key is required, not optional: the telemetry endpoint
        # authenticates with it and the backend attributes every event to the
        # workspace it names. Without one there is nothing to attribute the
        # data to, so the reporter must not be constructed at all — otherwise
        # the collectors fill up and each flush POSTs `Authorization: Basic
        # base64("1:")`, an unauthenticated request that is rejected and then
        # retried with backoff. This is reachable on the open-source /
        # no-account path: a datadir-only client has no SDK key, so the gate
        # keys off the key rather than off the mode (qfg-j001). sdk-node's
        # `isTelemetryEnabled` is the reference implementation.
        #
        # Kept on `self` so the at-fork hook can build an identical reporter
        # with EMPTY buffers in a forked child (qfg-lv4n.2).
        self._collect_evaluation_summaries = collect_evaluation_summaries
        self._context_upload_mode = context_upload_mode
        self._telemetry_options: Dict[str, Optional[int]] = {
            "flush_interval_ms": telemetry_flush_interval_ms,
            "timeout_ms": telemetry_timeout_ms,
            "connect_timeout_ms": telemetry_connect_timeout_ms,
            "max_retained_batches": telemetry_max_retained_batches,
            "max_retained_bytes": telemetry_max_retained_bytes,
            "max_retained_age_ms": telemetry_max_retained_age_ms,
            "max_evaluation_summaries": telemetry_max_evaluation_summaries,
            "max_context_shape_fields": telemetry_max_context_shape_fields,
            "max_example_contexts": telemetry_max_example_contexts,
        }
        self._telemetry = self._build_telemetry()

        # Transport: stand it up whenever the caller wired an HTTP source.
        # Explicit `api_urls=` without an sdk_key is the integration-suite
        # init-timeout pattern — point at a real-but-unreachable host to
        # exercise the timeout, not to fetch real configs. When only datadir
        # is configured, no transport is needed.
        # The request timeout is intentionally independent of
        # init_timeout_ms: capping it at a sub-second init-timeout would
        # surface a tiny init as a generic `requests.Timeout` from the
        # background fetch instead of letting `init()` raise
        # `QuonfigInitTimeoutError`.
        self._config_fetch_timeout_ms = config_fetch_timeout_ms
        # Parallel-failover hedge timings (qfg-7h5d.1.14). The per-leg hedge
        # abort must sit BELOW init_timeout_ms so a late-but-newer primary's heal
        # leg is not clipped by the init budget. Warn (don't hard-fail) so a
        # deliberately short init timeout still works — just without init-path
        # heal-forward. Mirrors sdk-go's construction-time warning.
        self._hedge_delay_ms = hedge_delay_ms
        self._config_fetch_hedge_abort_ms = config_fetch_hedge_abort_ms
        if self._init_timeout_ms > 0 and self._init_timeout_ms <= config_fetch_hedge_abort_ms:
            logger.warning(
                "Quonfig: init_timeout_ms (%dms) <= config_fetch_hedge_abort_ms "
                "(%dms); the init-path heal-forward leg may be clipped. Raise "
                "init_timeout_ms or lower config_fetch_hedge_abort_ms.",
                self._init_timeout_ms,
                config_fetch_hedge_abort_ms,
            )
        self._transport: Optional[Transport] = None
        if (not self._datadir and self._sdk_key) or (explicit_api_urls and not self._datadir):
            self._transport = self._build_transport()

            # A single explicit `api_urls` entry disables automatic failover:
            # the default (and every QUONFIG_DOMAIN-derived) list carries both a
            # primary and a secondary leg, and the SDK hedges/fails over between
            # them. An explicit `api_urls=` replaces that list wholesale, so a
            # one-entry override silently drops the secondary. Warn once at init
            # pointing the caller at the fix (mirrors sdk-go). See qfg-41nh.26.
            if explicit_api_urls and len(self._api_urls) < 2:
                logger.warning(
                    "Quonfig: explicit api_urls disables automatic failover to "
                    "the secondary; pass both primary and secondary URLs to keep it"
                )

        # Canonical-ordering observability (qfg-7h5d.1.8). ``_resolved_from_index``
        # is the api_urls index of the leg that produced the config we currently
        # hold (set only on the HTTP install path, never by SSE); -1 until the
        # first successful HTTP install. ``_sse_stream_index`` is always 0 — SSE
        # is pinned to the primary leg and does not fail over — so
        # ``sse_failed_over_to_secondary()`` is an asserted invariant (f05).
        self._resolved_from_index = -1
        self._sse_stream_index = 0

        # qfg-pinh: an environment pin (`environment=` / QUONFIG_ENVIRONMENT)
        # only takes effect in datadir mode, where the loader uses it to pick
        # the env. In SDK-key delivery mode the server's `meta.environment` is
        # authoritative and the pin is ignored — warn once at construction so a
        # misconfigured pin is visible rather than silently dead.
        if self._environment and self._transport is not None and not self._datadir:
            logger.warning(
                "Quonfig: environment '%s' was set but the client is in delivery "
                "(SDK-key) mode; the active environment is determined by the SDK "
                "key, so this setting is ignored (it applies only when loading "
                "from a local data dir).",
                self._environment,
            )

        # Layer 2 fallback poller state. The poller itself is only constructed
        # once a transport exists; the state vars below drive the engage/
        # disengage decision when SSE state changes arrive.
        self._enable_sse = enable_sse
        self._fallback_poll_enabled = fallback_poll_enabled
        self._fallback_poll_interval_ms = fallback_poll_interval_ms
        self._fallback_poller: Optional[FallbackPoller] = None
        # The live SSE client, when one is running. Stays ``None`` in datadir
        # mode and whenever ``enable_sse=False`` (qfg-0xj3.1) — the SSE client
        # is then never even constructed.
        self._sse: Optional[Any] = None  # quonfig.sse.SSEClient
        self._sse_ever_connected = False
        self._fallback_engage_timer: Optional[threading.Timer] = None
        self._fallback_lock = threading.Lock()
        # Test seam (supervisor contract Test 8): when set, every background
        # wait (SSE reconnect sleep, poller engage grace, poll interval, auth
        # probe) goes through it as ``hook(kind, requested_seconds)`` and the
        # SDK waits the returned value instead. Never a customer option.
        self._test_wait_hook: Optional[Callable[[str, float], float]] = None
        self._on_config_update = on_config_update
        self._on_sse_connection_state_change = on_sse_connection_state_change
        self._data_dir_auto_reload = data_dir_auto_reload
        self._data_dir_auto_reload_debounce_ms = data_dir_auto_reload_debounce_ms
        self._datadir_watcher: Optional[Any] = None  # quonfig.datadir_watcher.DatadirWatcher

        # Customer-visible health primitives (qfg-47c2.15). Stamped on every
        # successful install (datadir load, initial fetch, SSE event, fallback
        # poll) via `_fire_on_config_update`. `_last_sse_state` records the
        # most recent SSE state edge so `connection_state()` can distinguish
        # `connected` from `disconnected` without re-deriving it from the
        # transport. Datadir-only mode has no SSE — we mark it `connected`
        # post-install since the data source is local.
        self._last_successful_refresh: Optional[datetime.datetime] = None
        self._last_sse_state: Optional[str] = None
        self._health_lock = threading.Lock()
        # Test-only chaos diagnostics (qfg-6vno.5), read via
        # ``_chaos_diagnostics()``; guarded by ``_health_lock``. Not public API.
        self._diag_sse_connect_attempts = 0
        self._diag_worker_restart_layer1 = 0
        self._diag_worker_restart_layer2 = 0
        # ``quonfig_sdk_callback_errors_total{callback}`` (contract Test 5,
        # qfg-6vno.29): caught user-callback raises. Never a worker restart.
        self._diag_callback_errors: Dict[str, int] = {
            "on_config_update": 0,
            "on_connection_state_change": 0,
        }

        # Staleness-triggered refresh coalescing (qfg-0xj3.2).
        # ``update_if_staler_than`` is called per-request on serverless hosts,
        # so a slow or down upstream must never stack worker threads: at most
        # one staleness-triggered refresh is in flight at a time. The flag is
        # set under ``_staleness_lock`` before the thread starts and cleared in
        # the worker's ``finally``.
        self._staleness_lock = threading.Lock()
        self._staleness_refresh_in_flight = False
        if self._transport is not None and self._fallback_poll_enabled:
            self._fallback_poller = self._build_fallback_poller()

        # Fork safety (qfg-lv4n.2). The child-only ``os.register_at_fork``
        # handler in ``quonfig._fork`` only DROPS inherited state and sets
        # ``_needs_rebuild_after_fork``; the re-initialization itself happens
        # lazily, on the child's first use of the client, through
        # ``_ensure_rebuilt_after_fork``. ``_fork_lock`` serializes that
        # one-shot rebuild; the other two are set by the drop handler and read
        # by the rebuild.
        self._needs_rebuild_after_fork = False
        self._fork_lock = threading.RLock()
        self._fork_had_transport = self._transport is not None
        self._fork_stream_url_override: Optional[str] = None
        # A LAZY child rebuild that failed under on_init_failure="fail"
        # (qfg-6vno.23): every content call raises it, without re-running the
        # fetch, until the child heals (sdk-ruby ``@fork_rebuild_error``).
        self._fork_init_error: Optional[QuonfigInitError] = None

        # Track this instance so the at-fork hook can find it. Registered LAST
        # so a construction that raised is never handed to the hook. Weakly
        # held — this does not keep the client alive.
        register_instance(self)

    # ------------------------------------------------------------------
    # Component factories
    #
    # Shared by ``__init__`` and the at-fork child rebuild so the two can't
    # drift: a forked child must get exactly what a fresh instance gets.
    # ------------------------------------------------------------------

    def _build_telemetry(self) -> Optional[Any]:
        """Build the telemetry reporter, or ``None`` when telemetry is off.

        Buffers start empty by construction, which is what makes this safe to
        call in a forked child: the parent's buffered window is the parent's
        to flush.

        The SDK instance hash is minted HERE, not once in ``__init__``
        (qfg-58bo). It identifies one live SDK instance in app-quonfig's
        last-seen / Debugger view, which groups by
        ``(sdk_key_id, sdk_instance_hash)`` — an empty hash collapsed every
        Python process on one SDK key into a single row. Minting it at
        reporter-build time means the lazy post-fork rebuild gives each forked
        child its OWN hash (Jeff's decision 2026-09-11 via qfg-xcym, matching
        Reforge and sdk-node/sdk-ruby's one-per-client behavior), so a Gunicorn
        cluster shows one row per worker.
        """
        if not self._sdk_key:
            return None
        if not (self._collect_evaluation_summaries or self._context_upload_mode != "none"):
            return None
        try:
            from .telemetry import TelemetryReporter

            return TelemetryReporter(
                telemetry_url=self._telemetry_url,
                sdk_key=self._sdk_key,
                instance_hash=str(uuid.uuid4()),
                collect_evaluation_summaries=self._collect_evaluation_summaries,
                context_upload_mode=self._context_upload_mode,
                clock=self._telemetry_clock,
                **self._telemetry_options,
            )
        except Exception:  # noqa: BLE001 — telemetry is optional
            return None

    def _build_fallback_poller(self) -> FallbackPoller:
        assert self._transport is not None
        return FallbackPoller(
            transport=self._transport,
            store=self._store,
            interval_seconds=self._fallback_poll_interval_ms / 1000.0,
            shutdown_event=self._shutdown,
            on_config_update=self._fire_on_config_update,
            install=lambda env: self._install_network_envelope(env, from_http=True),
            # Hedged refresh (qfg-7h5d.1.14): each poll tick drives a full
            # parallel-failover hedge so an established client heals forward
            # to a newer leg on the poll loop too, not just at init.
            refresh=lambda: self._fetch_and_install_hedged(initial=False),
            wait_hook=self._requested_wait,
            # Auth-failure rule (qfg-goi1.10.25): the poller's cycle reports
            # how the legs answered, so a rejecting cycle can enter auth-failed.
            cycle=lambda: self._hedged_cycle(initial=False),
            on_auth_failed=self._enter_auth_failed,
            on_auth_recovered=self._exit_auth_failed,
            polling_mode=not self._enable_sse,
            on_diagnostic=self._record_diagnostic,
        )

    def _requested_wait(self, kind: str, seconds: float) -> float:
        hook = self._test_wait_hook
        if hook is not None:
            return hook(kind, seconds)
        return seconds

    def _build_transport(self) -> Transport:
        return Transport(
            api_urls=self._api_urls,
            sdk_key=self._sdk_key,
            timeout=self._config_fetch_timeout_ms / 1000.0,
            hedge_delay=self._hedge_delay_ms / 1000.0,
            hedge_abort=self._config_fetch_hedge_abort_ms / 1000.0,
        )

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------

    def init(self) -> "Quonfig":
        """
        Load the first config. This is the only call that waits for config.

        Datadir mode loads synchronously. HTTP mode blocks and retries (hedged
        primary + secondary fetches, jittered backoff) until a config loads or
        ``init_timeout_ms`` passes, then applies ``on_init_failure``:

        * ``"fail"`` (default): raises ``QuonfigInitError`` (reason
          ``unavailable``), or its ``QuonfigInitTimeoutError`` subclass when no
          leg answered at all (reason ``timeout``). An auth-class status from
          every leg raises at once (reason ``unauthorized``).
        * ``"wait"``: keeps blocking and retrying until a config loads.
        * ``"continue"``: returns; getters serve code defaults until a config
          loads.

        The auth class is 401/403/404/410 and must come from every configured
        leg. ``init_timeout_ms <= 0`` runs exactly one attempt and then applies
        ``on_init_failure``. Calling ``init()`` again on a started client joins
        the running background retry (it starts no second stream or loop):
        it returns at once when config is loaded, else waits up to
        ``init_timeout_ms`` and applies ``on_init_failure`` again.

        In every mode the client keeps retrying in the background, so an
        object kept after a caught ``QuonfigInitError`` heals once delivery
        answers (``is_ready()`` / ``wait_for_ready()``). Getters never block on
        init; before the first config they return the caller's default.
        """
        # In a forked child the at-fork handler dropped the transport, poller
        # and telemetry reporter, so a bare ``init()`` here would stand up an
        # empty client. Route through the rebuild path, which rebuilds those
        # components and calls back into ``init()`` with the flag cleared. An
        # explicit ``init()`` in the child applies on_init_failure exactly as a
        # fresh boot would, so a ``fail`` raises here.
        if self._needs_rebuild_after_fork:
            self._ensure_rebuilt_after_fork(raise_init_error=True)
            return self

        # A client that was constructed but never ``init()``ed before a fork is
        # deliberately NOT flagged for rebuild — the child must not start it
        # behind the caller's back. But the at-fork handler still dropped its
        # transport, telemetry reporter and poller (they may hold the parent's
        # pooled sockets), so a bare ``init()`` here would fall through to the
        # "no data source configured" branch below and latch an empty store
        # forever. Rebuild them first: this is the construct-in-master /
        # ``init()``-in-``post_fork`` pattern (qfg-lv4n.2). A client that was
        # CLOSED before the fork is excluded: closed clients stay closed in the
        # child, and standing a transport back up here would start a fetch and
        # a poll thread on one.
        if self._transport is None and self._fork_had_transport and not self._shutdown.is_set():
            self._build_components_after_fork()

        if (
            self._started
            and self._transport is not None
            and not self._datadir
            and not self._shutdown.is_set()
        ):
            # Already started: a second init() (say, after a caught
            # QuonfigInitError) joins the running background retry instead of
            # standing up a second init loop, SSE stream and reporter that
            # close() would not stop (qfg-9p4i.17, I5). It blocks and applies
            # on_init_failure again, measured from this call.
            self._join_init()
            return self

        self._started = True
        if self._datadir:
            self._load_from_datadir()
        elif self._transport:
            self._load_from_api()
            self._await_init()
        else:
            # No data source configured — mark initialized with empty store
            self._finish_init()

        return self

    # ------------------------------------------------------------------
    # Fork safety (qfg-lv4n.2)
    # ------------------------------------------------------------------

    def _drop_inherited_state_after_fork_in_child(self) -> None:
        """Drop inherited state — IN THE CHILD ONLY, and cheaply.

        Called once per live instance from the ``after_in_child`` handler in
        ``quonfig._fork``. **The parent is never touched**, before or after the
        syscall. This ports Reforge sdk-python 1.2.2's singleton reset (#26) to
        Quonfig's instance-based API; see that module's docstring for the
        survey and the accepted differences.

        This handler does NOTHING that can block, allocate a thread, take an
        inherited lock, or touch the network. That is the whole design: an
        ``after_in_child`` handler runs on EVERY fork in the process, including
        ``multiprocessing`` workers that never use the SDK and the pre-exec
        child of a ``subprocess`` spawn that passes ``preexec_fn``. Rebuilding
        eagerly here charged all of them a full fetch plus a set of threads,
        and on macOS killed them outright: ``requests`` resolves proxy settings
        through ``_scproxy``, which enters the Objective-C runtime, and libobjc
        deliberately aborts a child that does that after a fork from a
        multi-threaded parent. Reforge is lazy for the same reason — its hook
        only drops the singleton, and the next ``get_sdk()`` builds a new one.

        Three rules, in order:

        1. **Nothing inherited is joined or closed.** The parent's threads do
           not exist in this process (``threading``'s own after-fork reinit has
           already marked them stopped), so joining one would be a join on a
           thread that never runs. Its sockets still belong to the parent —
           closing an inherited TLS connection would write ``close_notify``
           onto the parent's live connection. Every inherited handle is simply
           dropped, including the pending ``threading.Timer`` (``cancel()``
           would touch the timer's inherited ``Event``).
        2. **Every lock and event the client owns is replaced.** A
           ``threading.Lock`` / ``RLock`` / ``Event`` held by a non-forking
           thread at fork time can never be released here, so the first caller
           to touch it would wedge forever. That is exactly why Reforge's
           ``_reset_singleton_after_fork`` swaps its module ``_ReadWriteLock``
           for a fresh one. Only ``is_set()`` is read off the inherited events
           — it takes no lock; ``set()`` would.
        3. **The client is left looking newly constructed**, with an EMPTY
           store, and flagged for rebuild. The child does not evaluate from the
           parent's snapshot: on its first use it runs the normal ``init()``
           path and fetches its own config (Jeff's call, 2026-09-10 — Reforge
           parity, where the child's next ``get_sdk()`` is a brand-new SDK).
           Starting at generation zero also means the child's first fetch is
           accepted by the reject-older guard rather than counted as a
           ``guardRejected``, so a forked worker adds no phantom rejections to
           the ``sdk_failover`` signal.

        A client that was closed before the fork stays closed, and one that was
        constructed but never ``init()``ed is not started behind the caller's
        back; neither is flagged for rebuild, and neither has its store touched.
        The caller can still start the never-started one itself by calling
        ``init()`` in the child — see ``init()``, which rebuilds the components
        this dropped (the construct-in-master / ``init()``-in-``post_fork``
        shape). A client that is already PENDING from an earlier fork is NOT
        one of those two cases: it stays pending across a re-fork, or the
        grandchild would never rebuild at all (qfg-lv4n.2).
        """
        was_closed = self._shutdown.is_set()
        was_initialized = self._initialized.is_set()
        was_started = self._started
        # Already flagged by an EARLIER fork and not used since: this process is
        # itself a forked child that has not rebuilt yet. It looks exactly like
        # a never-started client (``_started`` is False, no components) but it
        # is a PENDING one, and re-forking it must keep it pending (qfg-lv4n.2).
        pending = self._needs_rebuild_after_fork
        old_transport = self._transport

        # (2) Fresh locks and events. Never call .set() on an inherited event.
        self._fork_lock = threading.RLock()
        self._fallback_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._staleness_lock = threading.Lock()
        self._staleness_refresh_in_flight = False
        self._shutdown = threading.Event()
        if was_closed:
            self._shutdown.set()

        # (1) Drop every inherited background component — no join, no close.
        self._sse = None
        self._fallback_poller = None
        self._fallback_engage_timer = None
        self._datadir_watcher = None
        self._telemetry = None
        self._transport = None

        # Inherited health state belongs to the parent's connection. Keeping it
        # is the Cheddar Up failure mode: a worker answering "connected" from
        # state it inherited while receiving nothing (epic qfg-lv4n).
        self._last_successful_refresh = None
        self._last_sse_state = None
        self._sse_ever_connected = False
        self._sse_stream_index = 0
        self._resolved_from_index = -1

        if was_closed or not (was_started or pending):
            # Nothing will be rebuilt, so the store is left exactly as it was
            # (a closed client still answers from what it holds; a client that
            # was never started holds nothing anyway). Its lock is replaced
            # like every other, and so is the initialized event — an inherited
            # ``Event``'s internal lock is not reinitialized by ``threading``'s
            # own after-fork hook, so ``wait()`` on one could wedge the child.
            self._store._lock = threading.RLock()
            self._initialized = threading.Event()
            if was_initialized:
                self._initialized.set()
            self._reset_init_state(ready=self._store.install_count() > 0)
            self._needs_rebuild_after_fork = False
            return

        # (3) Empty store, uninitialized, flagged for rebuild.
        self._store = ConfigStore()
        self._resolver = Resolver(self._store)
        self._evaluator = None
        self._initialized = threading.Event()
        self._reset_init_state(ready=False)
        self._init_error = None
        # A grandchild rebuilds afresh; it does not inherit its parent
        # child's sticky rebuild error (qfg-6vno.23).
        self._fork_init_error = None
        self._started = False
        if not pending:
            # Captured from the transport this fork is dropping. On a re-fork of
            # a still-pending child there is no transport left to read them off
            # — they were captured at the FIRST fork and must survive, or the
            # grandchild rebuilds without a transport and goes dark.
            self._fork_had_transport = old_transport is not None
            # Private SSE stream-URL test seam: configuration the chaos rig sets
            # after construction, not inherited runtime state.
            self._fork_stream_url_override = getattr(
                old_transport, "_Transport__test_stream_url_override", None
            )
        self._needs_rebuild_after_fork = True

    def _build_components_after_fork(self) -> None:
        """Re-create the background components the at-fork handler dropped.

        Shared by the lazy rebuild (``_rebuild_in_child``) and by an explicit
        ``init()`` in a child on a client that was never started in the parent,
        so the two cannot drift. Everything is built FRESH — in particular a
        fresh ``requests.Session`` per component, so a child never writes on a
        socket the parent pooled, and a telemetry reporter with EMPTY buffers,
        because the parent's buffered window is the parent's to flush.
        """
        if self._fork_had_transport:
            self._transport = self._build_transport()
            if self._fork_stream_url_override:
                setattr(
                    self._transport,
                    "_Transport__test_stream_url_override",
                    self._fork_stream_url_override,
                )

        self._telemetry = self._build_telemetry()

        if self._transport is not None and self._fallback_poll_enabled:
            self._fallback_poller = self._build_fallback_poller()

    def _ensure_rebuilt_after_fork(self, raise_init_error: bool = False) -> None:
        """Re-initialize this client if it came out of a fork — the LAZY half
        of the fork handling, and a no-op (one boolean read) otherwise.

        Called from every public entry point that uses the client. The flag is
        the only trigger: a pid comparison would also fire for clients that
        were constructed after the fork, and deciding whether the SDK should
        carry a pid-mismatch safety net at all is a separate open question
        (qfg-lv4n.3).
        """
        if not self._needs_rebuild_after_fork:
            return
        with self._fork_lock:
            if not self._needs_rebuild_after_fork:
                return
            # Cleared BEFORE the rebuild so a re-entrant call from inside
            # ``init()`` cannot recurse, and a rebuild that raises is not
            # retried on every subsequent call.
            self._needs_rebuild_after_fork = False
            self._rebuild_in_child(raise_init_error=raise_init_error)

    def _raise_sticky_fork_init_error(self) -> None:
        """Raise the lazy child rebuild's ``fail`` error, unless the update
        channel has since installed an envelope: then the init failure is
        history and it is cleared (sdk-ruby ``raise_sticky_fork_init_error``)."""
        err = self._fork_init_error
        if err is None:
            return
        if self._ready.is_set() or self._shutdown.is_set():
            self._fork_init_error = None
            return
        raise err

    def _rebuild_in_child(self, raise_init_error: bool = False) -> None:
        """Stand the client back up in a forked child: fresh transport (fresh
        ``requests.Session``, so a child never reuses a parent's pooled
        socket), fresh telemetry reporter with EMPTY buffers (the parent
        flushes its own window — dd-trace-rb discards inherited buffers in the
        child for the same reason), fresh fallback poller, and a fresh update
        channel, by running the normal ``init()`` path.

        Datadir mode re-reads from disk here, exactly as a fresh client would.

        The child's ``init()`` applies the same ``on_init_failure`` as a fresh
        boot (it blocks; ``wait`` keeps blocking; init-failure design B.3
        "Fork"). A ``QuonfigInitError`` from an explicit ``init()`` call
        (``raise_init_error``) propagates from it. On a LAZY rebuild under
        ``fail`` it is kept as the sticky ``_fork_init_error``: the first
        content call raises it, and so does every later one, without a new
        fetch, until the update channel heals the child (qfg-6vno.23; matches
        sdk-ruby). Calls that are not content reads (a logging filter's
        ``should_log``, ``with_context``, ``refresh``...) never raise it.
        ``continue`` serves defaults while the client keeps retrying.
        """
        self._build_components_after_fork()

        init_error: Optional[QuonfigInitError] = None
        try:
            self.init()
        except QuonfigInitError as e:
            init_error = e
        except Exception as e:  # noqa: BLE001 — a lazy rebuild must not break the caller
            logger.error(
                "[quonfig] re-initializing the SDK client after fork failed in pid %d: %s: %s",
                os.getpid(),
                type(e).__name__,
                e,
            )

        if self._shutdown.is_set():
            # ``close()`` landed while this rebuild was in flight. It takes
            # ``_fork_lock`` too, so it cannot interleave with the body above —
            # but a teardown that ran BEFORE we got the lock walked past
            # components that did not exist yet, and starting them now would
            # leave live threads on a closed client (a ``quonfig-telemetry``
            # reporter POSTing for the rest of the process's life). Tear the
            # new ones down again. ``_fork_lock`` is an RLock, so re-entering
            # ``close()`` on this thread is safe.
            logger.debug(
                "[quonfig] client closed during the post-fork rebuild in pid %d; "
                "tearing the rebuilt components down again",
                os.getpid(),
            )
            self.close()
            return

        if init_error is not None and raise_init_error:
            raise init_error
        if init_error is not None and self._on_init_failure == "fail":
            self._fork_init_error = init_error

        components = []
        if self._transport is not None:
            components.append("transport")
        if self._sse is not None:
            components.append("SSE stream")
        if self._fallback_poller is not None:
            components.append("fallback poller")
        if self._telemetry is not None:
            components.append("telemetry")
        if self._datadir_watcher is not None:
            components.append("datadir watcher")
        logger.info(
            "[quonfig] fork detected: re-initialized the SDK client on first use in child "
            "pid %d (%s); the parent process is untouched",
            os.getpid(),
            ", ".join(components) if components else "no background components",
        )

    def _record_successful_refresh(self) -> None:
        """Stamp 'now' as the most recent successful refresh — the last moment
        the SDK confirmed its config source reachable and its held config
        current (qfg-41nh.11).

        Called by ``_fire_on_config_update`` for installs, and directly at the
        successful-but-NOT-installed sites: a 304 Not Modified, a 200 the
        reject-older guard dropped as equal-or-older, or a guard-no-op'd SSE
        message. Transport errors never call it.
        """
        with self._health_lock:
            self._last_successful_refresh = datetime.datetime.now(datetime.timezone.utc)

    def _fire_on_config_update(self) -> None:
        """Invoke the user's on_config_update callback, swallowing any
        exceptions and logging them. Mirrors sdk-node's `invokeOnConfigUpdate`
        — chaos scenario 10 requires the SDK supervisor to catch user-callback
        throws so the rest of the SDK keeps running.

        Also stamps `last_successful_refresh()`: every install path funnels
        through here (datadir, initial fetch, SSE event, fallback poll), so an
        install always advances the liveness stamp. The successful-but-NOT-
        installed paths (a 304, a guard-rejected payload) call
        ``_record_successful_refresh`` directly instead, so an install never
        double-stamps (qfg-41nh.11).
        """
        self._record_successful_refresh()
        if self._on_config_update is None:
            return
        try:
            self._on_config_update()
        except Exception as e:  # noqa: BLE001
            # A callback error, not a worker restart: no worker was restarted
            # (contract Test 5, qfg-6vno.29).
            self._record_callback_error("on_config_update")
            logger.exception(
                "Quonfig: onConfigUpdate callback threw: %s: %s — caught, continuing",
                type(e).__name__,
                e,
            )

    def _record_diagnostic(self, kind: str) -> None:
        """Count one test-only chaos diagnostics event (qfg-6vno.5)."""
        with self._health_lock:
            if kind == "sse_connect_attempt":
                self._diag_sse_connect_attempts += 1
            elif kind == "worker_restart":
                self._diag_worker_restart_layer1 += 1
            elif kind == "worker_restart_layer2":
                self._diag_worker_restart_layer2 += 1

    def _record_callback_error(self, callback: str) -> None:
        """Count one caught user-callback raise (test-only, qfg-6vno.29)."""
        with self._health_lock:
            self._diag_callback_errors[callback] = self._diag_callback_errors.get(callback, 0) + 1

    def _chaos_diagnostics(self) -> Dict[str, Any]:
        """Test-only: the SDK-side counters the cross-SDK chaos scenarios
        assert on (qfg-6vno.5). NOT public API — no semver promise; the chaos
        harness (``chaos/test_chaos.py``) is its only caller.

        - ``sse_connect_attempts``: every SSE stream request the worker made
          (``quonfig_sse_connect_attempts_total``), including a transparent
          reconnect after a clean EOF.
        - ``worker_restart_layer1``: Layer 1 supervisor recoveries
          (``quonfig_sdk_worker_restart_total{layer="1"}``): each restart of
          the SSE worker after an abnormal connection end (refused, IO error,
          read timeout, a stream that ended before its first frame, an
          oversized event). A clean EOF after a frame is a transparent
          reconnect, not a restart, and a user callback raise is never a
          restart.
        - ``worker_restart_layer2``: Layer 2 supervisor recoveries
          (``quonfig_sdk_worker_restart_total{layer="2"}``): each restart of
          the fallback poller's loop after it crashed with an unhandled
          exception (qfg-11ct). A disengage, a close, or the poller ending to
          hand back to SSE is never a restart.
        - ``callback_errors``: ``{callback: count}`` for
          ``quonfig_sdk_callback_errors_total{callback}``, ``callback`` in
          ``on_config_update`` / ``on_connection_state_change`` (the
          ``on_sse_connection_state_change`` option): each user callback
          raise the SDK caught (contract Test 5, qfg-6vno.29).
        - ``sse_worker_alive``: whether the SSE worker thread is running.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        with self._health_lock:
            attempts = self._diag_sse_connect_attempts
            restarts = self._diag_worker_restart_layer1
            restarts_layer2 = self._diag_worker_restart_layer2
            callback_errors = dict(self._diag_callback_errors)
        sse = self._sse
        return {
            "sse_connect_attempts": attempts,
            "worker_restart_layer1": restarts,
            "worker_restart_layer2": restarts_layer2,
            "callback_errors": callback_errors,
            "sse_worker_alive": bool(sse is not None and sse.is_alive()),
        }

    def _install_network_envelope(
        self,
        envelope: "ConfigEnvelope",
        *,
        from_http: bool,
        source_index: Optional[int] = None,
    ) -> bool:
        """Install an envelope arriving on a network path under the reject-older
        guard (qfg-7h5d.1.8).

        Every network install path funnels through here — the initial HTTP
        fetch, the hedged failover/poll fetch, and SSE snapshot/update — so the
        canonical-ordering rule is applied uniformly: an established client
        installs only if ``incoming.generation`` advances the held generation.
        Returns ``True`` when the install was accepted.

        On an accepted HTTP install, record which leg produced the held config
        so ``resolved_from()`` reflects it; SSE installs leave it untouched
        because the stream is pinned to the primary leg.

        The hedge runs two legs concurrently, so the produced-by leg is passed
        in explicitly via ``source_index`` (a shared ``transport.last_fetch_index``
        scalar cannot identify which of two in-flight legs produced this result).
        The store update + resolved-from stamp are taken together under the
        store's lock (via the ``on_installed`` hook, which the store invokes
        while holding it) so a reader cannot observe a new generation paired
        with a stale resolved-from index. Legacy callers that omit
        ``source_index`` fall back to ``transport.last_fetch_index``
        (sequential-path behavior).
        """

        def _stamp_resolved_from() -> None:
            # Runs UNDER the store lock, only on an accepted install.
            if not from_http or self._transport is None:
                return
            if source_index is not None:
                self._resolved_from_index = source_index
            else:
                self._resolved_from_index = self._transport.last_fetch_index

        held_at_rejection: Optional[int] = None

        def _note_rejection(held_generation: int) -> None:
            # Runs UNDER the store lock, only on a guard rejection. Captures
            # the generation the store held at the instant of the drop and does
            # nothing else; the telemetry call happens outside the lock below.
            nonlocal held_at_rejection
            held_at_rejection = held_generation

        accepted = self._store.update(
            envelope,
            guard=True,
            on_installed=_stamp_resolved_from,
            on_rejected=_note_rejection,
        )

        # Failover observability (qfg-41nh.18, narrowed by qfg-rr5b). Recorded
        # OUTSIDE the store lock — the hooks hold up every store reader and must
        # stay cheap. On an ACCEPTED HTTP install, record which leg
        # (primary/secondary) served the config now held; SSE/datadir installs
        # don't move resolved_from, so they're not recorded there.
        #
        # ``guardRejected`` counts ONLY a STRICTLY OLDER payload — a leg that
        # tried to move this client backwards, which is what the ``sdk_failover``
        # alerting signal is for. An EQUAL-generation drop is a re-delivery of
        # what we already hold, not a regression: api-delivery's SSE
        # ``sendInitialConfig`` resends the current envelope on every connect,
        # and a config poll at the same generation returns a full 200 whenever
        # the per-leg ETag slot is empty (fresh transport, reconnect, new
        # process, the fallback poller's engage-time fetch). Counting those made
        # a healthy steady-state client report ``guardRejected: 1`` from init
        # alone, plus one per SSE reconnect. It stays not-installed and still
        # advances liveness exactly where it does today — it is simply not
        # counted. A gen<=0 payload dropped while the client holds a real
        # generation (qfg-9dxb.9 — gen 0 now only comes from a damaged-store
        # server) is not provably older either, so it is a silent no-op too.
        if self._telemetry is not None:
            if accepted:
                if from_http and self._transport is not None:
                    idx = (
                        source_index
                        if source_index is not None
                        else self._transport.last_fetch_index
                    )
                    self._telemetry.record_resolved_from(idx)
            elif held_at_rejection is not None and 0 < envelope.meta.generation < held_at_rejection:
                self._telemetry.record_guard_rejected()

        # An ignored gen<=0 200, or one dropped as STRICTLY older, must not
        # leave its ETag on the leg: the server can repair the generation for
        # the same sha (same ETag), and a kept ETag would 304 that repair away
        # until the next commit (qfg-9dxb.9, qfg-j7ui; supervisor contract
        # Test 11). Only a same-generation re-delivery keeps its ETag.
        strictly_older = (
            held_at_rejection is not None and 0 < envelope.meta.generation < held_at_rejection
        )
        if (
            not accepted
            and (envelope.meta.generation <= 0 or strictly_older)
            and from_http
            and source_index is not None
            and self._transport is not None
        ):
            self._transport.forget_etag(source_index)

        if accepted:
            if not from_http:
                via = "SSE stream"
            else:
                leg_idx = source_index
                if leg_idx is None and self._transport is not None:
                    leg_idx = self._transport.last_fetch_index
                # Unknown (None / -1) maps to primary, as in sdk-go.
                via = "secondary" if leg_idx is not None and leg_idx >= 1 else "primary"
            self._mark_ready(via=via, version=envelope.meta.version)

        return accepted

    def _mark_ready(self, *, via: str, version: Any) -> None:
        """First config installed (any path): flip readiness, wake a blocked
        ``init()``, and log the heal when an init problem was logged earlier,
        at WARN so the filter level that saw the failure also sees the
        recovery (logging contract, section C)."""
        # The heal line is logged BEFORE readiness flips, so a caller woken by
        # wait_for_ready() / init() already sees it.
        with self._ready_lock:
            first = not self._ready.is_set()
            if first and self._init_problem_logged:
                started = self._init_started_at or time.monotonic()
                logger.warning(
                    "[quonfig] init recovered: config loaded after %.1fs via %s (version %s). "
                    "Now serving live config.",
                    time.monotonic() - started,
                    via,
                    version,
                    extra={"event": "quonfig.init.recovered"},
                )
            self._ready.set()
        self._init_wake.set()

    def _fetch_and_install_hedged(self, *, initial: bool) -> bool:
        """Drive ONE hedged config-fetch cycle and install whatever arrives
        through the reject-older guard. Mirrors sdk-go's ``fetchAndInstall``.

        The hedge fires the primary first and, only if it is slow or errors,
        fires the secondary in parallel; results are installed as they arrive so
        watermark-max falls out (higher generation wins, a late older payload
        never regresses, a late newer payload heals forward). Returns ``True`` if
        at least one envelope was installed this cycle.

        Concurrent hedge cycles (a manual refresh racing the fallback poller,
        say) are SAFE and are NOT coalesced: each leg uses its own per-URL ETag
        slot, every install is serialized through the store lock + the
        reject-older guard (so an equal-or-older payload is a no-op and the
        install count can't double), and each leg is bounded by hedge_abort.
        Coalescing here would make a manual ``refresh()`` silently no-op whenever
        a background fetch is in flight, which violates the refresh contract.
        """
        return self._hedged_cycle(initial=initial).installed

    def _hedged_cycle(self, *, initial: bool) -> CycleOutcome:
        """One hedged config-fetch cycle (see ``_fetch_and_install_hedged``),
        also reporting how the legs answered for the auth-failure rule
        (qfg-goi1.10.25, R2): a cycle where no leg returned 200/304 and the
        primary leg returned 401/403/404/410 carries that status and the
        primary's host. Only the fallback poller acts on it; the init fetch
        and ``refresh()`` never enter auth-failed."""
        if self._transport is None:
            return CycleOutcome()
        installed_once = False
        answered = False
        primary_status = 0
        fired = 0
        leg_errors: List[str] = []
        leg_statuses: Dict[int, int] = {}
        for lr in self._transport.fetch_hedged():
            fired += 1
            if lr.source_index == 0:
                primary_status = lr.status
            if initial and (lr.error is None or not is_timeout_error(lr.error)):
                # This leg answered (any status) or failed fast: the attempt
                # did not hang (Decisions 2 and 10; a body that stalled after
                # the status line is a timeout error, so still a hang). A leg
                # settling after the init deadline was still pending when the
                # deadline cut the attempt, so it does not count.
                self._note_init_leg_answered()
            if lr.error is not None:
                if initial:
                    leg_errors.append(self._describe_leg_error(lr))
                    leg_statuses[lr.source_index] = lr.status
                    if not self._init_past_deadline():
                        # The leg errors so far, so a deadline that cuts this
                        # attempt reports what its settled legs said.
                        self._init_attempt_errors = "; ".join(leg_errors)
                continue
            answered = True
            if lr.not_changed:
                # 304 Not Modified: the leg answered and confirmed the held
                # config is current — a successful refresh with nothing to
                # install, so liveness still advances (qfg-41nh.11).
                self._record_successful_refresh()
                continue
            if lr.envelope is None:
                continue
            accepted = self._install_network_envelope(
                lr.envelope, from_http=True, source_index=lr.source_index
            )
            if accepted:
                self._fire_on_config_update()
                installed_once = True
            else:
                # 200 dropped by the reject-older guard (equal-or-older
                # payload): the fetch itself succeeded, so liveness advances —
                # only the install was a no-op (qfg-41nh.11).
                self._record_successful_refresh()
        # Failover observability (qfg-41nh.18): if more than the primary leg
        # fired, the hedge fired its secondary leg this cycle (the primary was
        # slow or errored). Recorded once per cycle regardless of which leg's
        # payload won the guard. Mirrors sdk-go's `fired > 1` check.
        if fired > 1 and self._telemetry is not None:
            self._telemetry.record_hedge_fired()
        if initial:
            self._init_leg_errors = "; ".join(leg_errors)
            # An auth-class status (401/403/404/410, go's isAuthClassStatus)
            # from EVERY leg the transport can fire (primary and, with failover
            # on, secondary): the SDK key is rejected, so fail fails at once
            # rather than waiting out the timeout. Never decided from the
            # primary alone (design Decision 6). The reported status is the
            # primary's, whichever leg arrived first.
            expected_legs = min(len(self._transport.api_urls), 2)
            if (
                not answered
                and len(leg_statuses) >= expected_legs
                and all(is_auth_class_status(st) for st in leg_statuses.values())
            ):
                self._init_auth_status = leg_statuses.get(0) or next(iter(leg_statuses.values()))
                self._init_auth_legs = " and ".join(["primary", "secondary"][: len(leg_statuses)])
            else:
                self._init_auth_status = 0
        outcome = CycleOutcome(installed=installed_once, answered=answered)
        if not answered and is_auth_class_status(primary_status):
            outcome.auth_status = primary_status
            outcome.auth_host = _host_of(self._transport.api_urls[0])
        return outcome

    def _init_past_deadline(self) -> bool:
        """The init deadline has passed and its reason is not decided yet."""
        dl = self._init_deadline
        return dl is not None and not self._init_decided.is_set() and time.monotonic() >= dl

    def _note_init_leg_answered(self) -> None:
        if not self._init_past_deadline():
            self._init_attempt_answered = True

    def _describe_leg_error(self, lr: Any) -> str:
        """``<leg>=<host>: <error>`` for the init-failure log and error
        message. Hosts only; the SDK key is sent in a header and never logged."""
        name = {0: "primary", 1: "secondary"}.get(lr.source_index, f"leg{lr.source_index}")
        host = "?"
        if self._transport is not None and lr.source_index < len(self._transport.api_urls):
            host = _host_of(self._transport.api_urls[lr.source_index])
        if lr.status and not is_timeout_error(lr.error):
            detail = f"HTTP {lr.status}"
        else:
            detail = _redact_userinfo(f"{type(lr.error).__name__}: {lr.error}")
            if len(detail) > 200:
                detail = detail[:197] + "..."
        return f"{name}={host}: {detail}"

    def _start_sse(self) -> None:
        """Start a new SSE stream. Each stream gets its own stop event, so
        the auth-failure rule can stop and later restart SSE (from its base
        backoff) without touching the client's shutdown flag; ``close()``
        stops the live one."""
        from .sse import SSEClient

        transport = self._transport
        if transport is None:
            return
        sse = SSEClient(
            transport,
            self._store,
            threading.Event(),
            state_listener=self._handle_sse_state_change,
            on_config_update=self._fire_on_config_update,
            install=lambda env: self._install_network_envelope(env, from_http=False),
            record_refresh=self._record_successful_refresh,
            wait_hook=self._requested_wait,
            on_diagnostic=self._record_diagnostic,
        )
        with self._fallback_lock:
            if self._shutdown.is_set():
                return
            self._sse = sse
        sse.start()
        if self._shutdown.is_set():
            # close() ran between the check and start(), and may have missed it.
            sse.stop()

    def _enter_auth_failed(self, status: int, host: str) -> None:
        """Auth-failure rule entry (R3, R5, R6), called from the fallback
        poller's thread after it set its auth-failed flag. SSE is stopped (not
        attempted while auth-failed), a pending poller engage is cancelled, and
        the entering cycle logs the one config ERROR: status and host, never
        the key."""
        with self._fallback_lock:
            if self._fallback_engage_timer is not None:
                self._fallback_engage_timer.cancel()
                self._fallback_engage_timer = None
            sse = self._sse
            self._sse = None
        if sse is not None:
            sse.stop()
            sse.join(1.0)
        logger.error(
            "[quonfig] config fetch rejected with HTTP %d by %s: the SDK key is invalid or "
            "revoked (check the SDK key). Streaming and polling are paused; probing every "
            "150-300s until a fetch is accepted",
            status,
            host,
        )

    def _exit_auth_failed(self) -> None:
        """Auth-failure rule exit (R4), SSE mode: a probe was accepted, so
        SSE restarts as a new stream, from its base backoff. The poller is back
        on its normal engage rule, driven by the new stream's state edges."""
        if self._enable_sse and not self._shutdown.is_set():
            self._start_sse()

    def _load_from_datadir(self) -> None:
        from .datadir import load_datadir

        try:
            envelope = load_datadir(self._datadir or "", self._environment)
            self._store.update(envelope)
            self._ready.set()
            self._fire_on_config_update()
        except Exception as e:
            self._init_error = e
            logger.error("Failed to load datadir: %s", e)
            self._finish_init()
            raise
        else:
            self._finish_init()

        # Start telemetry (mirrors _load_from_api); guards for disabled telemetry
        # are handled in __init__ where self._telemetry is set to None.
        if self._telemetry is not None:
            self._telemetry.start()

        # Opt-in filesystem watcher (qfg-mol-3gy). Started after the first
        # install so the initial envelope is in place before any reload can
        # race the load. Registration failures (read-only fs, missing path)
        # log and downgrade — the SDK keeps serving the initial envelope.
        if self._data_dir_auto_reload and self._datadir:
            self._start_datadir_watcher()

    def _start_datadir_watcher(self) -> None:
        from .datadir_watcher import DatadirWatcher

        def _on_error(err: BaseException) -> None:
            logger.warning("Quonfig datadir watcher error: %s: %s", type(err).__name__, err)

        watcher = DatadirWatcher(
            datadir=self._datadir or "",
            debounce_ms=self._data_dir_auto_reload_debounce_ms,
            on_change=self._reload_datadir,
            on_error=_on_error,
        )
        if not watcher.start():
            logger.warning(
                "Quonfig data_dir_auto_reload requested but watcher registration failed; "
                "continuing without auto-reload"
            )
            return
        self._datadir_watcher = watcher

    def _reload_datadir(self) -> None:
        """Re-read the datadir into a fresh envelope and atomically install it.

        Parse-then-swap: build the new envelope first, then call
        `_store.update` (which already takes the store lock). On any failure
        (mid-write JSON garble, RuntimeError from the loader), keep the
        previous envelope and do NOT fire `on_config_update`.
        """
        if self._shutdown.is_set():
            return
        from .datadir import load_datadir

        try:
            envelope = load_datadir(self._datadir or "", self._environment)
        except Exception as e:  # noqa: BLE001 — parse-then-swap: never expose broken state
            logger.warning(
                "Quonfig datadir reload failed; keeping previous envelope: %s: %s",
                type(e).__name__,
                e,
            )
            return
        self._store.update(envelope)
        self._fire_on_config_update()

    def _reset_init_state(self, *, ready: bool) -> None:
        """Fresh init/readiness state: at construction, at the start of each
        ``init()``, and in a forked child (an inherited ``Event``'s lock is not
        reinitialized by ``threading``'s own after-fork hook)."""
        self._ready = threading.Event()
        if ready:
            self._ready.set()
        self._ready_lock = threading.Lock()
        self._init_wake = threading.Event()
        self._init_loop_stop = threading.Event()
        self._init_started_at: Optional[float] = None
        # ``primary=<host>: <error>; secondary=...`` from the latest attempt.
        self._init_leg_errors = ""
        # The same for the attempt in flight: its legs settled before the init
        # deadline (what a deadline that cuts it reports).
        self._init_attempt_errors = ""
        # Attempts completed (for the progress lines) and started.
        self._init_attempts = 0
        self._init_attempts_started = 0
        # Some leg of the latest STARTED attempt answered (any status) or
        # failed fast before the init deadline. While an attempt is in flight
        # this is that attempt; in the backoff gap it is the last completed
        # one, so the deadline reason is "timeout" iff it stays False
        # (Decisions 7 and 10).
        self._init_attempt_answered = False
        # Monotonic init deadline under fail/continue with init_timeout_ms > 0
        # (None otherwise), and set once the reason is decided. No attempt
        # starts at or past the deadline until then (matches sdk-go).
        self._init_deadline: Optional[float] = None
        self._init_decided = threading.Event()
        # Latest attempt: 401/403 from every leg (the status), and which legs.
        self._init_auth_status = 0
        self._init_auth_legs = ""
        # An init WARN/ERROR was logged, so the heal is logged too.
        self._init_problem_logged = False
        # One not-ready reporter per init, however many init() calls join it.
        self._not_ready_reporter_started = False

    def _has_update_channel(self) -> bool:
        return self._enable_sse or self._fallback_poller is not None

    def _load_from_api(self) -> None:
        """Start the init retry loop and the update channel.

        The loop runs on a background thread; ``init()`` then blocks in
        ``_await_init`` until a config loads or ``on_init_failure`` resolves
        the wait. Each attempt is one hedged primary+secondary fetch; between
        attempts it backs off with jitter (0.5s, 1s, 2s, ... capped at 30s).
        """
        assert self._transport is not None
        ready = self._store.install_count() > 0
        self._reset_init_state(ready=ready)
        self._poll_engage_pending = False
        self._init_started_at = time.monotonic()
        if self._on_init_failure != "wait" and self._init_timeout_ms > 0:
            self._init_deadline = self._init_started_at + self._init_timeout_ms / 1000.0
        logger.debug(
            "[quonfig] init: fetching config (init_timeout_ms=%d, on_init_failure=%s)",
            self._init_timeout_ms,
            self._on_init_failure,
            extra={"event": "quonfig.init.start"},
        )
        stop = self._init_loop_stop

        def _init_loop() -> None:
            backoff = 0.5
            attempt = 0
            auth_logged = False
            while not (self._shutdown.is_set() or stop.is_set() or self._ready.is_set()):
                if self._init_past_deadline():
                    # The deadline fell in the backoff gap: the last completed
                    # attempt decides the reason, so start nothing until the
                    # init() caller has decided.
                    self._init_wake.set()
                    self._init_decided.wait(0.05)
                    continue
                attempt += 1
                installed = False
                self._init_attempt_answered = False
                self._init_attempt_errors = ""
                self._init_attempts_started = attempt
                try:
                    installed = self._fetch_and_install_hedged(initial=True)
                except Exception as e:  # noqa: BLE001 — keep retrying
                    self._init_leg_errors = _redact_userinfo(f"{type(e).__name__}: {e}")
                    self._note_init_leg_answered()
                    self._init_auth_status = 0
                self._init_attempts = attempt
                if installed or self._ready.is_set() or self._shutdown.is_set() or stop.is_set():
                    break
                if self._init_auth_status:
                    if self._on_init_failure == "wait" and not auth_logged:
                        auth_logged = True
                        self._init_problem_logged = True
                        logger.error(
                            "[quonfig] init: SDK key rejected (%d) by %s. Check the key and "
                            "environment. on_init_failure=wait: still blocking startup and "
                            "retrying.",
                            self._init_auth_status,
                            self._init_auth_legs,
                            extra={"event": "quonfig.init.unauthorized"},
                        )
                elif attempt == 1 and self._init_timeout_ms > 0:
                    # With init_timeout_ms <= 0 there is no retry window: the
                    # policy line follows this single attempt directly.
                    self._init_problem_logged = True
                    logger.warning(
                        "[quonfig] init: config not loaded yet, retrying until "
                        "init_timeout_ms (%s). %s",
                        _fmt_seconds(self._init_timeout_ms),
                        self._init_leg_errors or "no delivery leg answered",
                        extra={"event": "quonfig.init.retrying"},
                    )
                self._init_wake.set()
                delay = backoff / 2 + random.uniform(0, backoff / 2)
                backoff = min(backoff * 2, 30.0)
                if stop.wait(delay):
                    break

        threading.Thread(target=_init_loop, daemon=True, name="quonfig-init").start()

        # Announce the chosen update channel once, before wiring it up, so a
        # deployer can see from the logs which one is live. Mirrors sdk-node's
        # `logBootMode` (qfg-47c2.7 / qfg-0xj3.1).
        self._log_boot_mode()

        if self._enable_sse:
            # Start SSE for live updates. SSE state edges drive the Layer 2
            # fallback poller (engage on initial failure / sustained disconnect,
            # disengage on recovery) — see `_handle_sse_state_change`.
            self._start_sse()
        elif self._fallback_poller is not None:
            # SSE is off, so the Layer 2 poller is the ONLY update channel. It
            # is engaged when init() resolves (``_engage_polling_after_init``)
            # rather than here: ``_handle_sse_state_change`` can never fire
            # without an SSE client (qfg-0xj3.1), and an engage-time fetch
            # racing the init loop could hand the init attempt a different
            # answer than the poller got (qfg-9p4i.8). Mirrors sdk-node's
            # `engageFallbackPoller("sse-disabled")`.
            self._poll_engage_pending = True

        # Start telemetry
        if self._telemetry is not None:
            self._telemetry.start()

    def _log_boot_mode(self) -> None:
        """Log which channel will actually deliver config updates.

        Message shapes mirror sdk-node's ``logBootMode`` so the four modes read
        identically across SDKs.
        """
        if self._enable_sse and self._fallback_poll_enabled:
            logger.info(
                "[quonfig] update channel: SSE (real-time) with HTTP fallback poll every "
                "%dms when SSE is unavailable",
                self._fallback_poll_interval_ms,
            )
        elif self._enable_sse:
            logger.info(
                "[quonfig] update channel: SSE only (fallback poll disabled — set "
                "fallback_poll_enabled=True for HTTP fallback during SSE outages)"
            )
        elif self._fallback_poll_enabled:
            logger.info(
                "[quonfig] update channel: HTTP polling only (every %dms; SSE disabled)",
                self._fallback_poll_interval_ms,
            )
        else:
            logger.info(
                "[quonfig] update channel: NONE (both SSE and fallback poll are disabled — "
                "config will not refresh after init; call refresh() or "
                "update_if_staler_than() to pull a new snapshot)"
            )

    def _finish_init(self) -> None:
        self._evaluator = Evaluator(self._store, self._environment)
        self._initialized.set()
        # Release an init loop held at the deadline (see _init_past_deadline).
        self._init_decided.set()

    def _engage_polling_after_init(self) -> None:
        """Polling mode (``enable_sse=False``): engage the poller once init()
        resolves, whatever the outcome. Its engage-time fetch is a 304 after a
        successful init, and the retry channel after a failed one."""
        if not self._poll_engage_pending:
            return
        self._poll_engage_pending = False
        if self._fallback_poller is not None and not self._shutdown.is_set():
            self._fallback_poller.engage("sse-disabled")

    def _await_init(self) -> None:
        """Block the ``init()`` caller until a config loads, or until
        ``on_init_failure`` resolves the wait (design sections B.3 and C)."""
        try:
            self._await_init_inner()
        finally:
            self._engage_polling_after_init()

    def _join_init(self) -> None:
        """A repeat ``init()`` on a started client: return at once when config
        is loaded, else wait on the existing retry and apply
        ``on_init_failure`` again, without starting anything new."""
        if self._ready.is_set():
            if not self._initialized.is_set():
                self._finish_init()
            return
        self._await_init_inner(started=time.monotonic())

    def _await_init_inner(self, started: Optional[float] = None) -> None:
        if started is None:
            started = self._init_started_at or time.monotonic()
        # init_timeout_ms <= 0: no window, but never decide before an attempt
        # has completed. Exactly one attempt runs, then on_init_failure applies
        # (design Decision 8).
        one_attempt = self._init_timeout_ms <= 0
        timeout_s = max(self._init_timeout_ms, 0) / 1000.0
        deadline = started + timeout_s
        next_progress = started + 5.0
        timed_out = False
        while True:
            # Clear BEFORE reading the flags: every waker sets its flag first,
            # so nothing set after this line is missed.
            self._init_wake.clear()
            if self._ready.is_set() or self._shutdown.is_set():
                # A close() during the wait returns quietly: the caller closed it.
                self._init_loop_stop.set()
                self._finish_init()
                return
            if self._init_auth_status and self._on_init_failure != "wait":
                self._resolve_init_unready(auth=True)
                return
            now = time.monotonic()
            if one_attempt and self._init_attempts == 0:
                # The first attempt is still in flight; the init loop sets
                # _init_wake when it completes.
                self._init_wake.wait(1.0)
                continue
            if not timed_out and now >= deadline:
                if self._on_init_failure != "wait":
                    self._resolve_init_unready(auth=False)
                    return
                timed_out = True
                self._init_problem_logged = True
                logger.warning(
                    "[quonfig] init: no config after %.1fs. on_init_failure=wait: still "
                    "blocking startup and retrying indefinitely. %s. Use "
                    'on_init_failure="fail" or "continue" to bound startup.',
                    now - started,
                    self._init_leg_errors or "no delivery leg answered",
                    extra={"event": "quonfig.init.wait_timeout"},
                )
                next_progress = now + 30.0
            elif now >= next_progress:
                self._init_problem_logged = True
                if timed_out:
                    logger.warning(
                        "[quonfig] init: still blocked waiting for config (%s elapsed, "
                        "attempt %d). %s",
                        _fmt_since(now - started),
                        self._init_attempts,
                        self._init_leg_errors or "no delivery leg answered",
                        extra={"event": "quonfig.init.wait_progress"},
                    )
                    next_progress += 30.0
                else:
                    logger.warning(
                        "[quonfig] init: still waiting for config (%.1fs elapsed of %s, "
                        "attempt %d). %s",
                        now - started,
                        _fmt_seconds(self._init_timeout_ms),
                        self._init_attempts,
                        self._init_leg_errors or "no delivery leg answered",
                        extra={"event": "quonfig.init.waiting"},
                    )
                    next_progress += 5.0
            wake_at = next_progress if timed_out else min(deadline, next_progress)
            self._init_wake.wait(max(0.0, min(wake_at - time.monotonic(), 1.0)))

    def _resolve_init_unready(self, *, auth: bool) -> None:
        """init() ends with no config under ``fail`` or ``continue``: log the
        contract line, keep the client retrying, and raise under ``fail``."""
        if self._ready.is_set():
            # Another channel installed a config while this attempt failed.
            self._init_loop_stop.set()
            self._finish_init()
            return
        elapsed = time.monotonic() - (self._init_started_at or time.monotonic())
        # An attempt still in flight is the last attempt: report its settled
        # legs, not the previous attempt's errors.
        in_flight = self._init_attempts_started > self._init_attempts
        errs = (
            self._init_attempt_errors if in_flight else self._init_leg_errors
        ) or "no delivery leg answered"
        # Decisions 7 and 10: the attempt in flight at the deadline is the last
        # one; in the backoff gap the last completed one decides. Either way:
        # timeout iff none of its legs answered or failed fast (no attempt
        # started at all is a timeout too). Read before _finish_init lets the
        # init loop start another attempt.
        timeout = self._init_attempts_started == 0 or not self._init_attempt_answered
        mode = self._on_init_failure
        self._init_problem_logged = True
        # The update channel (SSE / fallback poller) takes over the retrying.
        # With neither configured the init loop itself keeps going, so no
        # client is ever permanently dead.
        if self._has_update_channel():
            self._init_loop_stop.set()
        self._finish_init()
        if not self._not_ready_reporter_started:
            self._not_ready_reporter_started = True
            self._start_not_ready_reporter()

        if auth:
            status, legs = self._init_auth_status, self._init_auth_legs
            if mode == "fail":
                logger.error(
                    "[quonfig] init FAILED: SDK key rejected (%d) by %s. Check the key and "
                    "environment. on_init_failure=fail: raising now.",
                    status,
                    legs,
                    extra={"event": "quonfig.init.unauthorized"},
                )
                raise QuonfigInitError(
                    f"Quonfig init failed: the SDK key was rejected (HTTP {status}) by {legs} "
                    f"({errs}). Check the key and environment.",
                    reason="unauthorized",
                    leg_errors=errs,
                )
            logger.error(
                "[quonfig] init FAILED: SDK key rejected (%d) by %s. Check the key and "
                "environment. on_init_failure=continue: STARTING ON CODE DEFAULTS. "
                "Retrying in background.",
                status,
                legs,
                extra={"event": "quonfig.init.unauthorized"},
            )
            return

        if mode == "fail":
            err_cls = QuonfigInitTimeoutError if timeout else QuonfigInitError
            logger.error(
                "[quonfig] init FAILED: no config after %.1fs. %s. on_init_failure=fail: "
                'raising %s. Options: on_init_failure="wait" to keep waiting, '
                'on_init_failure="continue" to start on code defaults, or raise '
                "init_timeout_ms.",
                elapsed,
                errs,
                err_cls.__name__,
                extra={"event": "quonfig.init.failed"},
            )
            if timeout:
                raise QuonfigInitTimeoutError(
                    f"Quonfig did not initialize within {self._init_timeout_ms}ms ({errs}). "
                    "The client keeps retrying in the background.",
                    leg_errors=errs,
                )
            raise QuonfigInitError(
                f"Quonfig init failed: no config after {elapsed:.1f}s ({errs}). "
                "The client keeps retrying in the background.",
                reason="unavailable",
                leg_errors=errs,
            )
        logger.error(
            "[quonfig] init: no config after %.1fs. on_init_failure=continue: STARTING ON "
            "CODE DEFAULTS. This instance may disagree with the rest of your fleet. "
            "Retrying in background. %s",
            elapsed,
            errs,
            extra={"event": "quonfig.init.continue"},
        )

    def _start_not_ready_reporter(self) -> None:
        """While a client that finished init() without config stays unready:
        WARN every 30s for 5 minutes, then every 5 minutes (section C)."""
        shutdown = self._shutdown
        ready = self._ready
        started = self._init_started_at or time.monotonic()

        def _run() -> None:
            resolved_at = time.monotonic()
            while True:
                interval = 30.0 if time.monotonic() - resolved_at < 300.0 else 300.0
                if shutdown.wait(interval) or ready.is_set():
                    return
                logger.warning(
                    "[quonfig] still not connected to Quonfig delivery (%s since start); "
                    "serving defaults. %s",
                    _fmt_since(time.monotonic() - started),
                    self._init_leg_errors or "no delivery leg answered",
                    extra={"event": "quonfig.init.not_connected"},
                )

        threading.Thread(target=_run, daemon=True, name="quonfig-init-watch").start()

    def _wait_initialized(self) -> None:
        """Prepare a read. Getters never block on init (2.0.0, design B.3):
        ``init()`` is the only gate. Before the first config a getter answers
        from the empty store, so the caller's default (or ``on_no_default``).

        In a forked child whose lazy rebuild failed under ``fail``, raises the
        sticky ``QuonfigInitError`` until the child heals (qfg-6vno.23)."""
        self._ensure_rebuilt_after_fork()
        if self._fork_init_error is not None:
            self._raise_sticky_fork_init_error()
        if self._evaluator is None:
            self._evaluator = Evaluator(self._store, self._environment)
        if not self._started and not self._warned_get_before_init:
            self._warned_get_before_init = True
            logger.warning(
                "[quonfig] a getter was called before init(); serving defaults. "
                "Call client.init() at startup."
            )

    # ------------------------------------------------------------------
    # Context helpers
    # ------------------------------------------------------------------

    def _effective_contexts(self, contexts: Optional[Contexts]) -> Contexts:
        """Merge global, scoped (per thread / asyncio task), and per-call contexts."""
        # Order global, scoped, per-call; a later layer's named context
        # replaces the whole earlier one of the same name. Each namespace is
        # copied, so the read works from its own snapshot (qfg-hcu43.7).
        return merge_contexts_for_read(self._global_context, get_thread_context(), contexts)

    # ------------------------------------------------------------------
    # Core evaluate + resolve
    # ------------------------------------------------------------------

    def _read(
        self,
        key: str,
        contexts: Optional[Contexts],
        expected: str,
    ) -> "tuple[Any, Optional[BaseException]]":
        """Evaluate and resolve ``key`` and apply the typed-getter contract.

        Returns ``(value, None)`` on success, ``(_NO_DEFAULT, None)`` for a
        missing key (or a flag with no matching rule), and
        ``(_NO_DEFAULT, err)`` for a failed read: a type mismatch, a malformed
        value, an unset ENV_VAR, a decryption failure or any other resolution
        error. Never raises for a failed read; the caller decides between
        default, ``None`` and raising (qfg-zvyy).
        """
        self._wait_initialized()
        assert self._evaluator is not None
        merged = self._effective_contexts(contexts)
        result = self._evaluator.evaluate(key, merged)
        if result.hash_property_missing:
            self._warn_hash_property_missing(key, result)

        if result.reason == "MISSING" or result.value is None:
            return _NO_DEFAULT, None

        try:
            resolved = self._resolver.resolve(
                result.value,
                merged,
                config_key=key,
                weighted_value_index=result.weighted_value_index,
                value_type=result.value_type,
                config_type=result.config_type,
            )
        except Exception as e:  # noqa: BLE001 - every resolution error is a failed read
            return _NO_DEFAULT, e

        # Record telemetry after resolving so resolved_value is available
        if self._telemetry is not None:
            result.resolved_value = resolved
            # Redact selectedValue for confidential / encrypted values before
            # the eval-summary aggregator sees it (matches Reforge SDK
            # reportable_wrapped_value pattern). The aggregator drops
            # log_level evaluations, so their redacted form is never used.
            if result.config_type != "log_level":
                result.reportable_value = compute_reportable_value_for(
                    result.value, result.weighted_value_index, result.config_type
                )
            try:
                self._telemetry.record_evaluation(result)
                if merged:
                    self._telemetry.record_context(merged)
            except Exception:
                pass  # telemetry must never break a getter (qfg-6vno.14)

        value_type = _resolved_value_type(result)
        typed, failure = _typed_value(resolved, value_type, expected)
        if failure is not None:
            return _NO_DEFAULT, _typed_read_error(key, value_type, expected, failure)
        return typed, None

    def _typed_get(
        self,
        key: str,
        default: Any,
        contexts: Optional[Contexts],
        expected: str,
    ) -> Any:
        """The plain getters (qfg-zvyy). A found value of the right type is
        returned. A missing key follows ``default`` / ``on_no_default``. A
        failed read logs one WARN per key, then returns ``default`` if one was
        given; with no default it raises the read error under
        ``on_no_default="error"`` (``get_or_raise``) and returns ``None``
        otherwise."""
        value, err = self._read(key, contexts, expected)
        if err is None:
            if value is _NO_DEFAULT:
                return self._handle_missing(key, default)
            return value
        if default is not _NO_DEFAULT:
            outcome = "returning the caller's default"
        elif self._on_no_default == "error":
            outcome = 'no default was passed, so the read raises (on_no_default="error")'
        else:
            outcome = "no default was passed, returning None"
        self._warn_read_failure(key, str(err), outcome)
        if default is not _NO_DEFAULT:
            return default
        if self._on_no_default == "error":
            if isinstance(err, QuonfigError):
                raise err
            raise QuonfigKeyNotFoundError(f"No value found for key '{key}': {err}") from err
        return None

    def _telemetry_reason_to_string(self, telemetry_reason: int, eval_reason: str) -> str:
        """Translate the internal telemetry-reason code to the OF-aligned
        EvaluationDetails ``reason`` string. Falls back to ``EvalResult.reason``
        when the telemetry code is unset (0)."""
        if telemetry_reason == 1:
            return "STATIC"
        if telemetry_reason == 2:
            return "TARGETING_MATCH"
        if telemetry_reason == 3:
            return "SPLIT"
        # telemetry_reason == 0 — derive from the evaluator's coarse reason.
        # RULE_MATCH is the env-rule-matched path; treat as TARGETING_MATCH.
        if eval_reason == "RULE_MATCH" or eval_reason == "DEFAULT":
            return "TARGETING_MATCH"
        return "TARGETING_MATCH"

    def _evaluate_details(
        self,
        key: str,
        expected_type: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[Any]:
        """Shared backbone for the public ``*_details`` getters.

        Returns an ``EvaluationDetails`` describing how the value was selected
        — STATIC / TARGETING_MATCH / SPLIT for successful evaluations, DEFAULT
        when the flag exists but no rule matched, and ERROR (with an
        ``error_code``) for FLAG_NOT_FOUND, TYPE_MISMATCH, PARSE_ERROR (a
        malformed ENV_VAR or stored value) and other failures (GENERAL).
        Never raises — callers can rely on a return value in all cases.

        ``expected_type="stored"`` is the stored-form read behind
        ``evaluate_details``: no type check, durations stay ISO 8601 text, and
        ``value_type`` is set on the result.
        """
        stored = expected_type == "stored"
        try:
            self._wait_initialized()
            assert self._evaluator is not None
            if self._transport is not None and not self._ready.is_set():
                # Network mode with no config yet (init still running, or a
                # caught fail / continue still healing): design B.3.
                return EvaluationDetails(
                    value=None,
                    reason="ERROR",
                    error_code="PROVIDER_NOT_READY",
                    error_message="Quonfig has not loaded a config yet",
                    variant=self._build_variant("ERROR", None, None),
                    flag_metadata=self._build_flag_metadata(None, None, None, None, None),
                )
            merged = self._effective_contexts(contexts)
            result = self._evaluator.evaluate(key, merged)
            if result.hash_property_missing:
                self._warn_hash_property_missing(key, result)

            # Distinguish flag-not-in-store (FLAG_NOT_FOUND) from
            # flag-exists-but-no-rule-matched (DEFAULT). The evaluator returns
            # MISSING in both cases, so we use config_id as the discriminator:
            # it is only ``None`` when the store had no entry for this key.
            if result.reason == "MISSING":
                if result.config_id is None:
                    return EvaluationDetails(
                        value=None,
                        reason="ERROR",
                        error_code="FLAG_NOT_FOUND",
                        error_message=f"Flag '{key}' not found",
                        variant=self._build_variant("ERROR", None, None),
                        flag_metadata=self._build_flag_metadata(None, None, None, None, None),
                    )
                return EvaluationDetails(
                    value=None,
                    reason="DEFAULT",
                    variant=self._build_variant("DEFAULT", None, None),
                    flag_metadata=self._build_flag_metadata(
                        result.config_id, result.config_type, None, None, None
                    ),
                )

            if result.value is None:
                # Rule matched but produced no Value — treat as DEFAULT.
                return EvaluationDetails(
                    value=None,
                    reason="DEFAULT",
                    variant=self._build_variant("DEFAULT", None, None),
                    flag_metadata=self._build_flag_metadata(
                        result.config_id, result.config_type, None, None, None
                    ),
                )

            try:
                resolved = self._resolver.resolve(
                    result.value,
                    merged,
                    config_key=key,
                    weighted_value_index=result.weighted_value_index,
                    value_type=result.value_type,
                    stored_form=stored,
                    config_type=result.config_type,
                )
            except QuonfigEnvVarCoerceError as e:
                # A malformed ENV_VAR value or stored duration: present, but
                # not parseable as the config's type (qfg-wg1n).
                self._warn_read_failure(key, str(e), _DETAILS_ERROR_OUTCOME)
                return EvaluationDetails(
                    value=None,
                    reason="ERROR",
                    error_code="PARSE_ERROR",
                    error_message=str(e),
                    variant=self._build_variant("ERROR", None, None),
                    flag_metadata=self._build_flag_metadata(
                        result.config_id, result.config_type, None, None, None
                    ),
                )
            except Exception as e:  # noqa: BLE001 - a failed read, reported as ERROR
                # Unset ENV_VAR, decryption failure, stringified JSON.
                self._warn_read_failure(key, str(e), _DETAILS_ERROR_OUTCOME)
                return EvaluationDetails(
                    value=None,
                    reason="ERROR",
                    error_code="GENERAL",
                    error_message=str(e),
                    variant=self._build_variant("ERROR", None, None),
                    flag_metadata=self._build_flag_metadata(
                        result.config_id, result.config_type, None, None, None
                    ),
                )

            # Record telemetry for successful resolutions, mirroring _get so
            # the *_details path produces the same eval-summary aggregation as
            # the original getters.
            if self._telemetry is not None:
                result.resolved_value = resolved
                # As in _read: the aggregator drops log_level evaluations.
                if result.config_type != "log_level":
                    result.reportable_value = compute_reportable_value_for(
                        result.value, result.weighted_value_index, result.config_type
                    )
                try:
                    self._telemetry.record_evaluation(result)
                    if merged:
                        self._telemetry.record_context(merged)
                except Exception:
                    pass  # telemetry must never break a getter

            reason_str = self._telemetry_reason_to_string(result.telemetry_reason, result.reason)

            # The typed-getter contract (qfg-zvyy), shared with the plain
            # getters: no string coercion, safe int <-> double only. A wrong
            # type is TYPE_MISMATCH; a malformed stored number is PARSE_ERROR,
            # like a malformed ENV_VAR value or duration (qfg-wg1n). The
            # stored-form read skips the check.
            value_type = _resolved_value_type(result)
            if stored:
                coerced, failure = resolved, None
            else:
                coerced, failure = _typed_value(resolved, value_type, expected_type)
            if failure is not None:
                err = _typed_read_error(key, value_type, expected_type, failure)
                self._warn_read_failure(key, str(err), _DETAILS_ERROR_OUTCOME)
                return EvaluationDetails(
                    value=None,
                    reason="ERROR",
                    error_code="TYPE_MISMATCH" if failure == _MISMATCH else "PARSE_ERROR",
                    error_message=str(err),
                    variant=self._build_variant("ERROR", None, None),
                    flag_metadata=self._build_flag_metadata(
                        result.config_id, result.config_type, None, None, None
                    ),
                )

            wvi = result.weighted_value_index if result.weighted_value_index >= 0 else None
            return EvaluationDetails(
                value=coerced,
                reason=reason_str,
                variant=self._build_variant(reason_str, result.row_index, wvi),
                flag_metadata=self._build_flag_metadata(
                    result.config_id,
                    result.config_type,
                    result.row_index,
                    wvi,
                    reason_str,
                    hash_property_missing=result.hash_property_missing,
                ),
                value_type=(value_type or None) if stored else None,
            )
        except QuonfigInitError as e:
            # A forked child's sticky ``fail`` rebuild error (qfg-6vno.23): the
            # plain getters raise it, ``*_details`` report not-ready instead.
            return EvaluationDetails(
                value=None,
                reason="ERROR",
                error_code="PROVIDER_NOT_READY",
                error_message=str(e),
                variant=self._build_variant("ERROR", None, None),
                flag_metadata=self._build_flag_metadata(None, None, None, None, None),
            )
        except Exception as e:  # noqa: BLE001 — *_details must never raise
            return EvaluationDetails(
                value=None,
                reason="ERROR",
                error_code="GENERAL",
                error_message=str(e),
                variant=self._build_variant("ERROR", None, None),
                flag_metadata=self._build_flag_metadata(None, None, None, None, None),
            )

    def _build_variant(
        self,
        reason: str,
        rule_index: Optional[int],
        weighted_value_index: Optional[int],
    ) -> str:
        """Build the variant string per the cross-SDK spec
        (``project/plans/openfeature-resolution-details.md`` §2)."""
        if reason == "STATIC":
            return "static"
        if reason == "TARGETING_MATCH":
            return f"targeting:{rule_index if rule_index is not None else 0}"
        if reason == "SPLIT":
            return f"split:{weighted_value_index if weighted_value_index is not None else 0}"
        return "default"

    def _build_flag_metadata(
        self,
        config_id: Optional[str],
        config_type: Optional[str],
        rule_index: Optional[int],
        weighted_value_index: Optional[int],
        reason: Optional[str],
        hash_property_missing: bool = False,
    ) -> Dict[str, Any]:
        """Build the flag_metadata dict per the cross-SDK spec
        (``project/plans/openfeature-resolution-details.md`` §3) using
        Python's snake_case keys and the wire's snake_case config_type."""
        md: Dict[str, Any] = {}
        if config_id:
            md["config_id"] = config_id
        if config_type:
            md["config_type"] = config_type
        if self._environment:
            md["environment"] = self._environment
        if rule_index is not None and rule_index >= 0 and reason in ("TARGETING_MATCH", "SPLIT"):
            md["rule_index"] = rule_index
        if weighted_value_index is not None and reason == "SPLIT":
            md["weighted_value_index"] = weighted_value_index
        if hash_property_missing:
            # camelCase on purpose: the cross-SDK metadata key (qfg-9dxb.8).
            md["hashPropertyMissing"] = True
        return md

    def _warn_hash_property_missing(self, key: str, result: EvalResult) -> None:
        """Log once per config key that a weighted rollout's hash property
        was missing from context, so an empty value was hashed instead."""
        if key in self._hash_missing_warned:
            return
        self._hash_missing_warned.add(key)
        raw = result.value.value if result.value is not None else None
        prop = raw.get("hashByPropertyName", "") if isinstance(raw, dict) else ""
        logger.warning(
            'quonfig: weighted rollout for "%s" hashes on "%s" which is missing '
            "from context; hashing an empty value instead",
            key,
            prop,
        )

    def _warn_read_failure(self, key: str, reason: str, outcome: str) -> None:
        """Log once per config key per client that a read returned no value,
        so a broken config is not mistaken for "using the default". The
        reason names the key and types, never the value (qfg-zvyy).
        ``outcome`` says what the read then did (returned the default,
        returned None/False, returned reason ERROR, or raised), so the line
        never claims a default applied when the read actually raised."""
        with self._read_failure_lock:
            if key in self._read_failure_warned:
                return
            self._read_failure_warned.add(key)
        logger.warning(
            "quonfig: read of '%s' failed (%s); %s",
            key,
            reason,
            outcome,
        )

    def _handle_missing(self, key: str, default: Any) -> Any:
        if default is not _NO_DEFAULT:
            return default
        if self._on_no_default == "error":
            raise QuonfigKeyNotFoundError(
                f"No value found for key '{key}' and no default was provided"
            )
        elif self._on_no_default == "warn":
            logger.warning("No value found for key '%s'", key)
        return None

    # ------------------------------------------------------------------
    # Typed getters
    # ------------------------------------------------------------------

    def get(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Any:
        """Get any config value by key, returning the raw Python value.

        Untyped, so there is no type check; a resolution failure (unset
        ENV_VAR, decryption failure) follows the same rule as the typed
        getters."""
        return self._typed_get(key, default, contexts, "any")

    def get_string(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[str]:
        """A string (or log_level) config. Any other type is a type mismatch."""
        return self._typed_get(key, default, contexts, "string")

    def get_int(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[int]:
        """An int config, or a double holding a whole number within
        +/-(2^53-1). Never truncates: 3.9 is a type mismatch."""
        return self._typed_get(key, default, contexts, "int")

    def get_float(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[float]:
        """A double config, or an int config (30 -> 30.0)."""
        return self._typed_get(key, default, contexts, "float")

    def get_bool(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[bool]:
        """A bool config. A stored string ``"false"`` is a type mismatch,
        never a bool."""
        return self._typed_get(key, default, contexts, "bool")

    def get_string_list(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[List[str]]:
        """A string_list config. A stored string is a type mismatch, never a
        one-element list."""
        return self._typed_get(key, default, contexts, "string_list")

    def get_json(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Any:
        """A json config. Any other type is a type mismatch."""
        return self._typed_get(key, default, contexts, "json")

    def get_duration(
        self,
        key: str,
        default: Any = _NO_DEFAULT,
        contexts: Optional[Contexts] = None,
    ) -> Optional[float]:
        """Get a duration value in seconds.

        The stored or ENV_VAR string must match the ISO-8601 grammar
        (qfg-2agi decision 1). A malformed value or a config of another type
        returns ``default`` and logs a warning once per key; with no default
        it returns None, or raises (``QuonfigEnvVarCoerceError`` /
        ``QuonfigTypeMismatchError``) when ``on_no_default="error"``.
        """
        return self._typed_get(key, default, contexts, "duration")

    def is_feature_enabled(
        self,
        key: str,
        default: bool = False,
        contexts: Optional[Contexts] = None,
    ) -> bool:
        """True only when the flag resolves to the bool ``True``.

        Never raises. A missing key, a flag with no matching rule, a
        non-bool value (including the string ``"true"``) and any resolution
        error return ``default`` (False unless given) and log one WARN per
        key (qfg-zvyy)."""
        try:
            value, err = self._read(key, contexts, "bool")
        except Exception as e:  # noqa: BLE001 - is_feature_enabled never raises
            value, err = _NO_DEFAULT, e
        if err is None and value is not _NO_DEFAULT:
            return bool(value)
        reason = str(err) if err is not None else "missing key or no matching rule"
        self._warn_read_failure(key, reason, f"returning {default!r}")
        return default

    # ------------------------------------------------------------------
    # *_details API — value + reason + error_code, no exceptions
    # ------------------------------------------------------------------

    def get_bool_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[bool]:
        """Resolve a bool flag and surface the evaluation reason.

        Never raises. Errors come back as ``reason="ERROR"`` with an
        ``error_code`` of ``"FLAG_NOT_FOUND"``, ``"TYPE_MISMATCH"``,
        ``"PARSE_ERROR"`` (a malformed ENV_VAR or stored value), or
        ``"GENERAL"``.
        """
        return self._evaluate_details(key, "bool", contexts)

    def get_string_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[str]:
        """Resolve a string flag and surface the evaluation reason."""
        return self._evaluate_details(key, "string", contexts)

    def get_int_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[int]:
        """Resolve an int flag and surface the evaluation reason."""
        return self._evaluate_details(key, "int", contexts)

    def get_float_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[float]:
        """Resolve a float flag and surface the evaluation reason."""
        return self._evaluate_details(key, "float", contexts)

    def get_string_list_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[List[str]]:
        """Resolve a string-list flag and surface the evaluation reason."""
        return self._evaluate_details(key, "string_list", contexts)

    def get_json_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[Any]:
        """Resolve a JSON flag and surface the evaluation reason. A config of
        any other type is ``TYPE_MISMATCH`` (3.0.0; 2.x was untyped)."""
        return self._evaluate_details(key, "json", contexts)

    def evaluate_details(
        self,
        key: str,
        contexts: Optional[Contexts] = None,
    ) -> EvaluationDetails[Any]:
        """Evaluate a config of any type and return its value in its stored
        form, with evaluation details.

        There is no type check or conversion: a duration is its ISO 8601 text
        exactly as stored (``"PT90S"``, where ``get_duration`` returns
        seconds), a ``json`` config its object, a ``string_list`` its list.
        ``value_type`` on the result is the config's stored type. ENV_VAR
        provision and decryption still apply, and an ENV_VAR value is coerced
        to the config's type as in the typed getters. Reason, variant,
        ``flag_metadata``, error codes and telemetry match the typed
        ``*_details`` getters. A malformed ENV_VAR value or a malformed stored
        duration is ``reason="ERROR"`` with ``error_code="PARSE_ERROR"``. An
        unset ENV_VAR or a decryption failure is ``GENERAL``. Never raises.
        Matches ``evaluateDetails`` in sdk-node and ``evaluate_details`` in
        sdk-ruby (qfg-177f).
        """
        return self._evaluate_details(key, "stored", contexts)

    @property
    def logger_key(self) -> Optional[str]:
        """The config key used by ``should_log(logger_path=...)`` to look up
        per-logger levels. ``None`` unless set at construction time."""
        return self._logger_key

    def should_log(
        self,
        config_key: Optional[str] = None,
        desired_level: Optional[str] = None,
        contexts: Optional[Contexts] = None,
        *,
        logger_path: Optional[str] = None,
    ) -> bool:
        """Return True if a message at ``desired_level`` should be emitted.

        Two shapes are supported:

        1. ``should_log(config_key="log-level.my-app", desired_level="info")``
           — primitive. Evaluates the named config as a log level. The caller
           is responsible for any per-logger routing. The full stored key is
           required; the SDK does NOT auto-prefix "log-level.".

        2. ``should_log(logger_path="MyApp.Services.Auth", desired_level="info")``
           — convenience. Requires ``logger_key`` on the Quonfig constructor.
           The SDK evaluates ``logger_key`` with
           ``contexts["quonfig-sdk-logging"] = {"key": logger_path}`` merged
           in, so a single log-level config can drive per-logger overrides
           via the normal rule engine. ``logger_path`` is passed through
           verbatim — no normalization.

        Raises ``ValueError`` if neither or both of ``config_key`` /
        ``logger_path`` are provided, or if ``logger_path`` is provided
        without a configured ``logger_key``.
        """
        if desired_level is None:
            raise ValueError("should_log requires `desired_level`.")

        if config_key is not None and logger_path is not None:
            raise ValueError("should_log: pass either `config_key` or `logger_path`, not both.")

        resolved_contexts = contexts

        if logger_path is not None:
            if not self._logger_key:
                raise ValueError(
                    "should_log(logger_path=...) requires the `logger_key` option on the "
                    'Quonfig constructor. Pass `logger_key="log-level.<your-app>"` or '
                    "use the `config_key=...` form instead."
                )
            # Before the first config loads, return "no opinion" (allow)
            # instead of waiting up to init_timeout_ms: the logging filter and structlog
            # processor call this on every record, so waiting stalled every
            # thread that logged during startup (qfg-goi1.2.30). Matches
            # sdk-java. (Since 2.0.0 no getter blocks on init.)
            self._ensure_rebuilt_after_fork()
            if not self._ready.is_set():
                return True
            resolved_config_key: str = self._logger_key
            logger_ctx: Contexts = {
                QUONFIG_SDK_LOGGING_CONTEXT_NAME: {
                    QUONFIG_SDK_LOGGING_CONTEXT_KEY_PROP: logger_path
                }
            }
            # Read-path merge: the result only feeds this one evaluation.
            resolved_contexts = merge_contexts_for_read(contexts, logger_ctx)
        elif config_key is not None:
            resolved_config_key = config_key
        else:
            raise ValueError("should_log requires either `config_key` or `logger_path`.")

        desired_order = LOG_LEVEL_ORDER.get(desired_level.upper())
        if desired_order is None:
            # Unknown desired level — log it (match Go/Node/Ruby).
            return True

        # Evaluate the config; any error (missing, resolver failure) → log it.
        try:
            result, _ = self._read(resolved_config_key, resolved_contexts, "any")
        except Exception:
            return True

        if result is _NO_DEFAULT or result is None:
            return True

        configured_order = LOG_LEVEL_ORDER.get(str(result).upper())
        if configured_order is None:
            return True

        return desired_order >= configured_order

    # ------------------------------------------------------------------
    # Context scoping
    # ------------------------------------------------------------------

    def with_context(self, contexts: Contexts) -> "BoundQuonfig":
        self._ensure_rebuilt_after_fork()
        from .bound_client import BoundQuonfig

        return BoundQuonfig(self, contexts)

    @contextlib.contextmanager
    def scoped_context(self, contexts: Contexts):
        """Context manager that sets the scoped context for the duration.

        The scope is per thread and per asyncio task (a ``ContextVar``), so
        concurrent tasks on one event loop never see each other's scope, and a
        task created inside the scope inherits it.

        Nested scopes stack REPLACE_NAMED: the inner scope's named contexts
        replace the same-named outer ones wholesale, and outer named contexts
        the inner scope does not mention survive. The outer scope is restored
        on exit.
        """
        old = get_thread_context()
        handle = push_scoped_context(merge_contexts(old or {}, contexts or {}))
        try:
            yield self
        finally:
            pop_scoped_context(handle)

    # ------------------------------------------------------------------
    # Misc
    # ------------------------------------------------------------------

    def keys(self) -> List[str]:
        """Keys of every config currently loaded.

        A content reader, not a diagnostic: in a forked child it triggers the
        rebuild AND waits for that child's own first fetch, so it never hands
        back the empty pre-fetch store (qfg-lv4n.2).
        """
        self._wait_initialized()
        return self._store.keys()

    def raw_config(self, key: str) -> "Optional[ConfigResponse]":
        """Return the raw ``ConfigResponse`` envelope for ``key``, pre-unwrap.

        This is the loaded config entry exactly as it sits in the store —
        before any rule evaluation or value unwrapping. Returns ``None`` if
        no config with that key is loaded. Mirrors sdk-node's ``rawConfig``;
        intended for advanced usage / tooling that needs the on-the-wire
        shape rather than a resolved value.

        Like ``keys()``, a content reader: in a forked child it waits for that
        child's own first fetch rather than answering from the empty pre-fetch
        store (qfg-lv4n.2).
        """
        self._wait_initialized()
        return self._store.get(key)

    # ------------------------------------------------------------------
    # Layer 2 fallback poller — engage/disengage based on SSE state edges
    # ------------------------------------------------------------------

    def _handle_sse_state_change(self, state: str) -> None:
        """SSE state listener — drives the fallback poller's engage/disengage.

        States: ``connecting`` | ``connected`` | ``error`` | ``disconnected``.

        - ``connected``: clear pending engage, disengage poller (SSE recovered).
        - ``error`` BEFORE any successful connect: engage now (initial-fail).
        - ``error`` AFTER a successful connect: schedule a 2x-poll-interval
          grace timer; engage if the timer fires without reconnect.
        - ``connecting`` / ``disconnected``: no-op.
        """
        # Record the latest SSE state so `connection_state()` can derive the
        # customer-visible enum without re-reading transport internals.
        # ``connecting`` is not recorded: between an attempt's start and its
        # first valid frame the client keeps the state it had before the
        # attempt (supervisor contract Rule, qfg-goi1.10.44).
        if state != "connecting":
            with self._health_lock:
                self._last_sse_state = state

        # Fan out to caller's observability callback first; the chaos harness
        # and OpenFeature provider both rely on this edge stream.
        if self._on_sse_connection_state_change is not None:
            try:
                self._on_sse_connection_state_change(state)
            except Exception as e:  # noqa: BLE001
                # ERROR with the traceback, counted as a callback error, never
                # a restart (contract Test 5, qfg-6vno.29).
                self._record_callback_error("on_connection_state_change")
                logger.exception(
                    "Quonfig: on_sse_connection_state_change callback threw: %s: %s"
                    " — caught, continuing",
                    type(e).__name__,
                    e,
                )

        if not self._fallback_poll_enabled or self._fallback_poller is None:
            return
        if self._fallback_poller.auth_failed():
            # Auth-failed: SSE is stopped and the poller does not engage
            # (R3); a late edge from the stopped stream changes nothing.
            return

        if state == "connected":
            with self._fallback_lock:
                self._sse_ever_connected = True
                if self._fallback_engage_timer is not None:
                    self._fallback_engage_timer.cancel()
                    self._fallback_engage_timer = None
            self._fallback_poller.disengage("sse-recovered")
            return

        if state == "error":
            with self._fallback_lock:
                ever_connected = self._sse_ever_connected
                pending = self._fallback_engage_timer is not None
            if not ever_connected:
                self._fallback_poller.engage("initial-sse-failure")
                return
            if not pending and not self._fallback_poller.is_active():
                # Connected → disconnected edge. Give the SSE library 2x
                # poll-interval to reconnect on its own before engaging
                # the fallback poller (matches sdk-node).
                grace_seconds = (self._fallback_poll_interval_ms / 1000.0) * 2.0

                def _engage_after_grace() -> None:
                    with self._fallback_lock:
                        self._fallback_engage_timer = None
                    if self._fallback_poller is not None:
                        self._fallback_poller.engage("sse-disconnected-grace-elapsed")

                timer = threading.Timer(
                    self._requested_wait("engage", grace_seconds), _engage_after_grace
                )
                timer.daemon = True
                with self._fallback_lock:
                    self._fallback_engage_timer = timer
                timer.start()
            return
        # connecting / disconnected → no-op

    def refresh(self) -> bool:
        """Manually drive one parallel-failover hedge config-fetch cycle
        (qfg-7h5d.1.14). Mirrors sdk-go's ``Refresh``.

        Fires the primary first and, only if it is slow past ``hedge_delay_ms``
        OR errors fast, also fires the secondary in parallel. Returns ``True``
        once the FIRST leg's envelope has been installed (or ``False`` if every
        fired leg failed / 304'd with nothing newer). A late-but-newer leg keeps
        draining on a detached daemon thread (bounded by ``hedge_abort``) and
        heals the client forward after this call has already returned.

        This is NOT coalesced against a background fetch in flight — a manual
        refresh always actually fetches. Concurrent installs are safe: per-leg
        ETag isolation + the reject-older guard keep an equal/older payload a
        no-op and the install count from doubling.
        """
        self._ensure_rebuilt_after_fork()
        if self._transport is None:
            return False

        installed_first = threading.Event()
        result: Dict[str, bool] = {"installed": False}

        def _drive() -> None:
            transport = self._transport
            if transport is None:
                installed_first.set()
                return
            try:
                fired = 0
                for lr in transport.fetch_hedged():
                    fired += 1
                    if lr.error is not None:
                        continue
                    if lr.not_changed:
                        # 304 Not Modified: fetch succeeded, held config
                        # confirmed current — advance liveness (qfg-41nh.11).
                        self._record_successful_refresh()
                        continue
                    if lr.envelope is None:
                        continue
                    accepted = self._install_network_envelope(
                        lr.envelope, from_http=True, source_index=lr.source_index
                    )
                    if accepted:
                        self._fire_on_config_update()
                        if not result["installed"]:
                            result["installed"] = True
                            installed_first.set()
                    else:
                        # Guard-rejected 200 (equal-or-older): the fetch
                        # succeeded, only the install was a no-op — advance
                        # liveness (qfg-41nh.11).
                        self._record_successful_refresh()
                # Failover observability (qfg-41nh.18): a fired secondary leg
                # this cycle means the hedge fired (primary slow/errored).
                if fired > 1 and self._telemetry is not None:
                    self._telemetry.record_hedge_fired()
            finally:
                # Unblock the caller even if nothing installed (all legs failed /
                # 304'd) so refresh() always returns rather than hanging.
                installed_first.set()

        threading.Thread(target=_drive, daemon=True, name="quonfig-refresh").start()
        # Return as soon as the first leg installs (or every fired leg settles
        # with nothing new). Bounded by hedge_abort so a hung leg can't wedge the
        # caller past the per-leg deadline.
        installed_first.wait(timeout=self._config_fetch_hedge_abort_ms / 1000.0)
        return result["installed"]

    def update_if_staler_than(self, max_age_ms: int) -> bool:
        """Refresh the config in the background if it is older than
        ``max_age_ms`` — stale-while-revalidate. NON-BLOCKING (qfg-0xj3.2).

        Built for serverless hosts (AWS Lambda, Vercel) where the background
        SSE stream and fallback poller are frozen between invocations, so the
        held config can be arbitrarily stale at the top of a request. Call this
        first thing in a handler to bound staleness without paying a network
        round-trip on the request path. Mirrors sdk-node's
        ``updateIfStalerThan``.

        Behavior:

        * Fresh (``now - last_successful_refresh() <= max_age_ms``) — returns
          ``False`` having done nothing but take one lock and read the clock.
        * Stale, or never refreshed — fires ONE hedged refresh cycle on a
          daemon thread and returns ``True`` **immediately**. The caller never
          waits on the network.
        * Already refreshing — returns ``False``. Staleness-triggered
          refreshes are coalesced: at most one is ever in flight, so calling
          this per-request against a slow or down upstream cannot stack
          threads.
        * No transport (datadir mode), or the client is closed — ``False``.

        ``True`` means "a refresh was **triggered**", not "a refresh
        completed". The new envelope installs asynchronously, so the value the
        current request reads is usually still the previous one; the next
        request sees the fresher config.

        Lambda freeze semantics: the worker thread may not finish before the
        execution environment is frozen. It resumes and completes on the next
        thaw, and installing then is safe — every network install goes through
        the reject-older guard, so a late payload that is equal to or older
        than what the client now holds is dropped rather than regressing it.

        Exceptions raised by the refresh are caught and logged on the worker
        thread; they are never raised into the caller, which has typically
        already returned its response.
        """
        self._ensure_rebuilt_after_fork()
        if self._transport is None:
            return False
        if self._shutdown.is_set():
            return False

        with self._health_lock:
            last = self._last_successful_refresh
        if last is not None:
            age_ms = (datetime.datetime.now(datetime.timezone.utc) - last).total_seconds() * 1000.0
            if age_ms <= max_age_ms:
                return False

        with self._staleness_lock:
            if self._staleness_refresh_in_flight:
                return False
            self._staleness_refresh_in_flight = True

        def _refresh_in_background() -> None:
            try:
                self._fetch_and_install_hedged(initial=False)
            except Exception as e:  # noqa: BLE001 — never escape into the caller
                logger.warning(
                    "Quonfig: staleness-triggered refresh failed: %s: %s",
                    type(e).__name__,
                    e,
                )
            finally:
                with self._staleness_lock:
                    self._staleness_refresh_in_flight = False

        threading.Thread(
            target=_refresh_in_background, daemon=True, name="quonfig-stale-refresh"
        ).start()
        return True

    def fallback_poller_active(self) -> bool:
        """``True`` when the Layer 2 HTTP fallback poller is currently
        scheduled. Mirrors sdk-node's ``fallbackPollerActive()`` — used by
        the chaos harness; the documented public ``connection_state()``
        accessor below is the customer-facing surface.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        return self._fallback_poller is not None and self._fallback_poller.is_active()

    # ------------------------------------------------------------------
    # Failover + canonical-ordering observability (qfg-7h5d.1.8)
    #
    # Read by the failover/ordering chaos rigs and useful to customers who want
    # to introspect which leg served the held config and at what generation.
    # ------------------------------------------------------------------

    def is_ready(self) -> bool:
        """``True`` once at least one config envelope is installed, i.e. the
        client serves real config rather than code defaults. Wire a readiness
        probe to this under ``on_init_failure="wait"`` / ``"continue"``.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        return self._store.install_count() > 0

    def ready(self) -> bool:
        """Alias of :meth:`is_ready`, kept for 1.x callers."""
        return self.is_ready()

    def wait_for_ready(self, timeout_ms: Optional[int] = None) -> bool:
        """Block until a config is installed; ``True`` when ready, ``False``
        if ``timeout_ms`` passed (``None`` waits indefinitely) or the client
        was closed first. Unlike ``init()`` it never raises, and it is the
        explicit way to wait for a client kept after a caught
        ``QuonfigInitError`` to heal."""
        self._ensure_rebuilt_after_fork()
        deadline = None if timeout_ms is None else time.monotonic() + max(timeout_ms, 0) / 1000.0
        while not self.is_ready():
            if self._shutdown.is_set():
                return False
            slice_s = 0.25
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                slice_s = min(slice_s, remaining)
            self._ready.wait(slice_s)
        return True

    def resolved_from(self) -> str:
        """Which configured upstream leg produced the config the client is
        currently holding: ``"primary"`` (the first API URL), ``"secondary"``
        (any later URL reached via failover), or ``""`` before the first
        successful HTTP install. Reflects the HTTP config-fetch path only — SSE
        installs do not change it.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        if self._resolved_from_index < 0:
            return ""
        if self._resolved_from_index == 0:
            return "primary"
        return "secondary"

    def held_generation(self) -> int:
        """``Meta.generation`` of the currently-installed envelope (0 before the
        first install or in datadir mode).

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        return self._store.get_generation()

    def config_install_count(self) -> int:
        """Number of envelopes installed over the client's lifetime (every
        install path). The reject-older guard keeps this from advancing on a
        same-or-older payload.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        return self._store.install_count()

    def sse_failed_over_to_secondary(self) -> bool:
        """Whether the live SSE stream ever repointed to a non-primary leg.
        Always ``False`` by design — SSE is pinned to the primary stream and
        failover is an HTTP-only property — exposed so the chaos suite can
        assert that invariant (f05) and catch a regression that silently
        repoints the stream.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        return self._sse_stream_index > 0

    # ------------------------------------------------------------------
    # Customer-visible health primitives (qfg-47c2.15)
    #
    # WARNING: do NOT wire either of these into a Kubernetes liveness
    # probe. They are diagnostic, not pass/fail. A liveness probe based on
    # SDK freshness amplifies transient network blips into restart
    # cascades. See README.
    #
    # Diagnostics never trigger the post-fork rebuild (cross-SDK ruling on
    # epic qfg-lv4n; sdk-ruby behaves the same). A health probe, a metrics
    # scrape or a log line must not start threads and fire a config fetch
    # from a forked child that has not evaluated anything yet. Until its
    # first content read such a child answers the pre-start state:
    # ``initializing`` / not ready / generation 0 / no liveness stamp.
    # ------------------------------------------------------------------

    def last_successful_refresh(self) -> Optional[datetime.datetime]:
        """Wall-clock time of the most recent successful refresh — the last
        moment the SDK confirmed its config source reachable and its held
        config current. This is a LIVENESS signal, not an install counter
        (qfg-41nh.11).

        Advanced by any envelope install (datadir load, initial HTTP fetch, SSE
        event, fallback poll — via the shared ``_fire_on_config_update`` hook)
        AND by an HTTP config fetch that completed successfully without
        installing — a 304 Not Modified, or a 200 the reject-older guard dropped
        as equal-or-older — and by a received-and-processed SSE message that was
        a guard no-op. Transport errors never advance it. Returns ``None``
        before the first successful refresh.

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        with self._health_lock:
            return self._last_successful_refresh

    def connection_state(self) -> str:
        """One of ``connected`` | ``disconnected`` | ``falling_back`` |
        ``initializing``.

        - ``falling_back``: Layer 2 HTTP fallback poller is active. Wins
          over the SSE state — even if SSE briefly reports `connected`
          before the poller disengages, an active poller is the truthful
          signal.
        - ``connected``: latest SSE state is ``connected``, or (datadir
          mode / pre-SSE) we have an installed envelope.
        - ``disconnected``: SSE reported ``error`` / ``disconnected`` and
          the fallback poller hasn't engaged yet (grace window).
        - ``initializing``: no SSE state has been observed AND no envelope
          has been installed — the SDK hasn't reached a known good state.

        With ``enable_sse=False`` there is no stream to be connected to and no
        SSE state will ever be observed, so the enum is derived from the
        liveness stamp alone — exactly like datadir mode: ``connected`` once a
        refresh has succeeded, ``initializing`` before that. An engaged poller
        is NOT reported as ``falling_back`` in that mode: ``falling_back``
        means "degraded — SSE died and Layer 2 caught the client", whereas
        poll-as-primary is the configured design and is not degraded
        (qfg-0xj3.1).

        Diagnostic-only: it never triggers the post-fork rebuild (qfg-lv4n).
        """
        poller = self._fallback_poller
        if poller is not None and poller.auth_failed():
            # Auth-failure rule R6: disconnected while auth-failed, never
            # falling_back, in every mode.
            return "disconnected"
        if not self._enable_sse:
            with self._health_lock:
                last_refresh = self._last_successful_refresh
            return "connected" if last_refresh is not None else "initializing"
        if self._fallback_poller is not None and self._fallback_poller.is_active():
            return "falling_back"
        with self._health_lock:
            last = self._last_sse_state
            last_refresh = self._last_successful_refresh
        if last == "connected":
            return "connected"
        if last in ("error", "disconnected"):
            return "disconnected"
        # No SSE state yet. With a stream configured, an HTTP install alone is
        # not "connected": that waits for the stream's first valid frame
        # (supervisor contract Rule, qfg-goi1.10.44).
        if last_refresh is not None and self._transport is None:
            # Datadir mode: no stream, an installed envelope is the good state.
            return "connected"
        return "initializing"

    def flush(self) -> None:
        """Synchronously drain and deliver all pending telemetry (qfg-0xj3.3).

        Evaluation summaries, context shapes, example contexts and failover
        counters are batched in memory and POSTed by a periodic background timer.
        On a serverless host (AWS Lambda, Vercel) that timer does not fire
        while the execution environment is frozen, so telemetry recorded during
        a request can sit in the collectors until the container is recycled —
        and is then lost. Call this before returning a response:

            value = client.get_string("my.flag")
            client.flush()
            return value

        A no-op when telemetry is disabled (no SDK key, or all collectors off).
        Never raises, because a telemetry outage must not break the caller's
        request path: a failed POST is kept and resent by a later tick
        (qfg-y8je.7). If a POST is in flight it waits for it first (bounded by
        the request timeout); after a failure it respects the 30s resend floor
        and ``Retry-After``, so it may send nothing. Mirrors sdk-node's
        ``flush()``. ``close()`` already sends the live window, so this is only
        needed when the process outlives the request.
        """
        self._ensure_rebuilt_after_fork()
        if self._telemetry is None:
            return
        try:
            self._telemetry.flush()
        except Exception as e:  # noqa: BLE001 — telemetry never breaks the caller
            logger.warning("Quonfig: telemetry flush failed: %s: %s", type(e).__name__, e)

    def close(self) -> None:
        # Deliberately does NOT call ``_ensure_rebuilt_after_fork``: closing a
        # client in a forked child that never used the SDK must return promptly
        # and must not stand a client up just to tear it down. Clearing the
        # flag also keeps a later read from resurrecting a closed client.
        #
        # It DOES take ``_fork_lock``, though, so it cannot interleave with a
        # first-use rebuild running on another thread: without it, a reporter
        # or poller the rebuild created a moment after the teardown walked past
        # it is started and never stopped — a live thread on a closed client
        # (qfg-lv4n.2). ``_rebuild_in_child`` re-checks ``_shutdown`` at the end
        # for the other ordering.
        with self._fork_lock:
            # Captured BEFORE the flag is cleared: it is the only thing that
            # distinguishes "closed in a forked child before its first use"
            # from "closed on a live client whose init is still running".
            was_pending_rebuild = self._needs_rebuild_after_fork
            self._needs_rebuild_after_fork = False
            if was_pending_rebuild and not self._initialized.is_set():
                # FORKED-CHILD PATH ONLY (qfg-b8kw). Closed before it was ever
                # initialized in a child, the uninitialized ``Event`` is the
                # fresh one the at-fork handler installed, and clearing the
                # rebuild flag above means nothing will ever set it. Latch it
                # now so the client reads as initialized (it answers from what
                # it holds: defaults, for an empty store).
                #
                # A never-forked client is left alone: an ``init()`` blocked on
                # its in-flight fetch is woken below and finishes itself
                # (qfg-9p4i.8).
                self._finish_init()
            self._shutdown.set()
            # Stop the init retry loop and wake an init() blocked on it.
            self._init_loop_stop.set()
            self._init_wake.set()
            # Close the live SSE response so the stream's blocked read returns
            # now, not at the next heartbeat / read timeout (qfg-goi1.2.13).
            if self._sse is not None:
                try:
                    self._sse.stop()
                except Exception:
                    pass
            # Cancel any pending fallback engage timer so the daemon doesn't fire
            # after close().
            with self._fallback_lock:
                if self._fallback_engage_timer is not None:
                    self._fallback_engage_timer.cancel()
                    self._fallback_engage_timer = None
            if self._fallback_poller is not None:
                try:
                    self._fallback_poller.disengage("client-close")
                except Exception:
                    pass
            if self._datadir_watcher is not None:
                try:
                    self._datadir_watcher.close()
                except Exception:
                    pass
                self._datadir_watcher = None
            if self._telemetry is not None:
                try:
                    # One final POST of the live window, 5s deadline; the
                    # retained queue is not drained (P8, qfg-y8je.7).
                    self._telemetry.close()
                except Exception:
                    pass
            if self._transport is not None:
                try:
                    self._transport.close()
                except Exception:
                    pass

    def __enter__(self) -> "Quonfig":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
