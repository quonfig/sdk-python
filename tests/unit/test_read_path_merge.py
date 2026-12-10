"""The evaluation-path context merge (qfg-hcu43.7) gives the same result as
``merge_contexts``: later layer wins per namespace and replaces the whole
earlier context of that name, order global -> scoped -> per-call, a
non-mapping namespace is skipped, namespace order is first appearance. Each
namespace is still copied."""

from __future__ import annotations

import itertools
import types

from quonfig import Quonfig
from quonfig.context import merge_contexts, merge_contexts_for_read

LAYERS = [
    None,
    {},
    {"user": {"key": "g", "plan": "free"}, "app": {"key": "api"}},
    {"user": {"key": "s"}},
    {"user": None, "team": {"key": "t"}},
    {"app": types.MappingProxyType({"key": "proxy"}), "user": "not-a-mapping"},
    {"device": {"os": "mac"}, "user": {"plan": "pro"}},
]


def test_same_result_and_order_as_merge_contexts() -> None:
    for a, b, c in itertools.product(LAYERS, repeat=3):
        want = merge_contexts(*[p for p in (a, b, c) if p])
        got = merge_contexts_for_read(a, b, c)
        assert got == want
        assert list(got) == list(want)
        assert all(type(v) is dict for v in got.values())


def test_namespaces_are_copied_not_shared() -> None:
    # The read works from a snapshot of the caller's dicts, as merge_contexts
    # gives; a caller changing its dict on another thread mid-read must not
    # reach the evaluator or the telemetry collectors.
    user = {"key": "u"}
    merged = merge_contexts_for_read({"user": user})
    assert merged["user"] == user
    assert merged["user"] is not user


def test_per_call_named_context_replaces_global_one_through_client(tmp_path) -> None:
    (tmp_path / "configs").mkdir()
    client = Quonfig(
        datadir=str(tmp_path),
        environment="development",
        enable_quonfig_user_context=False,
        global_context={"user": {"key": "g", "plan": "free"}},
    )
    merged = client._effective_contexts({"user": {"key": "p"}})
    assert merged == {"user": {"key": "p"}}
    with client.scoped_context({"user": {"key": "s"}, "team": {"key": "t"}}):
        merged = client._effective_contexts(None)
        assert merged == {"user": {"key": "s"}, "team": {"key": "t"}}
        merged = client._effective_contexts({"team": {"key": "p"}})
        assert merged == {"user": {"key": "s"}, "team": {"key": "p"}}
    client.close()
