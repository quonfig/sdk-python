"""Per-install derived data for the evaluation path (qfg-hcu43.7).

Everything here is derived from a decoded config and never changes until the
next install, so it is computed once per rule / value instead of on every
evaluation: the dotted property path split, the canonical-string set behind
PROP_IS_ONE_OF, the compiled regex behind PROP_MATCHES, a weighted value's
variants decoded to ``Value`` objects, and whether a config has targeting
rules.

The derived data is cached on the decoded objects themselves as a private
instance attribute (``__dict__`` entry, never a dataclass field), so
``raw_config()`` still returns a ``ConfigResponse`` whose fields and field
types are unchanged. ``ConfigStore.update`` fills the caches when an envelope
installs; an object that was built some other way (tests, tooling) gets its
cache on first use. Building a cache never raises: anything unexpected falls
back to the generic, uncompiled operator path, which behaves exactly as before.

Behaviour is the same as the uncompiled path in ``context.get_context_value``,
``operators.evaluate_operator`` and ``reason.has_targeting_rules``; the golden
corpus own pin (tests/golden) holds that.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple

from .context import _MAGIC_TIME_PROPS
from .operators import OPERATOR_DISPATCH, _canonical_str, _ensure_list
from .types import Value

if TYPE_CHECKING:
    from .types import ConfigResponse, Criterion, Rule

_RULE_ATTR = "_quonfig_compiled"
_WEIGHTED_ATTR = "_quonfig_weighted"
_TARGETING_ATTR = "_quonfig_has_targeting"

# Criterion kinds. GENERIC goes through the operator dispatch table exactly as
# the uncompiled evaluator did.
K_ALWAYS_TRUE = 0
K_IS_PRESENT = 1
K_IS_NOT_PRESENT = 2
K_ONE_OF = 3
K_NOT_ONE_OF = 4
K_MATCHES = 5
K_NOT_MATCHES = 6
K_IN_SEG = 7
K_NOT_IN_SEG = 8
K_GENERIC = 9
K_UNKNOWN = 10

# Property path kinds.
P_EMPTY = 0  # no property name: never found
P_MAGIC = 1  # current time in ms
P_PATH = 2  # namespace + key

_INVALID_REGEX = object()

_ONE_OF_OPS = frozenset(["PROP_IS_ONE_OF", "LOOKUP_KEY_IN"])
_NOT_ONE_OF_OPS = frozenset(["PROP_IS_NOT_ONE_OF", "LOOKUP_KEY_NOT_IN"])


def compile_path(property_name: Optional[str]) -> Tuple[int, str, str]:
    """``(kind, namespace, key)`` for a dotted property name, split the way
    ``get_context_value`` splits it (first dot; no dot means the ``""``
    namespace)."""
    name = property_name or ""
    if name in _MAGIC_TIME_PROPS:
        return P_MAGIC, "", ""
    if not name:
        return P_EMPTY, "", ""
    parts = name.split(".", maxsplit=1)
    if len(parts) == 1:
        return P_PATH, "", name
    return P_PATH, parts[0], parts[1]


class CompiledCriterion:
    __slots__ = ("kind", "operator", "path_kind", "ns", "key", "value", "one_of", "regex", "fn")

    def __init__(self, criterion: "Criterion") -> None:
        operator = criterion.operator
        self.operator = operator
        self.path_kind, self.ns, self.key = compile_path(criterion.property_name)
        vtm = criterion.value_to_match
        self.value: Any = vtm.value if vtm else None
        self.one_of: Optional[frozenset] = None
        self.regex: Any = None
        self.fn: Optional[Callable] = OPERATOR_DISPATCH.get(operator)
        self.kind = K_GENERIC
        if operator == "ALWAYS_TRUE":
            self.kind = K_ALWAYS_TRUE
        elif operator == "IS_PRESENT":
            self.kind = K_IS_PRESENT
        elif operator == "IS_NOT_PRESENT":
            self.kind = K_IS_NOT_PRESENT
        elif self.fn is None:
            self.kind = K_UNKNOWN
        elif operator in _ONE_OF_OPS or operator in _NOT_ONE_OF_OPS:
            try:
                self.one_of = frozenset(_canonical_str(v) for v in _ensure_list(self.value))
                self.kind = K_ONE_OF if operator in _ONE_OF_OPS else K_NOT_ONE_OF
            except Exception:  # noqa: BLE001 - fall back to the generic path
                self.kind = K_GENERIC
        elif operator in ("PROP_MATCHES", "PROP_DOES_NOT_MATCH"):
            if isinstance(self.value, str):
                try:
                    self.regex = re.compile(self.value)
                except Exception:  # noqa: BLE001 - an invalid regex never matches
                    self.regex = _INVALID_REGEX
            else:
                self.regex = _INVALID_REGEX
            self.kind = K_MATCHES if operator == "PROP_MATCHES" else K_NOT_MATCHES
        elif operator == "IN_SEG":
            self.kind = K_IN_SEG
        elif operator == "NOT_IN_SEG":
            self.kind = K_NOT_IN_SEG


def compiled_rule(rule: "Rule") -> Tuple[CompiledCriterion, ...]:
    """The rule's criteria, compiled once and cached on the rule."""
    cached = rule.__dict__.get(_RULE_ATTR)
    if cached is None:
        cached = tuple(CompiledCriterion(c) for c in rule.criteria)
        rule.__dict__[_RULE_ATTR] = cached
    return cached


class WeightedInfo:
    """A ``weighted_values`` Value decoded once: the variant list, the hash
    property path, the cumulative weights in the order the selection loop
    adds them, and each variant's ``value`` decoded to a ``Value`` (``None``
    when it is not an object)."""

    __slots__ = ("variants", "hash_by", "path", "total", "cumulative", "decoded")

    def __init__(self, raw: Any) -> None:
        self.variants: List[Any] = raw.get("weightedValues", [])
        self.hash_by: Any = raw.get("hashByPropertyName", "")
        self.path = compile_path(self.hash_by) if self.hash_by else (P_EMPTY, "", "")
        cumulative: List[float] = []
        running = 0.0
        total = 0
        for wv in self.variants:
            w = wv.get("weight", 0)
            total += w
            running += w
            cumulative.append(running)
        self.total = total
        self.cumulative = cumulative
        decoded: List[Optional[Value]] = []
        for wv in self.variants:
            selected = wv.get("value") if isinstance(wv, dict) else None
            decoded.append(Value.from_dict(selected) if isinstance(selected, dict) else None)
        self.decoded = decoded


def weighted_info(value: Value) -> Optional[WeightedInfo]:
    """Decoded form of a ``weighted_values`` Value whose raw value is a dict
    with a non-empty variant list, cached on the Value; ``None`` otherwise
    (the caller then takes the uncompiled path)."""
    cached = value.__dict__.get(_WEIGHTED_ATTR)
    if cached is not None:
        return cached if isinstance(cached, WeightedInfo) else None
    info: Any = False
    raw = value.value
    if value.type == "weighted_values" and isinstance(raw, dict):
        try:
            candidate = WeightedInfo(raw)
            if candidate.variants and all(isinstance(wv, dict) for wv in candidate.variants):
                info = candidate
        except Exception:  # noqa: BLE001 - fall back to the uncompiled path
            info = False
    value.__dict__[_WEIGHTED_ATTR] = info
    return info if isinstance(info, WeightedInfo) else None


def _check_rules(rules: List["Rule"]) -> bool:
    return any(c.operator != "ALWAYS_TRUE" for rule in rules for c in rule.criteria)


def has_targeting_rules_cached(config: "ConfigResponse") -> bool:
    cached = config.__dict__.get(_TARGETING_ATTR)
    if cached is None:
        cached = _check_rules(config.default.rules) or bool(
            config.environment and _check_rules(config.environment.rules)
        )
        config.__dict__[_TARGETING_ATTR] = cached
    return cached


def compile_config(config: "ConfigResponse") -> None:
    """Fill every cache for one config. Called when an envelope installs.
    Never raises: a failure here only means the cache is built on first use
    (or the uncompiled path is taken)."""
    try:
        has_targeting_rules_cached(config)
        rule_sets = [config.default.rules] + [env.rules for env in config.environments]
        if config.environment is not None:
            rule_sets.append(config.environment.rules)
        for rules in rule_sets:
            for rule in rules:
                compiled_rule(rule)
                if rule.value is not None and rule.value.type == "weighted_values":
                    weighted_info(rule.value)
    except Exception:  # noqa: BLE001 - install must never fail here
        pass
