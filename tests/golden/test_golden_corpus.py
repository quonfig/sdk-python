"""Golden evaluation corpus replay (integration-test-data corpus/golden-v1).

The safety net for evaluation-path performance work (bead qfg-hcu43.7, plan
project/plans/sdk-eval-performance.md). Every one of the corpus's 20,000 cases
is replayed through this SDK's PUBLIC client, exactly as
``corpus/golden-v1/README.md`` ("Running a case") specifies:

* datadir mode, environment ``production``, no default on any read;
* telemetry at its default settings: the dummy SDK key
  ``123-production-golden-SDK`` and ``telemetry_url`` pointing at a local sink
  that answers 200 to everything. The SDK's own sender runs, and the sink must
  receive at least one POST or the test fails;
* dev-context injection off, every other ``QUONFIG_*`` variable cleared;
* context tiers passed separately, never pre-merged: ``global`` is the
  client's ``global_context``, ``block`` is ``client.with_context(block)``,
  ``local`` is the per-call ``contexts=`` argument (or a second
  ``with_context`` on the bound client, which takes no per-call contexts).

Two checks come out of one replay:

1. **Own pin (the gate).** The canonical output stream (one line per case: the
   case id, then the canonical JSON of each read, tab separated) must hash to
   ``GOLDEN_V1_OWN_PIN``. That hash was produced on unmodified sdk-python
   3.2.0 (main 75e40b3), before any performance change. A change that alters
   any output of any read fails here. A read whose case has
   ``expected_one_of`` (a random weighted value) is written as the literal
   ``one_of`` once its output is checked to be a member of the set, so the
   hash does not depend on the random draw.
2. **Reference comparison (report only).** Every read is also compared with
   the corpus's expected output (sdk-go v2.2.1's answer). Differences are
   written to a report grouped by shape and never fail the test. Nothing is
   skipped or special-cased. Differences are triaged on bead qfg-gqdob, not
   here.

Environment variables (none needed in CI):

* ``GOLDEN_DUMP=<path>``: also write the full canonical output stream there,
  for diffing two runs or two SDKs.
* ``GOLDEN_REPORT=<path>``: where the reference report goes (default
  ``tests/golden/out/golden-v1-reference-report.md``, gitignored).
* ``INTEGRATION_TEST_DATA_DIR=<path>``: an integration-test-data checkout to
  use instead of the sibling directory the generated integration tests use.

The corpus is located the same way the generated tests in
``tests/integration`` find integration-test-data: a sibling checkout at
``../integration-test-data``. If it is missing, the test FAILS (it never
skips), so CI cannot go green without running it.
"""

from __future__ import annotations

import collections
import decimal
import gzip
import hashlib
import json
import math
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Tuple

import pytest

from quonfig import (
    Quonfig,
    QuonfigDecryptionError,
    QuonfigEnvVarCoerceError,
    QuonfigEnvVarNotSetError,
    QuonfigKeyNotFoundError,
    QuonfigTypeMismatchError,
)

# SHA-256 of the canonical output stream, produced on unmodified sdk-python
# 3.2.0 (main 75e40b3) against integration-test-data v2026.12.09. Only change
# it for a deliberate, reviewed behaviour change: a performance change must
# leave it as it is.
GOLDEN_V1_OWN_PIN = "a865faa423406695ff1f62cb594b97047ba1f2779989a02a28483b3bf9cf8224"

HERE = os.path.dirname(os.path.abspath(__file__))
ITD_DIR = os.environ.get("INTEGRATION_TEST_DATA_DIR") or os.path.join(
    os.path.dirname(__file__), "../../../integration-test-data"
)
CORPUS_DIR = os.path.join(ITD_DIR, "corpus", "golden-v1")
CASES_FILE = os.path.join(CORPUS_DIR, "cases.jsonl.gz")
DEFAULT_REPORT = os.path.join(HERE, "out", "golden-v1-reference-report.md")

SDK_KEY = "123-production-golden-SDK"
MAX_EXACT_INT = 1 << 53

# ---------------------------------------------------------------------------
# Canonical output (corpus README, "Canonical output")
# ---------------------------------------------------------------------------


def canonical_double(f: float) -> str:
    """ECMAScript Number::toString layout of the shortest round-trip digits,
    with ``.0`` appended when that form has neither ``.`` nor ``e``."""
    if math.isnan(f) or math.isinf(f):
        raise ValueError(f"non-finite double {f!r} has no canonical form")
    if f == 0:
        return "-0.0" if math.copysign(1.0, f) < 0 else "0.0"
    sign = "-" if f < 0 else ""
    # repr() is the shortest round-trip form; Decimal gives its digits.
    t = decimal.Decimal(repr(abs(f))).as_tuple()
    digits = "".join(str(d) for d in t.digits).rstrip("0") or "0"
    exp = int(t.exponent) + (len(t.digits) - len(digits))
    k = len(digits)
    n = exp + k  # value = 0.digits x 10^n
    if k <= n <= 21:
        s = digits + "0" * (n - k) + ".0"
    elif 0 < n <= 21:
        s = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        s = "0." + "0" * (-n) + digits
    else:
        s = digits[0]
        if k > 1:
            s += "." + digits[1:]
        e = n - 1
        s += ("e+" if e >= 0 else "e-") + str(abs(e))
    return sign + s


def json_string(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def canonical_json_value(v: Any) -> str:
    """Sorted keys, no whitespace, whole numbers within +/-2^53 as integers,
    every other number as a canonical double."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return json_string(v)
    if isinstance(v, int):
        if -MAX_EXACT_INT < v < MAX_EXACT_INT:
            return str(v)
        return canonical_json_value(float(v))
    if isinstance(v, float):
        if math.isfinite(v) and v == math.trunc(v) and abs(v) <= MAX_EXACT_INT:
            return str(int(v))
        return canonical_double(v)
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(canonical_json_value(x) for x in v) + "]"
    if isinstance(v, dict):
        parts = [json_string(k) + ":" + canonical_json_value(v[k]) for k in sorted(v)]
        return "{" + ",".join(parts) + "}"
    raise TypeError(f"json value of Python type {type(v).__name__} has no canonical form")


def _typed_value(read_type: str, v: Any) -> str:
    """Canonical ``value`` for a typed read. Renders the Python type the getter
    returned, so a change in the returned type changes the stream too."""
    if read_type == "JSON":
        return canonical_json_value(v)
    if read_type == "DURATION" and isinstance(v, float) and not isinstance(v, bool):
        ms = round(v * 1000)
        if ms / 1000 == v:
            return str(ms)
        return canonical_double(v * 1000)  # not a whole number of ms: kept visible
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return canonical_json_value(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return canonical_double(v)
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_typed_value("STRING", x) for x in v) + "]"
    return canonical_json_value(v)


def _error_class(e: BaseException) -> str:
    # Most specific public exception class first: QuonfigEnvVarCoerceError
    # subclasses QuonfigKeyNotFoundError.
    if isinstance(e, QuonfigTypeMismatchError):
        return "type_mismatch"
    if isinstance(e, QuonfigEnvVarCoerceError):
        return "unable_to_coerce_env_var"
    if isinstance(e, QuonfigEnvVarNotSetError):
        return "missing_env_var"
    if isinstance(e, QuonfigDecryptionError):
        return "unable_to_decrypt"
    if isinstance(e, QuonfigKeyNotFoundError):
        return "missing_default"
    # Outside the corpus vocabulary: recorded, never hidden.
    return "other:" + type(e).__name__


_GETTERS: Dict[str, str] = {
    "STRING": "get_string",
    "INT": "get_int",
    "BOOLEAN": "get_bool",
    "DOUBLE": "get_float",
    "STRING_LIST": "get_string_list",
    "DURATION": "get_duration",
    "JSON": "get_json",
}


def read_label(read: Dict[str, Any]) -> str:
    if read["function"] == "enabled":
        return "enabled"
    return "get " + read["type"]


def do_read(call: Callable[..., Any], read: Dict[str, Any]) -> str:
    """One read through ``call(method_name)`` -> canonical output string."""
    if read["function"] == "enabled":
        return '{"value":' + ("true" if call("is_feature_enabled") is True else "false") + "}"
    try:
        v = call(_GETTERS[read["type"]])
    except Exception as e:  # noqa: BLE001 - every failure is part of the output
        return '{"found":false,"error":' + json_string(_error_class(e)) + "}"
    if v is None:
        # on_no_default="error" should raise instead; recorded if it does not.
        return '{"found":false,"error":"none_without_error"}'
    return '{"found":true,"value":' + _typed_value(read["type"], v) + "}"


# ---------------------------------------------------------------------------
# Comparison with the expected output (report only)
# ---------------------------------------------------------------------------


def same_json(a: Any, b: Any) -> bool:
    """Structural equality: numbers by value (int vs float irrelevant), bools
    never equal to numbers, objects by key set, arrays in order."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b) if (isinstance(a, float) or isinstance(b, float)) else a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same_json(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def outcome_class(out: Dict[str, Any]) -> str:
    if "found" not in out:
        return "value " + ("true" if out.get("value") else "false")
    return "found" if out["found"] else str(out.get("error"))


# ---------------------------------------------------------------------------
# Telemetry sink
# ---------------------------------------------------------------------------


class _Sink:
    def __init__(self) -> None:
        self.posts = 0
        self._lock = threading.Lock()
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
                with sink._lock:
                    sink.posts += 1
                self._answer()

            def do_GET(self) -> None:  # noqa: N802
                self._answer()

            def do_PUT(self) -> None:  # noqa: N802
                self._answer()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def load_corpus() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    with gzip.open(CASES_FILE, "rt", encoding="utf-8") as f:
        header = json.loads(f.readline())
        cases = [json.loads(line) for line in f if line.strip()]
    return header, cases


class ReplayResult:
    def __init__(self) -> None:
        self.lines: List[str] = []
        # shape -> list of (case id, sdk output, expected)
        self.diffs: Dict[str, List[Tuple[str, str, str]]] = collections.OrderedDict()
        self.reads = 0
        self.differing_reads = 0
        self.sink_posts = 0

    @property
    def stream(self) -> str:
        return "".join(self.lines)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.stream.encode("utf-8")).hexdigest()


def replay(header: Dict[str, Any], cases: List[Dict[str, Any]]) -> ReplayResult:
    """Replay every case. The caller sets the process environment."""
    workspace = os.path.join(CORPUS_DIR, header["workspace"])
    environment = header["environment"]
    reads = header["reads"]
    sink = _Sink()
    clients: Dict[str, Quonfig] = {}
    result = ReplayResult()

    def client_for(contexts: Dict[str, Any]) -> Quonfig:
        has_global = "global" in contexts
        pool_key = json.dumps(contexts["global"], sort_keys=True) if has_global else "<absent>"
        if pool_key not in clients:
            kwargs: Dict[str, Any] = {
                "sdk_key": SDK_KEY,
                "datadir": workspace,
                "environment": environment,
                "telemetry_url": sink.url,
                "on_no_default": "error",
                "enable_quonfig_user_context": False,
            }
            if has_global:
                kwargs["global_context"] = contexts["global"]
            clients[pool_key] = Quonfig(**kwargs).init()
        return clients[pool_key]

    try:
        for case in cases:
            key = case["key"]
            contexts = case["contexts"]
            client = client_for(contexts)
            call: Callable[[str], Any]
            if "block" in contexts:
                bound = client.with_context(contexts["block"])
                if "local" in contexts:
                    bound = bound.with_context(contexts["local"])
                target = bound

                def call(method: str, target: Any = target) -> Any:
                    return getattr(target, method)(key)

            elif "local" in contexts:
                local = contexts["local"]

                def call(method: str, local: Any = local) -> Any:
                    return getattr(client, method)(key, contexts=local)

            else:

                def call(method: str) -> Any:
                    return getattr(client, method)(key)

            outs: List[str] = []
            for header_read, case_read in zip(reads, case["reads"]):
                assert read_label(header_read) == read_label(case_read), case["id"]
                out = do_read(call, case_read)
                parsed = json.loads(out)
                result.reads += 1
                if "expected_one_of" in case_read:
                    allowed = case_read["expected_one_of"]
                    if any(same_json(parsed, a) for a in allowed):
                        outs.append("one_of")
                        continue
                    outs.append('{"not_one_of":' + out + "}")
                    expected_text = "one of " + json.dumps(allowed, separators=(",", ":"))
                    shape = f"{read_label(case_read)}: expected one_of, got {outcome_class(parsed)}"
                else:
                    outs.append(out)
                    expected = case_read["expected"]
                    if same_json(parsed, expected):
                        continue
                    expected_text = json.dumps(expected, separators=(",", ":"))
                    exp_cls, got_cls = outcome_class(expected), outcome_class(parsed)
                    if exp_cls == got_cls:
                        shape = f"{read_label(case_read)}: {exp_cls}, different value"
                    else:
                        shape = f"{read_label(case_read)}: expected {exp_cls}, got {got_cls}"
                result.differing_reads += 1
                result.diffs.setdefault(shape, []).append((case["id"], out, expected_text))
            result.lines.append(case["id"] + "\t" + "\t".join(outs) + "\n")
    finally:
        for c in clients.values():
            c.close()  # flushes the live telemetry window
        result.sink_posts = sink.posts
        sink.close()
    return result


def write_report(path: str, result: ReplayResult, header: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("# sdk-python vs golden-v1 reference\n\n")
        f.write(
            f"Oracle: {header['oracle']}. Reads: {result.reads}. "
            f"Differing reads: {result.differing_reads}. Own stream SHA-256: {result.sha256}.\n\n"
        )
        if not result.diffs:
            f.write("No differences.\n")
        for shape, rows in sorted(result.diffs.items(), key=lambda kv: -len(kv[1])):
            f.write(f"## {shape} ({len(rows)} reads)\n\n")
            for case_id, out, expected in rows:
                f.write(f"- {case_id}: sdk-python {out}; expected {expected}\n")
            f.write("\n")


@pytest.fixture
def corpus_env(monkeypatch: pytest.MonkeyPatch) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if not os.path.isfile(CASES_FILE):
        pytest.fail(
            f"golden corpus not found at {CASES_FILE}. Check out integration-test-data "
            "(v2026.12.09 or later) as a sibling of sdk-python, or set "
            "INTEGRATION_TEST_DATA_DIR. This test never skips."
        )
    header, cases = load_corpus()
    assert header["corpus"] == "golden-v1" and header["format"] == 1
    assert len(cases) == header["cases"]
    for name in list(os.environ):
        if name.startswith("QUONFIG_"):
            monkeypatch.delenv(name)
    for name, value in header["env_vars"].items():
        monkeypatch.setenv(name, value)
    for name in header["unset_env_vars"]:
        monkeypatch.delenv(name, raising=False)
    return header, cases


def test_golden_v1_replay(corpus_env: Tuple[Dict[str, Any], List[Dict[str, Any]]]) -> None:
    header, cases = corpus_env
    result = replay(header, cases)

    dump = os.environ.get("GOLDEN_DUMP")
    if dump:
        with open(dump, "w", encoding="utf-8") as f:
            f.write(result.stream)
    report = os.environ.get("GOLDEN_REPORT") or DEFAULT_REPORT
    write_report(report, result, header)
    print(
        f"\ngolden-v1: {result.reads} reads, {result.differing_reads} differ from the "
        f"reference ({len(result.diffs)} shapes; report: {report}); "
        f"sink POSTs: {result.sink_posts}; sha256: {result.sha256}"
    )

    assert len(result.lines) == header["cases"]
    assert result.sink_posts >= 1, "telemetry sink received no POST: replay ran with telemetry off"
    assert result.sha256 == GOLDEN_V1_OWN_PIN, (
        f"golden-v1 output stream changed: got {result.sha256}, pinned {GOLDEN_V1_OWN_PIN}. "
        "Re-run with GOLDEN_DUMP=<file> on both revisions and diff the dumps."
    )
