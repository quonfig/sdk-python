from __future__ import annotations

from typing import Any, List, Optional

from .client import _NO_DEFAULT, Quonfig
from .context import merge_contexts, merge_contexts_for_read
from .types import Contexts, EvaluationDetails


class BoundQuonfig:
    """
    A Quonfig client bound to a specific context.

    All getters automatically merge the bound contexts with any additional
    per-call contexts.
    """

    def __init__(self, client: Quonfig, contexts: Contexts) -> None:
        self._client = client
        self._contexts = contexts

    def with_context(self, contexts: Contexts) -> "BoundQuonfig":
        """Return a new BoundQuonfig with additional contexts merged in."""
        return BoundQuonfig(self._client, merge_contexts(self._contexts, contexts))

    def get(self, key: str, default: Any = _NO_DEFAULT) -> Any:
        return self._client.get(key, default=default, contexts=self._contexts)

    def get_string(self, key: str, default: Any = _NO_DEFAULT) -> Optional[str]:
        return self._client.get_string(key, default=default, contexts=self._contexts)

    def get_int(self, key: str, default: Any = _NO_DEFAULT) -> Optional[int]:
        return self._client.get_int(key, default=default, contexts=self._contexts)

    def get_float(self, key: str, default: Any = _NO_DEFAULT) -> Optional[float]:
        return self._client.get_float(key, default=default, contexts=self._contexts)

    def get_bool(self, key: str, default: Any = _NO_DEFAULT) -> Optional[bool]:
        return self._client.get_bool(key, default=default, contexts=self._contexts)

    def get_string_list(self, key: str, default: Any = _NO_DEFAULT) -> Optional[List[str]]:
        return self._client.get_string_list(key, default=default, contexts=self._contexts)

    def get_json(self, key: str, default: Any = _NO_DEFAULT) -> Any:
        return self._client.get_json(key, default=default, contexts=self._contexts)

    def get_duration(self, key: str, default: Any = _NO_DEFAULT) -> Optional[float]:
        return self._client.get_duration(key, default=default, contexts=self._contexts)

    def is_feature_enabled(self, key: str, default: bool = False) -> bool:
        return self._client.is_feature_enabled(key, default=default, contexts=self._contexts)

    # ------------------------------------------------------------------
    # *_details API
    # ------------------------------------------------------------------

    def get_bool_details(self, key: str) -> EvaluationDetails[bool]:
        return self._client.get_bool_details(key, contexts=self._contexts)

    def get_string_details(self, key: str) -> EvaluationDetails[str]:
        return self._client.get_string_details(key, contexts=self._contexts)

    def get_int_details(self, key: str) -> EvaluationDetails[int]:
        return self._client.get_int_details(key, contexts=self._contexts)

    def get_float_details(self, key: str) -> EvaluationDetails[float]:
        return self._client.get_float_details(key, contexts=self._contexts)

    def get_string_list_details(self, key: str) -> EvaluationDetails[List[str]]:
        return self._client.get_string_list_details(key, contexts=self._contexts)

    def get_json_details(self, key: str) -> EvaluationDetails[Any]:
        return self._client.get_json_details(key, contexts=self._contexts)

    def evaluate_details(self, key: str) -> EvaluationDetails[Any]:
        """Stored-form read with the bound contexts; see
        ``Quonfig.evaluate_details``."""
        return self._client.evaluate_details(key, contexts=self._contexts)

    def should_log(
        self,
        config_key: Optional[str] = None,
        desired_level: Optional[str] = None,
        contexts: Optional[Contexts] = None,
        *,
        logger_path: Optional[str] = None,
    ) -> bool:
        """Delegate to ``Quonfig.should_log`` with the bound contexts merged
        into any per-call contexts. Supports both ``config_key=`` (primitive)
        and ``logger_path=`` (convenience) forms — see ``Quonfig.should_log``.
        """
        # Read-path merge: the result only feeds this one evaluation.
        merged = merge_contexts_for_read(self._contexts, contexts)
        return self._client.should_log(
            config_key=config_key,
            desired_level=desired_level,
            contexts=merged,
            logger_path=logger_path,
        )

    def keys(self) -> List[str]:
        return self._client.keys()
