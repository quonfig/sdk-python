from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING, Any, List, Optional, Tuple

import mmh3

from ._compiled import (
    _INVALID_REGEX,
    _RULE_ATTR,
    K_ALWAYS_TRUE,
    K_IN_SEG,
    K_IS_NOT_PRESENT,
    K_IS_PRESENT,
    K_MATCHES,
    K_NOT_IN_SEG,
    K_NOT_MATCHES,
    K_NOT_ONE_OF,
    K_ONE_OF,
    K_UNKNOWN,
    P_MAGIC,
    P_PATH,
    CompiledCriterion,
    compiled_rule,
    weighted_info,
)
from .context import get_context_value
from .operators import _canonical_str, _ensure_list, evaluate_operator
from .reason import compute_telemetry_reason
from .types import Contexts, Criterion, EvalResult, Rule

if TYPE_CHECKING:
    from .store import ConfigStore

_MAX_UINT32 = 4_294_967_295.0


class Evaluator:
    def __init__(self, store: "ConfigStore", environment_id: str = "") -> None:
        self.store = store
        # NOTE: ``environment_id`` is accepted for back-compat but is NOT used
        # to choose the eval environment. The active env id is ALWAYS the
        # installed envelope's ``meta.environment`` (qfg-pinh). In datadir mode
        # the loader sets ``meta.environment`` to the pinned env, so the pin
        # still selects the env there; in SDK-key delivery mode the server is
        # authoritative and the pin is ignored. Mirrors sdk-go, where eval
        # never branches on the pin — only the datadir loader consumes it.
        self.environment_id = environment_id

    def _effective_environment_id(self) -> str:
        """Resolve the env id to evaluate against.

        Always the installed envelope's ``meta.environment``. In SDK-key
        delivery mode the server is authoritative (any client pin is ignored);
        in datadir mode the loader has already set ``meta.environment`` to the
        pinned env. Mirrors sdk-go's ``c.envID = envelope.Meta.Environment``
        (qfg-pinh).
        """
        return self.store.get_meta_environment()

    def evaluate(self, key: str, contexts: Contexts, _seg_path: Tuple[str, ...] = ()) -> EvalResult:
        # ``_seg_path`` is internal: the keys of the configs being evaluated
        # above this one through IN_SEG / NOT_IN_SEG. With ``key`` appended it
        # lets segment resolution spot a reference cycle (qfg-9dxb.7). It is a
        # path, not a global visited set, so a diamond still resolves.
        # The cycle path with ``key`` appended is only built if an IN_SEG /
        # NOT_IN_SEG criterion is reached (see ``_compiled_matches``).
        seg_path = _seg_path
        # One lock-free read of the installed (configs, meta.environment) pair,
        # so the config and the environment id always come from the same
        # install. ``env_id`` is the same value ``_effective_environment_id()``
        # returns: the installed envelope's ``meta.environment``. The
        # constructor's ``environment_id`` pin is not consulted here, and was
        # not before this change either (qfg-pinh): in datadir mode the loader
        # already wrote the pinned env into ``meta.environment``.
        configs, env_id = self.store.snapshot()
        config = configs.get(key)
        if config is None:
            return EvalResult(
                value=None,
                raw_value=None,
                value_type="unknown",
                reason="MISSING",
                row_index=None,
                config_id=None,
                config_key=key,
            )

        # Try environment-specific rules first
        matching_env = None
        for env in config.environments:
            if env.id == env_id:
                matching_env = env
                break
        if matching_env is None and config.environment and config.environment.id == env_id:
            matching_env = config.environment

        if matching_env is not None:
            idx = self._first_match(matching_env.rules, contexts, seg_path, key)
            if idx >= 0:
                rule = matching_env.rules[idx]
                wv_idx, hash_missing = self._weighted_index(rule, contexts, key)
                tr = compute_telemetry_reason(idx, wv_idx, config)
                return EvalResult(
                    value=rule.value,
                    raw_value=rule.value,
                    value_type=config.value_type,
                    reason="RULE_MATCH",
                    row_index=idx,
                    config_id=config.id,
                    config_key=key,
                    config_type=config.type,
                    weighted_value_index=wv_idx,
                    telemetry_reason=tr,
                    hash_property_missing=hash_missing,
                )

        idx = self._first_match(config.default.rules, contexts, seg_path, key)
        if idx >= 0:
            rule = config.default.rules[idx]
            wv_idx, hash_missing = self._weighted_index(rule, contexts, key)
            tr = compute_telemetry_reason(idx, wv_idx, config)
            return EvalResult(
                value=rule.value,
                raw_value=rule.value,
                value_type=config.value_type,
                reason="DEFAULT",
                row_index=idx,
                config_id=config.id,
                config_key=key,
                config_type=config.type,
                weighted_value_index=wv_idx,
                telemetry_reason=tr,
                hash_property_missing=hash_missing,
            )

        return EvalResult(
            value=None,
            raw_value=None,
            value_type=config.value_type,
            reason="MISSING",
            row_index=None,
            config_id=config.id,
            config_key=key,
            config_type=config.type,
        )

    def _weighted_index(self, rule: Rule, contexts: Contexts, config_key: str) -> Tuple[int, bool]:
        """Return ``(index, hash_property_missing)``: the selected weighted
        value index (-1 if not a weighted value), and whether the rollout's
        hashByPropertyName was absent from the context, in which case an
        empty value is hashed instead (qfg-9dxb.8)."""
        value = rule.value
        if value is None or value.type != "weighted_values":
            return -1, False
        info = weighted_info(value)
        if info is None:
            return self._weighted_index_uncompiled(rule, contexts, config_key)

        hash_missing = False
        if info.hash_by:
            hash_value, found = _lookup(contexts, info.path)
            if not (found and hash_value is not None):
                # Missing hash property -> hash an empty value, exactly as a
                # present "" would be hashed (qfg-9dxb.8).
                hash_value = ""
                hash_missing = True
            to_hash = f"{config_key}{hash_value}"
            uint32_val = mmh3.hash(to_hash, signed=False)
            fraction = uint32_val / _MAX_UINT32
        else:
            fraction = random.random()

        total_weight = info.total
        if total_weight == 0:
            return -1, False

        threshold = fraction * total_weight
        for i, running_sum in enumerate(info.cumulative):
            if running_sum >= threshold:
                return i, hash_missing
        return 0, hash_missing

    def _weighted_index_uncompiled(
        self, rule: Rule, contexts: Contexts, config_key: str
    ) -> Tuple[int, bool]:
        """The original selection, for a weighted value whose shape the
        compiled form does not cover."""
        assert rule.value is not None
        raw = rule.value.value
        if not isinstance(raw, dict):
            return -1, False
        weighted_values = raw.get("weightedValues", [])
        hash_by = raw.get("hashByPropertyName", "")
        if not weighted_values:
            return -1, False

        hash_missing = False
        if hash_by:
            hash_value, found = get_context_value(contexts, hash_by)
            if not (found and hash_value is not None):
                hash_value = ""
                hash_missing = True
            to_hash = f"{config_key}{hash_value}"
            uint32_val = mmh3.hash(to_hash, signed=False)
            fraction = uint32_val / _MAX_UINT32
        else:
            fraction = random.random()

        total_weight = sum(wv.get("weight", 0) for wv in weighted_values)
        if total_weight == 0:
            return -1, False

        threshold = fraction * total_weight
        running_sum = 0.0
        for i, wv in enumerate(weighted_values):
            running_sum += wv.get("weight", 0)
            if running_sum >= threshold:
                return i, hash_missing
        return 0, hash_missing

    def _first_match(
        self, rules: List[Rule], contexts: Contexts, seg_path: Tuple[str, ...], key: str
    ) -> int:
        """Index of the first rule whose criteria all match, or -1."""
        idx = 0
        for rule in rules:
            ccs = rule.__dict__.get(_RULE_ATTR)
            if ccs is None:
                ccs = compiled_rule(rule)
            for cc in ccs:
                if cc.kind != K_ALWAYS_TRUE and not self._compiled_matches(
                    cc, contexts, seg_path, key
                ):
                    break
            else:
                return idx
            idx += 1
        return -1

    def _rule_matches(
        self,
        rule: Rule,
        contexts: Contexts,
        seg_path: Tuple[str, ...] = (),
        key: Optional[str] = None,
    ) -> bool:
        """All of the rule's criteria match. ``seg_path`` plus ``key`` (when
        given) is the IN_SEG cycle path; it is only built if a segment
        criterion is reached."""
        for cc in compiled_rule(rule):
            if not self._compiled_matches(cc, contexts, seg_path, key):
                return False
        return True

    def _compiled_matches(
        self,
        cc: CompiledCriterion,
        contexts: Contexts,
        seg_path: Tuple[str, ...],
        key: Optional[str],
    ) -> bool:
        kind = cc.kind
        if kind == K_ALWAYS_TRUE:
            return True
        prop_value, found = _lookup(contexts, (cc.path_kind, cc.ns, cc.key))
        # Type-agnostic presence check: a property is "present" iff the context
        # resolver found the (possibly dotted) path AND the resolved value is
        # not None. Empty string "", 0, and False are intentionally treated as
        # present. Mirrors sdk-go and sdk-node semantics.
        if kind == K_IS_PRESENT:
            return found and prop_value is not None
        if kind == K_IS_NOT_PRESENT:
            return not (found and prop_value is not None)
        if kind == K_UNKNOWN:
            return False
        # Every operator below fails closed: an exception is "no match",
        # exactly as ``operators.evaluate_operator`` treats it.
        try:
            if kind == K_ONE_OF or kind == K_NOT_ONE_OF:
                one_of = cc.one_of
                assert one_of is not None
                if type(prop_value) is str:
                    # A str is its own canonical string and a one-item list.
                    hit = prop_value in one_of
                else:
                    hit = any(_canonical_str(v) in one_of for v in _ensure_list(prop_value))
                return hit if kind == K_ONE_OF else not hit
            if kind == K_MATCHES or kind == K_NOT_MATCHES:
                if not isinstance(prop_value, str) or cc.regex is _INVALID_REGEX:
                    return False
                hit = bool(cc.regex.search(prop_value))
                return hit if kind == K_MATCHES else not hit
            if kind == K_IN_SEG or kind == K_NOT_IN_SEG:
                path = seg_path + (key,) if key is not None else seg_path
                hit = self._in_segment(cc.value, contexts, path)
                return hit if kind == K_IN_SEG else not hit
            fn = cc.fn
            assert fn is not None
            return bool(fn(prop_value, cc.value, contexts, self.store))
        except Exception:
            return False

    def _in_segment(self, segment_key: Any, contexts: Contexts, seg_path: Tuple[str, ...]) -> bool:
        """``operators.in_seg`` evaluated with this evaluator instead of a new
        one per call. A reference back onto ``seg_path`` is a cycle and reads
        as a missing segment (qfg-9dxb.7)."""
        if not isinstance(segment_key, str):
            return False
        if segment_key in seg_path:
            return False
        if self.store.get(segment_key) is None:
            return False
        result = self.evaluate(segment_key, contexts, _seg_path=seg_path)
        if result.reason == "MISSING":
            return False
        v = result.value
        if v is None:
            return False
        if hasattr(v, "value"):
            return bool(v.value)
        return bool(v)

    def _criterion_matches(
        self, criterion: Criterion, contexts: Contexts, seg_path: Tuple[str, ...] = ()
    ) -> bool:
        """Uncompiled single-criterion match (kept for callers and tests;
        the evaluation path uses the compiled form)."""
        operator = criterion.operator
        if operator == "ALWAYS_TRUE":
            return True
        prop_value, found = get_context_value(contexts, criterion.property_name or "")
        if operator == "IS_PRESENT":
            return found and prop_value is not None
        if operator == "IS_NOT_PRESENT":
            return not (found and prop_value is not None)
        criterion_value = criterion.value_to_match.value if criterion.value_to_match else None
        return evaluate_operator(
            operator, prop_value, criterion_value, contexts, self.store, seg_path=seg_path
        )


def _lookup(contexts: Contexts, path: Tuple[int, str, str]) -> Tuple[Any, bool]:
    """``get_context_value`` with the property name already split."""
    kind, namespace, key = path
    if kind == P_PATH:
        ns_data = contexts.get(namespace)
        if ns_data is None:
            return None, False
        if key in ns_data:
            return ns_data[key], True
        return None, False
    if kind == P_MAGIC:
        return int(time.time() * 1000), True
    return None, False
