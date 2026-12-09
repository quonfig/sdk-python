from __future__ import annotations

import threading
from typing import Callable, Dict, List, Optional, Tuple

from ._compiled import compile_config
from .types import ConfigEnvelope, ConfigResponse


class ConfigStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._configs: Dict[str, ConfigResponse] = {}
        self._etag: Optional[str] = None
        self._meta_environment: str = ""
        # The installed (configs, meta.environment) pair, replaced as ONE
        # attribute on every accepted install. Evaluation reads it without the
        # lock: the install already swaps in a new dict instead of mutating
        # the old one, and an attribute read is atomic, so a reader sees one
        # whole install or the previous one (qfg-hcu43.7).
        self._snapshot: Tuple[Dict[str, ConfigResponse], str] = (self._configs, "")
        # Canonical-ordering watermark (qfg-7h5d.1.8). ``_generation`` is the
        # Meta.generation of the currently-installed envelope; ``_installs``
        # counts every accepted install across the client's lifetime (initial
        # fetch, failover/poll fetch, SSE snapshot/update). The reject-older
        # guard reads both: a fresh store (``_installs == 0``) accepts anything,
        # a gen<=0 payload installs only while ``_generation`` is still 0, and
        # otherwise only a strictly-higher generation installs (qfg-9dxb.9).
        self._generation: int = 0
        self._installs: int = 0

    def get(self, key: str) -> Optional[ConfigResponse]:
        # Lock-free: see ``_snapshot``.
        return self._snapshot[0].get(key)

    def snapshot(self) -> Tuple[Dict[str, ConfigResponse], str]:
        """The installed ``(configs by key, meta.environment)`` pair, read
        without the lock. Treat the dict as read-only."""
        return self._snapshot

    def keys(self) -> List[str]:
        with self._lock:
            return list(self._configs.keys())

    def update(
        self,
        envelope: ConfigEnvelope,
        *,
        guard: bool = False,
        on_installed: Optional[Callable[[], None]] = None,
        on_rejected: Optional[Callable[[int], None]] = None,
    ) -> bool:
        """Atomically replace all configs from a ConfigEnvelope.

        Returns ``True`` when the envelope was installed, ``False`` when the
        reject-older guard dropped it.

        ``on_installed``, when given, runs UNDER the store lock immediately
        after an ACCEPTED install (never on a guard reject). It lets a caller
        stamp install-paired metadata — the client's ``resolved_from`` leg
        index — atomically with the install, so a reader can never observe a
        new generation paired with stale metadata (qfg-41nh.10). Keep it cheap
        and non-blocking: it holds up every store reader.

        ``on_rejected`` is its mirror: it runs UNDER the lock on a guard
        rejection, receiving the generation the store HELD at the moment of
        the drop. That is what lets the caller tell a strictly-older payload
        (worth alerting on) from an equal-generation re-delivery (a harmless
        no-op) without a second, racy read of ``get_generation()``
        (qfg-rr5b). Same cheapness rule applies — capture the value and do the
        work outside the lock.

        When ``guard`` is ``True`` (every network install path: initial fetch,
        failover/poll fetch, SSE snapshot/update) the canonical-ordering rule
        applies — an established store installs only if the incoming
        ``Meta.generation`` is strictly greater than the held generation, so a
        late failover to a stale secondary can never move the client backward
        and an equal second leg is a no-op. A fresh store (nothing installed)
        always seeds off the first snapshot it sees, even at generation 0. An
        UNVERSIONED snapshot (generation <= 0) installs ONLY while the held
        generation is still 0 — i.e. the client has never held a real
        generation (``qfg serve``, which never stamps one). Pre-watermark
        servers that sent gen 0 on every payload are long gone; today gen 0
        from api-delivery means the serving machine's git object store is
        damaged (rev-count failed), and that payload must not override a held
        real generation (qfg-9dxb.9, mirrors sdk-go ``shouldInstall``). Such a
        drop is not provably older, so callers must not count it as
        guardRejected (``on_rejected`` still fires; the caller filters on a
        positive incoming generation).

        When ``guard`` is ``False`` (the default — datadir load/reload) the
        install is unconditional: a local data dir is the source of truth and
        always reports generation 0, so it must not be gated by the watermark.
        """
        # Derive the per-install evaluation data (split property paths, one-of
        # sets, compiled regexes, decoded weighted variants) before taking the
        # lock, so readers are not held up by it. Never raises (qfg-hcu43.7).
        for config in envelope.configs:
            compile_config(config)
        with self._lock:
            if guard and self._installs > 0:
                incoming = envelope.meta.generation
                if incoming <= 0:
                    accept = self._generation == 0
                else:
                    accept = incoming > self._generation
            else:
                accept = True
            if not accept:
                if on_rejected is not None:
                    on_rejected(self._generation)
                return False
            self._configs = {c.key: c for c in envelope.configs}
            self._etag = envelope.meta.version
            # In SDK-key delivery mode the server scopes each config to a single
            # active environment and reports its id here. The evaluator uses this
            # as the env id when the consumer did NOT pin one (qfg-xpln.3).
            self._meta_environment = envelope.meta.environment
            self._snapshot = (self._configs, self._meta_environment)
            # An UNVERSIONED install (generation <= 0) only happens on a
            # guarded path while the held generation is 0 (or on a fresh
            # store), but it carries no ordering info, so it must never LOWER
            # a positive held watermark — otherwise the next stale lower
            # positive snapshot would be accepted and move the client backward
            # (qfg-9dxb.3). An unguarded install (datadir load/reload) is the
            # local source of truth and still sets the value as-is.
            if not guard or envelope.meta.generation > 0:
                self._generation = envelope.meta.generation
            self._installs += 1
            if on_installed is not None:
                on_installed()
            return True

    def get_etag(self) -> Optional[str]:
        with self._lock:
            return self._etag

    def get_generation(self) -> int:
        """Meta.generation of the currently-installed envelope (0 before the
        first install or in datadir mode)."""
        with self._lock:
            return self._generation

    def install_count(self) -> int:
        """Number of envelopes installed over the store's lifetime. The
        reject-older guard keeps this from advancing on a same-or-older
        payload."""
        with self._lock:
            return self._installs

    def get_meta_environment(self) -> str:
        """The active environment id reported by the server (``meta.environment``)."""
        # Lock-free: see ``_snapshot``.
        return self._snapshot[1]
