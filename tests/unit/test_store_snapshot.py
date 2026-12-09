"""Lock-free store reads (qfg-hcu43.7): an install swaps one
(configs, meta.environment) snapshot, so a reader always sees a config and an
environment id from the same install, without taking the store lock."""

from __future__ import annotations

from quonfig.store import ConfigStore
from quonfig.types import ConfigEnvelope, Meta
from tests.conftest import make_always_true_rule, make_bool_value, make_config


def _envelope(env: str, key: str) -> ConfigEnvelope:
    cfg = make_config(key, [make_always_true_rule(make_bool_value(True))])
    return ConfigEnvelope(configs=[cfg], meta=Meta(version=env, environment=env))


def test_snapshot_pairs_configs_with_environment() -> None:
    store = ConfigStore()
    assert store.snapshot() == ({}, "")
    store.update(_envelope("staging", "a"))
    configs, env = store.snapshot()
    assert env == "staging" and set(configs) == {"a"}
    store.update(_envelope("production", "b"))
    configs, env = store.snapshot()
    assert env == "production" and set(configs) == {"b"}
    assert store.get("b") is configs["b"] and store.get("a") is None
    assert store.get_meta_environment() == "production"


def test_reads_do_not_take_the_store_lock() -> None:
    store = ConfigStore()
    store.update(_envelope("production", "a"))
    with store._lock:  # a reader on another thread would not block either
        assert store.get("a") is not None
        assert store.get_meta_environment() == "production"
