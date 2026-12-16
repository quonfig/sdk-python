"""qf1 and qf2 secrets, read side (specs ``project/plans/secrets-qf1-spec.md``
and ``project/plans/secrets-qf2-spec.md``).

::

    qf1:<KEYSET>:<FINGERPRINT>:<base64url-no-pad(E || C || T)>
    qf2:<KEYSET>:<FINGERPRINT>:<base64url-no-pad(CT || C || T)>

qf2 is qf1 with the X25519 key agreement replaced by the X-Wing KEM
(X25519 + ML-KEM-768; see ``_xwing``). Everything else is this module's
shared machinery: the header grammar, strict base64url, the keyset env var
(one parse, both formats), HKDF, the AAD rule, AES-256-GCM and the error
classes. ``decrypt`` dispatches on the value's prefix (qf2 spec 8).

X25519 (RFC 7748) and AES-256-GCM come from ``cryptography``. HKDF-SHA256
(RFC 5869) is written out from HMAC so no library HKDF quirk can matter
(spec 5.3). The private key for a value is found by (keyset name,
fingerprint): the keyset name is the env var that holds the keys, and the
fingerprint picks one of them. Keys are never tried one after another.

Every failure raises :class:`Qf1Error`, a :class:`QuonfigDecryptionError`
whose message starts ``qf1 <class>: `` or, for a qf2 value, ``qf2 <class>: ``
(spec 9). Messages name keysets,
fingerprints and entry positions only, never key material, env values,
plaintext or the payload. A failure is always raised OUTSIDE the ``except``
block that saw the library error, so nothing secret rides along on
``__cause__`` / ``__context__`` (a ``UnicodeDecodeError``, for one, carries
the plaintext bytes).

Internal module: not part of the public API.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import _xwing
from .exceptions import QuonfigDecryptionError

# Spec 5.1.
HKDF_INFO = b"quonfig.com/qf1/X25519"
OKM_LENGTH = 44
TAG_LENGTH = 16
MIN_PAYLOAD = 32 + TAG_LENGTH
PRIVATE_KEY_PREFIX = "qf1-priv-"
_ENTRY_BODY_LEN = 43
_BASE_POINT = bytes([9]) + bytes(31)

# qf2 spec 5.1, 3.2, 6.1.
QF2_HKDF_INFO = b"quonfig.com/qf2/X-Wing"
QF2_MIN_PAYLOAD = _xwing.CIPHERTEXT_LENGTH + TAG_LENGTH  # 1136
QF2_PRIVATE_KEY_PREFIX = "qf2-priv-"

# Full-string patterns (spec 0): always used with ``fullmatch``.
KEYSET_NAME_RE = re.compile(r"QUONFIG_KEYSET(?:_[A-Z0-9]+)*")
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{8}")
_BASE64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
# Step 1 of spec 3.5 is a prefix test, so ``match`` is right there.
_OTHER_VERSION_RE = re.compile(r"qf[1-9][0-9]*:")
# Spec 6.2 step 2: ONLY these four; never the platform's general strip().
_ENV_STRIP = " \t\r\n"
# qf2 spec 6.2 step 4 (qf1 decision 50): a private key entry of a LATER format
# (qf3-priv-, qf10-priv-, ...) is skipped, not parsed and not an error. qf2 is
# no longer "later": it is read. Always used with ``fullmatch``. qf0, leading
# zeros, uppercase and public entries do not match, so they still make the
# keyset keyset_invalid.
_FUTURE_PRIVATE_ENTRY_RE = re.compile(r"(qf(?:[3-9]|[1-9][0-9]+))-priv-[A-Za-z0-9_-]+")

logger = logging.getLogger(__name__)


class Qf1Error(QuonfigDecryptionError):
    """A secret value could not be read. ``code`` is the spec 9.1 class;
    ``version`` is the format whose path failed (``qf1`` or ``qf2``) and
    starts the message."""

    code: str

    def __init__(self, code: str, detail: str, version: str = "qf1") -> None:
        super().__init__(f"{version} {code}: {detail}", code=code)
        self.detail = detail
        self.version = version

    def __reduce__(self) -> Tuple[Any, ...]:
        # Rebuild from (code, detail, version), so pickle, copy and deepcopy
        # work (multiprocessing, ProcessPoolExecutor, Celery with pickle).
        return (type(self), (self.code, self.detail, self.version), self.__dict__)


# --------------------------------------------------------------------------
# HKDF-SHA256 from HMAC (RFC 5869; spec 5.3)
# --------------------------------------------------------------------------


def _hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    """RFC 5869 2.2. An empty salt is 32 zero bytes."""
    return _hmac_sha256(salt if salt else bytes(32), ikm)


def hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    """RFC 5869 2.3: T(i) = HMAC(PRK, T(i-1) || info || i)."""
    if length < 0 or length > 255 * 32:
        raise ValueError("HKDF length out of range")
    okm = b""
    t = b""
    i = 1
    while len(okm) < length:
        t = _hmac_sha256(prk, t + info + bytes([i]))
        okm += t
        i += 1
    return okm[:length]


@dataclass(frozen=True)
class Derived:
    salt: bytes
    prk: bytes
    okm: bytes
    key: bytes
    nonce: bytes


def derive(
    shared: bytes, ephemeral: bytes, recipient_public: bytes, info: bytes = HKDF_INFO
) -> Derived:
    """salt = E || pub_r (qf1) or CT || pub (qf2), as transmitted;
    K = OKM[0:32]; N = OKM[32:44]."""
    salt = ephemeral + recipient_public
    prk = hkdf_extract(salt, shared)
    okm = hkdf_expand(prk, info, OKM_LENGTH)
    return Derived(salt=salt, prk=prk, okm=okm, key=okm[:32], nonce=okm[32:44])


def aad(keyset: str, fingerprint_hex: str, version: str = "qf1") -> bytes:
    """Spec 5.4: ASCII ``<version>:<KEYSET>:<FINGERPRINT>:``."""
    return f"{version}:{keyset}:{fingerprint_hex}:".encode("ascii")


# --------------------------------------------------------------------------
# X25519 (RFC 7748; spec 5.2)
# --------------------------------------------------------------------------


def x25519(scalar: bytes, u: bytes) -> bytes:
    """X25519 with RFC 7748 clamping, top-bit masking and mod-p reduction
    (OpenSSL does all three). ``cryptography`` refuses a small-order input /
    all-zero result with ``ValueError``; ONLY that refusal becomes 32 zero
    bytes, so the caller's all-zero check covers both behaviours. Any other
    error propagates as the bug it is."""
    if len(scalar) != 32 or len(u) != 32:
        raise ValueError("x25519 needs 32-byte inputs")
    unsupported = False
    try:
        private = X25519PrivateKey.from_private_bytes(scalar)
        public = X25519PublicKey.from_public_bytes(u)
    except UnsupportedAlgorithm:
        unsupported = True
    if unsupported:
        # A FIPS-restricted OpenSSL (or similar) refuses X25519. That is the
        # runtime, not the key entry: fail each value with a clear reason.
        raise Qf1Error(
            "unsupported_runtime",
            "this runtime's cryptography/OpenSSL build does not allow X25519 "
            "(for example a FIPS-restricted OpenSSL), so qf1 secrets cannot be read here",
        )
    try:
        return private.exchange(public)
    except ValueError:
        return bytes(32)


def public_key(private: bytes) -> bytes:
    """X25519(priv, 9)."""
    return x25519(private, _BASE_POINT)


def fingerprint(public: bytes) -> str:
    """Spec 4: lowercase hex of SHA-256(pub)[0:4]."""
    return hashlib.sha256(public).digest()[:4].hex()


# --------------------------------------------------------------------------
# base64url, strict (spec 3.4)
# --------------------------------------------------------------------------


def _b64url_decode_strict(text: str) -> Optional[bytes]:
    """Canonical unpadded base64url, or ``None``. ``urlsafe_b64decode`` alone
    silently drops characters outside the alphabet, so the alphabet, length
    and re-encode checks are all needed."""
    if not text or not _BASE64URL_RE.fullmatch(text) or len(text) % 4 == 1:
        return None
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != text:
        return None  # non-zero trailing bits
    return raw


# --------------------------------------------------------------------------
# Key entries and the keyset env var (spec 6)
# --------------------------------------------------------------------------


def _parse_entry_body(entry: Any, prefix: str) -> Optional[bytes]:
    """``prefix`` + 43 canonical base64url characters -> 32 bytes, or None."""
    if isinstance(entry, str) and entry.startswith(prefix):
        body = entry[len(prefix) :]
        if len(body) == _ENTRY_BODY_LEN:
            raw = _b64url_decode_strict(body)
            if raw is not None and len(raw) == 32:
                return raw
    return None


def parse_private_key_entry(entry: str) -> bytes:
    """``qf1-priv-`` + 43 canonical base64url characters (32 bytes, any value:
    keys are stored unclamped)."""
    raw = _parse_entry_body(entry, PRIVATE_KEY_PREFIX)
    if raw is None:
        raise Qf1Error(
            "invalid_key_entry",
            f'private key entry is not "{PRIVATE_KEY_PREFIX}" followed by '
            f"{_ENTRY_BODY_LEN} canonical base64url characters",
        )
    return raw


def parse_qf2_private_key_entry(entry: str) -> bytes:
    """qf2 spec 6.1: ``qf2-priv-`` + 43 canonical base64url characters, the
    32-byte X-Wing seed (any 32 bytes are a valid seed). Checks form only, so
    it runs on a runtime without X-Wing too."""
    raw = _parse_entry_body(entry, QF2_PRIVATE_KEY_PREFIX)
    if raw is None:
        raise Qf1Error(
            "invalid_key_entry",
            f'private key entry is not "{QF2_PRIVATE_KEY_PREFIX}" followed by '
            f"{_ENTRY_BODY_LEN} canonical base64url characters",
            version="qf2",
        )
    return raw


@dataclass(frozen=True)
class HeldKey:
    """One usable private key. For qf1 ``private`` is the X25519 scalar; for
    qf2 it is the X-Wing seed, expanded once at parse time (qf2 spec 8) into
    ``mlkem`` (the library key object) and ``x25519_private`` (``sk_X``).
    ``public`` is the raw public key the fingerprint is taken over (32 bytes
    for qf1, 1216 for qf2)."""

    private: bytes = field(repr=False)  # never in a repr, log or assertion diff
    public: bytes = b""
    version: str = "qf1"
    mlkem: Any = field(default=None, repr=False, compare=False)
    x25519_private: bytes = field(default=b"", repr=False)

    @property
    def x25519_public(self) -> bytes:
        """``pk_X``: the last 32 bytes of a qf2 public key."""
        return self.public[-32:]


def qf2_key_from_seed(seed: bytes) -> HeldKey:
    """qf2 spec 5.2 key expansion: ``pub = pk_M || X25519(sk_X, 9)``. Needs
    X-Wing (callers check :func:`_xwing.available` first)."""
    expanded = _xwing.expand_seed(seed)
    mlkem_key, pk_m = _xwing.mlkem_key(expanded)
    sk_x = expanded[64:96]
    return HeldKey(
        private=seed,
        public=pk_m + public_key(sk_x),
        version="qf2",
        mlkem=mlkem_key,
        x25519_private=sk_x,
    )


def xwing_decapsulate(key: HeldKey, ct: bytes) -> Tuple[bytes, bytes, bytes]:
    """qf2 spec 5.2 Decapsulate: ``(ss_M, ss_X, ss)``. ``ct_X`` is used as
    transmitted and ``pk_X`` as derived from the seed. ``ss_X`` is 32 zero
    bytes when X25519 refuses a small-order ``ct_X``; the caller checks it."""
    ct_x = ct[_xwing.MLKEM_CIPHERTEXT_LENGTH : _xwing.CIPHERTEXT_LENGTH]
    ss_m = _xwing.mlkem_decapsulate(key.mlkem, ct[: _xwing.MLKEM_CIPHERTEXT_LENGTH])
    ss_x = x25519(key.x25519_private, ct_x)
    return ss_m, ss_x, _xwing.combine(ss_m, ss_x, ct_x, key.x25519_public)


def parse_keyset_env(keyset: str, value: Optional[str]) -> Dict[str, HeldKey]:
    """qf1 spec 6.2 with qf2 spec 6.2 step 4: the env var's value ->
    {fingerprint: key}, keys of both formats in one map.

    Later-format private entries (``qf3-priv-...``) are skipped with one
    warning. On a runtime without X-Wing a ``qf2-priv-`` entry is checked for
    form only and kept "held, not usable": it is left out of the map and of
    the collision check, with no warning (the first qf2 value says what is
    missing). A keyset that holds only skipped entries returns an empty map,
    so a value on it fails ``key_not_held``."""
    if value is None:
        raise Qf1Error("keyset_missing", f"this runtime has no {_name(keyset)}")
    pieces = [p.strip(_ENV_STRIP) for p in value.split(",")]
    entries = [p for p in pieces if p]
    if not entries:
        raise Qf1Error("keyset_missing", f"{_name(keyset)} is set but holds no keys")
    xwing = _xwing.available()
    held: Dict[str, HeldKey] = {}
    skipped: List[str] = []
    for position, entry in enumerate(entries, start=1):
        future = _FUTURE_PRIVATE_ENTRY_RE.fullmatch(entry)
        if future is not None:
            # Position and version prefix only: never any part of the body.
            skipped.append(f"entry {position} ({future.group(1)})")
            continue
        key: Optional[HeldKey] = None
        if entry.startswith(QF2_PRIVATE_KEY_PREFIX):
            seed = _parse_entry_body(entry, QF2_PRIVATE_KEY_PREFIX)
            if seed is None:
                raise Qf1Error(
                    "keyset_invalid", f"{_name(keyset)} entry {position} is not a qf2 private key"
                )
            if not xwing:
                continue  # held, not usable (qf2 spec 6.2)
            key = qf2_key_from_seed(seed)
        else:
            private = _parse_entry_body(entry, PRIVATE_KEY_PREFIX)
            if private is None:
                raise Qf1Error(
                    "keyset_invalid", f"{_name(keyset)} entry {position} is not a qf1 private key"
                )
            key = HeldKey(private=private, public=public_key(private))
        fp = fingerprint(key.public)
        existing = held.get(fp)
        if existing is not None:
            if existing.version == key.version and existing.public == key.public:
                continue  # one key written twice, or clamp-equivalent bytes
            # Includes a qf1 and a qf2 key sharing a fingerprint (qf2 spec 4).
            raise Qf1Error(
                "keyset_invalid", f"{_name(keyset)} holds two different keys with fingerprint {fp}"
            )
        held[fp] = key
    if skipped:
        # One warning per parse; the parsed keyset is cached per env value,
        # so a steady env warns once, not once per read.
        logger.warning(
            "qf1: %s %s %s; skipped",
            _name(keyset),
            ", ".join(skipped),
            "is a later key format" if len(skipped) == 1 else "are later key formats",
        )
    return held


# Decision 33 allows caching a parsed keyset for the life of the process. The
# cache is keyed on the env var's VALUE as well as its name, so a read made
# while the variable was unset (or held something else) never decides a later
# read; failures are not cached at all. One entry per keyset name. The value
# is held only as a SHA-256 digest: the env text (the private entries) is
# never kept here.
_keyset_cache: Dict[str, Tuple[bytes, Dict[str, HeldKey]]] = {}
_keyset_cache_lock = threading.Lock()
KEYSET_CACHE_MAX = 64


def _clear_keyset_cache() -> None:
    with _keyset_cache_lock:
        _keyset_cache.clear()


def _value_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def _held_keys(keyset: str, env: Mapping[str, str]) -> Dict[str, HeldKey]:
    value = env.get(keyset)
    digest = None if value is None else _value_digest(value)
    with _keyset_cache_lock:
        cached = _keyset_cache.get(keyset)
        if cached is not None and cached[0] != digest:
            # Unset, emptied or changed since it was cached: drop it, so a
            # name whose variable is now unset is never held in the cache.
            del _keyset_cache[keyset]
            cached = None
    if cached is not None:
        return cached[1]
    if value is None:
        return parse_keyset_env(keyset, None)  # raises keyset_missing
    held = parse_keyset_env(keyset, value)  # raises for empty / invalid: not cached
    with _keyset_cache_lock:
        # Keyset names are writer-chosen (any valid name can appear in a
        # value), so the cache is bounded; the oldest name is evicted.
        _keyset_cache.pop(keyset, None)
        while len(_keyset_cache) >= KEYSET_CACHE_MAX:
            _keyset_cache.pop(next(iter(_keyset_cache)))
        _keyset_cache[keyset] = (_value_digest(value), held)
    return held


# --------------------------------------------------------------------------
# The ciphertext string (spec 3)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Parsed:
    keyset: str
    fingerprint: str
    # qf1: E, the 32-byte ephemeral public key. qf2: CT, the 1120-byte X-Wing
    # ciphertext (ct_M || ct_X). Either way: what HKDF's salt starts with.
    ephemeral: bytes
    ciphertext_and_tag: bytes
    aad: bytes
    version: str = "qf1"


def _name(keyset: str) -> str:
    """A VALID keyset name as echoed in error text: truncated to 64
    characters. An invalid name is never echoed at all (see ``parse``)."""
    return keyset if len(keyset) <= 64 else keyset[:64] + "..."


def parse(value: str) -> Parsed:
    """qf1 spec 3.5 / qf2 spec 3.5, in order; the first failing step decides
    the class. A value starting ``qf2:`` takes the qf2 rules; anything else
    the qf1 rules, exactly as before qf2 (so ``qf3:`` is unsupported_version
    and ``QF2:`` malformed). A small-order E / ct_X is not rejected here:
    decrypt checks the X25519 result instead (spec 8)."""
    if not isinstance(value, str):
        raise Qf1Error("malformed", "secret value is not a string")
    version = "qf2" if value.startswith("qf2:") else "qf1"
    # 1. version
    if version == "qf1" and not value.startswith("qf1:"):
        if _OTHER_VERSION_RE.match(value):
            raise Qf1Error(
                "unsupported_version", "value uses a newer qf format than this SDK reads"
            )
        raise Qf1Error("malformed", 'value does not start with "qf1:"')
    # 2. exactly four fields; str.split keeps empty and trailing fields
    fields = value.split(":")
    if len(fields) != 4:
        raise Qf1Error(
            "malformed", f"value has {len(fields)} colon-separated fields, expected 4", version
        )
    _version, keyset, fp, payload_text = fields
    # 3. keyset name, before any env lookup
    if not KEYSET_NAME_RE.fullmatch(keyset):
        raise Qf1Error(
            "invalid_keyset_name",
            # Never quoted: whatever a writer put in this field (a pasted key,
            # a plaintext) would otherwise land in errors and logs.
            f"the keyset field ({len(keyset)} characters) is not a valid keyset name "
            "(^QUONFIG_KEYSET(_[A-Z0-9]+)*$)",
            version,
        )
    # 4. fingerprint
    if not _FINGERPRINT_RE.fullmatch(fp):
        raise Qf1Error("malformed", "fingerprint is not 8 lowercase hex characters", version)
    # 5. payload
    payload = _b64url_decode_strict(payload_text)
    if payload is None:
        raise Qf1Error("malformed", "payload is not canonical unpadded base64url", version)
    minimum = QF2_MIN_PAYLOAD if version == "qf2" else MIN_PAYLOAD
    if len(payload) < minimum:
        raise Qf1Error(
            "malformed", f"payload is {len(payload)} bytes, at least {minimum} needed", version
        )
    # 6. top bit of E (qf1) / of ct_X, payload byte 1119 (qf2)
    head = _xwing.CIPHERTEXT_LENGTH if version == "qf2" else 32
    if payload[head - 1] & 0x80:
        what = "X-Wing ciphertext's X25519 part" if version == "qf2" else "ephemeral public key"
        raise Qf1Error("malformed", f"{what} has its top bit set", version)
    # 7.
    return Parsed(
        keyset=keyset,
        fingerprint=fp,
        ephemeral=payload[:head],
        ciphertext_and_tag=payload[head:],
        aad=aad(keyset, fp, version),
        version=version,
    )


# --------------------------------------------------------------------------
# Decrypt (qf1 spec 8, qf2 spec 8)
# --------------------------------------------------------------------------


def decrypt(value: str, env: Optional[Mapping[str, str]] = None) -> str:
    """Decrypt one stored qf1 or qf2 value. ``env`` defaults to
    ``os.environ``; only the variable named by the value's keyset is read.
    Lookup is by keyset, format and fingerprint: a key of the other format
    is never tried."""
    parsed = parse(value)
    version = parsed.version
    where = f"{_name(parsed.keyset)} fingerprint {parsed.fingerprint}"
    if version == "qf2" and not _xwing.available():
        # qf2 spec 8 step 2: before any env var is read.
        raise Qf1Error(
            "unsupported_runtime",
            f"value is encrypted to {where} with a post-quantum key; this needs "
            f"{_xwing.REQUIREMENT} ({_xwing.unavailable_reason()})",
            version,
        )
    lookup_error: Optional[Qf1Error] = None
    held: Dict[str, HeldKey] = {}
    try:
        held = _held_keys(parsed.keyset, os.environ if env is None else env)
    except Qf1Error as e:
        lookup_error = e
    if lookup_error is not None:
        # Name the value's keyset and fingerprint too (spec 9.2), raised
        # outside the except so nothing is chained.
        raise Qf1Error(
            lookup_error.code, f"value is encrypted to {where}; {lookup_error.detail}", version
        )
    key = held.get(parsed.fingerprint)
    if key is None or key.version != version:
        held_list = ", ".join(f"{fp} ({k.version})" for fp, k in sorted(held.items()))
        raise Qf1Error(
            "key_not_held",
            f"value is encrypted to {where}; this runtime holds "
            f"{_name(parsed.keyset)} fingerprints [{held_list}]",
            version,
        )
    if version == "qf2":
        ss_m, ss_x, shared = xwing_decapsulate(key, parsed.ephemeral)
        check = ss_x
        info = QF2_HKDF_INFO
    else:
        shared = x25519(key.private, parsed.ephemeral)
        check = shared
        info = HKDF_INFO
    if not any(check):
        raise Qf1Error(
            "invalid_ephemeral_key",
            "the ephemeral public key gives an all-zero shared secret",
            version,
        )
    d = derive(shared, parsed.ephemeral, key.public, info)
    plaintext_bytes: Optional[bytes] = None
    try:
        plaintext_bytes = AESGCM(d.key).decrypt(d.nonce, parsed.ciphertext_and_tag, parsed.aad)
    except InvalidTag:
        pass
    if plaintext_bytes is None:
        raise Qf1Error("decrypt_failed", f"authentication failed for a value on {where}", version)
    text: Optional[str] = None
    try:
        text = plaintext_bytes.decode("utf-8")  # strict: no replacement, BOM kept
    except UnicodeDecodeError:
        pass
    if text is None:
        raise Qf1Error("decrypt_failed", "the decrypted value is not valid UTF-8", version)
    return text
