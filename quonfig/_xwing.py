"""X-Wing KEM pieces for qf2 secrets (spec ``project/plans/secrets-qf2-spec.md`` 5.2).

X-Wing (``draft-connolly-cfrg-xwing-kem-11``) is ML-KEM-768 and X25519 with a
SHA3-256 combiner. This module holds the ML-KEM and SHA-3 half and the
once-per-process capability probe (spec 9.4). The X25519 half, the keyset
parse and decryption live in ``_qf1``, shared with qf1.

ML-KEM-768 comes from ``cryptography`` (``mlkem``, 50 or later, on a backend
that has it); SHA3-256 and SHAKE256 from ``hashlib``. Nothing here raises the
SDK's dependency floor: whether this runtime can do X-Wing is PROBED, never
inferred from a version number, and a runtime that cannot fails qf2 values
with ``unsupported_runtime`` while qf1 keeps working.

Internal module: not part of the public API.
"""

from __future__ import annotations

import hashlib
import threading
from typing import Any, Optional, Tuple

# Spec 5.1.
XWING_LABEL = bytes.fromhex("5c2e2f2f5e5c")  # ASCII \.//^\
PUBLIC_KEY_LENGTH = 1216  # pk_M (1184) || pk_X (32)
CIPHERTEXT_LENGTH = 1120  # ct_M (1088) || ct_X (32)
MLKEM_PUBLIC_KEY_LENGTH = 1184
MLKEM_CIPHERTEXT_LENGTH = 1088
SEED_LENGTH = 32

# What the error text names as the requirement (spec 9.2).
REQUIREMENT = (
    "Python cryptography 50 or later built with ML-KEM-768 (its published "
    "wheels are) and hashlib SHA3-256/SHAKE256"
)


def _runtime_description() -> str:
    try:
        import cryptography
        from cryptography.hazmat.backends.openssl.backend import backend

        return f"cryptography {cryptography.__version__}, {backend.openssl_version_text()}"
    except Exception:  # describing the runtime must never fail the caller
        return "cryptography version unknown"


def _probe() -> Tuple[bool, str]:
    """Try every primitive a qf2 reader needs, with a fixed throwaway seed:
    ML-KEM-768 key import from a 64-byte seed, decapsulation, SHA3-256,
    SHAKE256 and X25519. Returns ``(ok, reason)``; never raises. Version
    numbers are not compared (spec 9.4)."""
    step = "import cryptography's mlkem module"
    try:
        from cryptography.hazmat.primitives.asymmetric import mlkem
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        step = "SHA3-256 / SHAKE256 from hashlib"
        expanded = hashlib.shake_256(bytes(SEED_LENGTH)).digest(96)
        hashlib.sha3_256(expanded).digest()
        step = "import an ML-KEM-768 key from a seed"
        key = mlkem.MLKEM768PrivateKey.from_seed_bytes(expanded[:64])
        step = "ML-KEM-768 decapsulation"
        if len(key.decapsulate(bytes(MLKEM_CIPHERTEXT_LENGTH))) != 32:
            return False, "ML-KEM-768 decapsulation returned the wrong length"
        if len(key.public_key().public_bytes_raw()) != MLKEM_PUBLIC_KEY_LENGTH:
            return False, "ML-KEM-768 public key has the wrong length"
        step = "X25519"
        X25519PrivateKey.from_private_bytes(expanded[64:]).public_key()
    except Exception as e:  # any refusal means "cannot do X-Wing here"
        return False, f"could not {step} ({type(e).__name__}; {_runtime_description()})"
    return True, ""


_probed: Optional[Tuple[bool, str]] = None
_forced: Optional[bool] = None
_lock = threading.Lock()


def _result() -> Tuple[bool, str]:
    global _probed
    if _probed is None:
        with _lock:
            if _probed is None:
                _probed = _probe()
    return _probed


def available() -> bool:
    """Whether this process can perform X-Wing. Probed once per process."""
    if _forced is not None:
        return _forced
    return _result()[0]


def unavailable_reason() -> str:
    """Why :func:`available` is False ("" when it is True)."""
    if _forced is False:
        return "X-Wing support is switched off for a test"
    return _result()[1]


def _force_available(value: Optional[bool]) -> None:
    """Tests only: make the probe say ``value`` (``None`` restores it). A
    caller must also clear the parsed-keyset cache."""
    global _forced
    _forced = value


def expand_seed(seed: bytes) -> bytes:
    """Spec 5.2: SHAKE256(sk, 96 bytes) = d || z || sk_X."""
    return hashlib.shake_256(seed).digest(96)


def mlkem_key(expanded: bytes) -> Tuple[Any, bytes]:
    """ML-KEM-768 key from ``expanded[0:64]`` (``d || z``). Returns the
    library key object and ``pk_M`` (1184 bytes)."""
    from cryptography.hazmat.primitives.asymmetric import mlkem

    key = mlkem.MLKEM768PrivateKey.from_seed_bytes(expanded[:64])
    return key, key.public_key().public_bytes_raw()


def mlkem_decapsulate(key: Any, ct_m: bytes) -> bytes:
    """ML-KEM-768.Decaps. Never fails for 1088 bytes: a ciphertext made for
    another key gives a pseudorandom secret (implicit rejection) and the GCM
    tag fails later. A library error here is a bug, so it is not caught."""
    return bytes(key.decapsulate(ct_m))


def combine(ss_m: bytes, ss_x: bytes, ct_x: bytes, pk_x: bytes) -> bytes:
    """Spec 5.2 combiner: SHA3-256(ss_M || ss_X || ct_X || pk_X || XWingLabel)."""
    return hashlib.sha3_256(ss_m + ss_x + ct_x + pk_x + XWING_LABEL).digest()
