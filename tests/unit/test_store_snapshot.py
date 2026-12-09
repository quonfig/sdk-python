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
    # The store lock is an RLock, so it is held on ANOTHER thread here: holding
    # it on the reading thread would let a locked read re-enter and pass.
    import threading

    store = ConfigStore()
    store.update(_envelope("production", "a"))
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with store._lock:
            held.set()
            release.wait(5)

    results: list = []

    def reader() -> None:
        results.append(store.get("a") is not None)
        results.append(store.snapshot()[1])
        results.append(store.get_meta_environment())

    t_hold = threading.Thread(target=holder, daemon=True)
    t_hold.start()
    assert held.wait(5)
    t_read = threading.Thread(target=reader, daemon=True)
    t_read.start()
    t_read.join(1)
    blocked = t_read.is_alive()
    release.set()
    t_hold.join(5)
    t_read.join(5)
    assert not blocked, "a store read waited for the store lock"
    assert results == [True, "production", "production"]


def test_evaluator_env_is_meta_environment_not_constructor_pin() -> None:
    """Unchanged by qfg-hcu43.7: the evaluator selects environment rules by
    the installed ``meta.environment`` (qfg-pinh), the same value
    ``_effective_environment_id()`` returns; the constructor pin is ignored."""
    from quonfig.evaluator import Evaluator
    from tests.conftest import make_string_value

    cfg = make_config(
        "k",
        [make_always_true_rule(make_string_value("default"))],
        environment_id="staging",
        environment_rules=[make_always_true_rule(make_string_value("staging-rule"))],
    )
    store = ConfigStore()
    store.update(ConfigEnvelope(configs=[cfg], meta=Meta(version="v", environment="staging")))
    for pin in ("", "Production", "staging"):
        ev = Evaluator(store, pin)
        assert ev._effective_environment_id() == "staging"
        result = ev.evaluate("k", {})
        assert result.reason == "RULE_MATCH" and result.value.value == "staging-rule", pin
    store.update(ConfigEnvelope(configs=[cfg], meta=Meta(version="v2", environment="Production")))
    result = Evaluator(store, "staging").evaluate("k", {})
    assert result.reason == "DEFAULT" and result.value.value == "default"
