"""The compiled evaluation path (qfg-hcu43.7) agrees with the uncompiled one.

Per-install data (split property paths, one-of sets, compiled regexes,
decoded weighted variants, the has-targeting-rules flag) is cached on the
decoded objects. These tests check the compiled criterion match against the
original ``_criterion_matches`` over a grid of operators and values, that an
invalid regex still evaluates to false without failing install, and that
``raw_config()`` objects keep their dataclass fields.
"""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from quonfig._compiled import CompiledCriterion, compile_config, compiled_rule
from quonfig.evaluator import Evaluator
from quonfig.reason import has_targeting_rules
from quonfig.types import ConfigEnvelope, ConfigResponse, Criterion, Meta, Rule, Value
from tests.conftest import make_bool_value, make_config, make_store_with_configs

OPERATORS = [
    "ALWAYS_TRUE",
    "NOT_SET",
    "PROP_IS_ONE_OF",
    "LOOKUP_KEY_IN",
    "PROP_IS_NOT_ONE_OF",
    "LOOKUP_KEY_NOT_IN",
    "PROP_ENDS_WITH_ONE_OF",
    "PROP_DOES_NOT_END_WITH_ONE_OF",
    "PROP_STARTS_WITH_ONE_OF",
    "PROP_DOES_NOT_START_WITH_ONE_OF",
    "PROP_CONTAINS_ONE_OF",
    "PROP_DOES_NOT_CONTAIN_ONE_OF",
    "PROP_MATCHES",
    "PROP_DOES_NOT_MATCH",
    "PROP_LESS_THAN",
    "PROP_GREATER_THAN",
    "PROP_LESS_THAN_OR_EQUAL",
    "PROP_GREATER_THAN_OR_EQUAL",
    "IN_INT_RANGE",
    "PROP_SEMVER_LESS_THAN",
    "PROP_SEMVER_EQUAL",
    "PROP_SEMVER_GREATER_THAN",
    "PROP_BEFORE",
    "PROP_AFTER",
    "HIERARCHICAL_MATCH",
    "IS_PRESENT",
    "IS_NOT_PRESENT",
    "NO_SUCH_OPERATOR",
]

CRITERION_VALUES = [
    None,
    "a",
    "1.0.0",
    "^a.*$",
    "[unclosed",
    3,
    2.5,
    True,
    ["a", "b", 1, 1.0, True],
    [],
    {"start": 1, "end": 10},
    "2026-01-01T00:00:00Z",
]

PROP_VALUES = [None, "a", "abc", "1.0.0", 1, 1.0, 5, 2.5, False, True, ["a", "z"], [], {"x": 1}]

PROPERTY_NAMES = ["user.name", "name", "", None, "user.a.b", "quonfig.current-time"]


def _criterion(operator, property_name, value):
    vtm = Value(type="string", value=value) if value is not None else None
    return Criterion(operator=operator, property_name=property_name, value_to_match=vtm)


@pytest.mark.parametrize("operator", OPERATORS)
def test_compiled_criterion_agrees_with_uncompiled(operator: str) -> None:
    store = make_store_with_configs([])
    ev = Evaluator(store, "Production")
    for prop_name, cv, pv in itertools.product(PROPERTY_NAMES, CRITERION_VALUES, PROP_VALUES):
        crit = _criterion(operator, prop_name, cv)
        contexts = {"": {"name": pv}, "user": {"name": pv, "a.b": pv}}
        if prop_name == "quonfig.current-time" and operator not in (
            "IS_PRESENT",
            "IS_NOT_PRESENT",
            "ALWAYS_TRUE",
        ):
            continue  # the clock moves between the two calls
        want = ev._criterion_matches(crit, contexts)
        got = ev._compiled_matches(CompiledCriterion(crit), contexts, (), None)
        assert got == want, (operator, prop_name, cv, pv)


def test_invalid_regex_installs_and_evaluates_false() -> None:
    for operator in ("PROP_MATCHES", "PROP_DOES_NOT_MATCH"):
        rule = Rule(
            criteria=[_criterion(operator, "user.name", "[unclosed")], value=make_bool_value(True)
        )
        cfg = make_config("f", [rule, Rule(criteria=[], value=make_bool_value(False))])
        store = make_store_with_configs([cfg])  # install must not raise
        result = Evaluator(store, "test").evaluate("f", {"user": {"name": "x"}})
        assert result.row_index == 1, operator


def test_raw_config_fields_unchanged_by_compile() -> None:
    rule = Rule(criteria=[_criterion("PROP_IS_ONE_OF", "user.key", ["a"])], value=None)
    cfg = make_config("f", [rule])
    before = dataclasses.asdict(cfg)
    names = [f.name for f in dataclasses.fields(ConfigResponse)]
    compile_config(cfg)
    compiled_rule(rule)
    assert dataclasses.asdict(cfg) == before
    assert [f.name for f in dataclasses.fields(ConfigResponse)] == names
    assert cfg == ConfigResponse(**{n: getattr(cfg, n) for n in names})


def test_has_targeting_rules_cached_matches_definition() -> None:
    static = make_config("s", [Rule(criteria=[_criterion("ALWAYS_TRUE", None, None)], value=None)])
    targeted = make_config(
        "t", [Rule(criteria=[_criterion("PROP_IS_ONE_OF", "user.key", ["a"])], value=None)]
    )
    env_targeted = make_config(
        "e",
        [Rule(criteria=[], value=None)],
        environment_id="Production",
        environment_rules=[Rule(criteria=[_criterion("IS_PRESENT", "user.key", None)], value=None)],
    )
    assert has_targeting_rules(static) is False
    assert has_targeting_rules(targeted) is True
    assert has_targeting_rules(env_targeted) is True
    # Second call answers from the cache with the same result.
    assert has_targeting_rules(static) is False
    assert has_targeting_rules(targeted) is True


def test_store_update_compiles_rules() -> None:
    rule = Rule(criteria=[_criterion("PROP_IS_ONE_OF", "user.key", ["a"])], value=None)
    cfg = make_config("f", [rule])
    store_env = ConfigEnvelope(configs=[cfg], meta=Meta(version="v", environment="e"))
    from quonfig.store import ConfigStore

    ConfigStore().update(store_env)
    assert "_quonfig_compiled" in rule.__dict__
    assert "_quonfig_has_targeting" in cfg.__dict__
