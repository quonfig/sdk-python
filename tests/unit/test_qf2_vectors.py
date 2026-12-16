"""qf2 known-answer vectors (spec ``project/plans/secrets-qf2-spec.md`` section 14).

Reads ``tests/secrets/qf2-vectors.json`` from the sibling integration-test-data
checkout, the same way ``test_qf1_vectors.py`` reads the qf1 file. Every key in
it is a TEST KEY.

Covered: the X-Wing draft's three vectors, every keyset key's expansion, every
``positive`` case with its intermediates, every ``decryptOnly`` case, every
``negative`` case with its exact error class, and the reader-side
``keyEntryCases`` (``privateKeyEntry`` and ``envValue``). ``publicKeyEntry``
and ``writerCases`` are for writers and qfg-verify; the SDK never writes.

``unsupported_runtime`` cannot be a vector (spec 14): it is tested here by
forcing the once-per-process capability probe to say no.

Two strings in this file are qf1 values (``qf1-value-in-mixed-keyset``,
``qf1-value-fingerprint-names-a-qf2-key``); the reader dispatches on the
prefix, so they go through the same ``decrypt`` call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from quonfig import QuonfigDecryptionError, _xwing
from quonfig import _qf1 as secrets

VECTORS_PATH = (
    Path(__file__).resolve().parents[3]
    / "integration-test-data"
    / "tests"
    / "secrets"
    / "qf2-vectors.json"
)


def _load() -> Dict[str, Any]:
    if not VECTORS_PATH.exists():
        pytest.fail(
            f"qf2 vectors not found at {VECTORS_PATH}: check out integration-test-data "
            "(v2026.12.16.1 or later) next to sdk-python"
        )
    return json.loads(VECTORS_PATH.read_text(encoding="ascii"))


V = _load()
POSITIVE: List[Dict[str, Any]] = V["positive"]
DECRYPT_ONLY: List[Dict[str, Any]] = V["decryptOnly"]
NEGATIVE: List[Dict[str, Any]] = V["negative"]
KEY_ENTRY = [c for c in V["keyEntryCases"] if c["kind"] in ("privateKeyEntry", "envValue")]
KEYS = [k for ks in V["keysets"] for k in ks["keys"]]

requires_xwing = pytest.mark.skipif(
    not _xwing.available(),
    reason=f"this runtime cannot perform X-Wing: {_xwing.unavailable_reason()}",
)


def _ids(cases: List[Dict[str, Any]]) -> List[str]:
    return [c["name"] for c in cases]


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    """Each case passes its env explicitly; the process env must not change,
    and no parsed keyset may leak between a forced-probe test and the rest."""

    def snap() -> Dict[str, str]:
        return {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}

    before = snap()
    secrets._clear_keyset_cache()
    yield
    _xwing._force_available(None)
    secrets._clear_keyset_cache()
    assert snap() == before


@pytest.fixture
def no_xwing() -> Iterator[None]:
    """Make the capability probe say no, as on a runtime without ML-KEM."""
    _xwing._force_available(False)
    secrets._clear_keyset_cache()
    yield
    _xwing._force_available(None)
    secrets._clear_keyset_cache()


def test_vector_file_shape() -> None:
    assert V["format"] == "qf2"
    c = V["constants"]
    assert c["hkdfInfoHex"] == secrets.QF2_HKDF_INFO.hex()
    assert c["okmLength"] == secrets.OKM_LENGTH
    assert c["xwingLabelHex"] == _xwing.XWING_LABEL.hex()
    assert c["publicKeyLength"] == _xwing.PUBLIC_KEY_LENGTH
    assert c["kemCiphertextLength"] == _xwing.CIPHERTEXT_LENGTH
    assert c["minPayloadLength"] == secrets.QF2_MIN_PAYLOAD
    assert c["privateKeyPrefix"] == secrets.QF2_PRIVATE_KEY_PREFIX
    # Spec 14 counts: a truncated file must not make the tests vacuous.
    assert len(V["xwingChecks"]) == 3
    assert len(POSITIVE) == 7
    assert len(DECRYPT_ONLY) == 4
    assert len(NEGATIVE) == 25
    assert sum(1 for n in NEGATIVE if n["mustReject"]) == 11
    assert len(V["keyEntryCases"]) == 22
    assert len(KEY_ENTRY) == 14


# --------------------------------------------------------------------------
# X-Wing (spec 5.2)
# --------------------------------------------------------------------------


@requires_xwing
@pytest.mark.parametrize("check", V["xwingChecks"], ids=["draft-1", "draft-2", "draft-3"])
def test_xwing_draft_vectors(check: Dict[str, Any]) -> None:
    key = secrets.qf2_key_from_seed(bytes.fromhex(check["seedHex"]))
    assert key.public.hex() == check["publicKeyHex"]
    _, _, ss = secrets.xwing_decapsulate(key, bytes.fromhex(check["ciphertextHex"]))
    assert ss.hex() == check["sharedSecretHex"]


@requires_xwing
@pytest.mark.parametrize("key", KEYS, ids=[k["label"] for k in KEYS])
def test_keyset_keys(key: Dict[str, Any]) -> None:
    if key["version"] == "qf1":
        private = secrets.parse_private_key_entry(key["privateKeyEntry"])
        assert private.hex() == key["privateKeyHex"]
        public = secrets.public_key(private)
    else:
        seed = secrets.parse_qf2_private_key_entry(key["privateKeyEntry"])
        assert seed.hex() == key["privateKeyHex"]
        assert _xwing.expand_seed(seed).hex() == key["expandedSeedHex"]
        public = secrets.qf2_key_from_seed(seed).public
    assert public.hex() == key["publicKeyHex"]
    assert secrets.fingerprint(public) == key["fingerprint"]


# --------------------------------------------------------------------------
# positive / decryptOnly
# --------------------------------------------------------------------------


@requires_xwing
@pytest.mark.parametrize("case", POSITIVE, ids=_ids(POSITIVE))
def test_positive_intermediates(case: Dict[str, Any]) -> None:
    seed = secrets.parse_qf2_private_key_entry(case["recipientPrivateKeyEntry"])
    key = secrets.qf2_key_from_seed(seed)
    assert key.public.hex() == case["recipientPublicKeyHex"]
    assert secrets.fingerprint(key.public) == case["fingerprint"]

    parsed = secrets.parse(case["ciphertext"])
    assert parsed.version == "qf2"
    assert parsed.keyset == case["keyset"]
    assert parsed.fingerprint == case["fingerprint"]
    assert parsed.ephemeral.hex() == case["kemCiphertextHex"]

    ss_m, ss_x, ss = secrets.xwing_decapsulate(key, parsed.ephemeral)
    assert ss_m.hex() == case["mlkemSharedSecretHex"]
    assert ss_x.hex() == case["x25519SharedSecretHex"]
    assert ss.hex() == case["sharedSecretHex"]

    d = secrets.derive(ss, parsed.ephemeral, key.public, secrets.QF2_HKDF_INFO)
    assert len(d.salt) == 2336
    assert hashlib.sha256(d.salt).hexdigest() == case["hkdfSaltSha256Hex"]
    assert secrets.QF2_HKDF_INFO.hex() == case["hkdfInfoHex"]
    assert d.prk.hex() == case["prkHex"]
    assert d.okm.hex() == case["okmHex"]
    assert d.key.hex() == case["aesKeyHex"]
    assert d.nonce.hex() == case["nonceHex"]

    assert parsed.aad.decode("ascii") == case["aadAscii"]
    assert parsed.aad.hex() == case["aadHex"]
    plaintext = bytes.fromhex(case["plaintextHex"])
    assert plaintext == case["plaintext"].encode("utf-8")
    ct_and_tag = AESGCM(d.key).encrypt(d.nonce, plaintext, parsed.aad)
    assert ct_and_tag.hex() == case["ciphertextAndTagHex"]
    assert parsed.ciphertext_and_tag == ct_and_tag
    payload = parsed.ephemeral + ct_and_tag
    assert hashlib.sha256(payload).hexdigest() == case["payloadSha256Hex"]


@requires_xwing
@pytest.mark.parametrize("case", POSITIVE, ids=_ids(POSITIVE))
def test_positive_decrypts(case: Dict[str, Any]) -> None:
    assert secrets.decrypt(case["ciphertext"], env=V["positiveEnv"]) == case["plaintext"]


@requires_xwing
@pytest.mark.parametrize("case", DECRYPT_ONLY, ids=_ids(DECRYPT_ONLY))
def test_decrypt_only(case: Dict[str, Any]) -> None:
    out = secrets.decrypt(case["ciphertext"], env=case["env"])
    assert out == case["plaintext"]
    assert out.encode("utf-8").hex() == case["plaintextHex"]


# --------------------------------------------------------------------------
# negative
# --------------------------------------------------------------------------


@requires_xwing
@pytest.mark.parametrize("case", NEGATIVE, ids=_ids(NEGATIVE))
def test_negative_fails_with_exact_class(case: Dict[str, Any]) -> None:
    with pytest.raises(QuonfigDecryptionError) as info:
        secrets.decrypt(case["ciphertext"], env=case["env"])
    err = info.value
    assert isinstance(err, secrets.Qf1Error)
    assert err.code == case["expectedError"], str(err)
    # A qf2 value fails with a "qf2 " message; everything else (a qf1 value,
    # "qf3:", "QF2:") takes the qf1 path, as before qf2 existed.
    prefix = "qf2" if case["ciphertext"].startswith("qf2:") else "qf1"
    assert str(err).startswith(f"{prefix} {case['expectedError']}: "), str(err)


def test_must_reject_cases_present() -> None:
    must = {n["name"] for n in NEGATIVE if n["mustReject"]}
    for name in (
        "version-uppercase",
        "kem-ct-top-bit-set",
        "kem-ct-x25519-zero",
        "kem-ct-x25519-one",
        "kem-ct-x25519-p",
        "trial-decryption-fingerprint-zero",
        "keyset-cross-format-fingerprint-collision",
        "keyset-bad-qf2-entry-next-to-good",
        "keyset-qf2-pub-entry",
    ):
        assert name in must


@requires_xwing
def test_key_not_held_lists_held_fingerprints_with_their_format() -> None:
    case = next(n for n in NEGATIVE if n["name"] == "fingerprint-names-a-qf1-key")
    with pytest.raises(secrets.Qf1Error) as info:
        secrets.decrypt(case["ciphertext"], env=case["env"])
    msg = str(info.value)
    assert msg.startswith("qf2 key_not_held: value is encrypted to QUONFIG_KEYSET_TEST_MIXED ")
    assert "b3f48931 (qf1)" in msg and "b0e76c9b (qf2)" in msg


@requires_xwing
def test_qf1_value_never_tries_a_qf2_key() -> None:
    case = next(n for n in NEGATIVE if n["name"] == "qf1-value-fingerprint-names-a-qf2-key")
    with pytest.raises(secrets.Qf1Error) as info:
        secrets.decrypt(case["ciphertext"], env=case["env"])
    assert str(info.value).startswith("qf1 key_not_held: ")


# --------------------------------------------------------------------------
# keyEntryCases (reader side)
# --------------------------------------------------------------------------


@requires_xwing
@pytest.mark.parametrize("case", KEY_ENTRY, ids=_ids(KEY_ENTRY))
def test_key_entry_cases(case: Dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    if case["kind"] == "privateKeyEntry":
        if "expectedError" in case:
            with pytest.raises(secrets.Qf1Error) as info:
                secrets.parse_qf2_private_key_entry(case["input"])
            assert info.value.code == case["expectedError"]
        else:
            assert secrets.parse_qf2_private_key_entry(case["input"]).hex() == case["expectedHex"]
        return

    if "expectedError" in case:
        with pytest.raises(secrets.Qf1Error) as info:
            secrets.parse_keyset_env(case["keyset"], case["input"])
        assert info.value.code == case["expectedError"]
        return
    with caplog.at_level(logging.WARNING, logger="quonfig._qf1"):
        held = secrets.parse_keyset_env(case["keyset"], case["input"])
    assert sorted(held) == sorted(case["expectedFingerprints"])
    warnings = [r for r in caplog.records if r.name == "quonfig._qf1"]
    skipped = case.get("expectedSkipped", [])
    if not skipped:
        assert warnings == []
        return
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert case["keyset"] in msg
    for s in skipped:
        assert f"entry {s['position']} ({s['version']})" in msg
    for piece in case["input"].split(","):
        body = piece.strip(" \t\r\n").partition("-priv-")[2]
        if body:
            assert body[:8] not in msg


# --------------------------------------------------------------------------
# A runtime without X-Wing (spec 6.2 last paragraph, 8 step 2, 9.4)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", POSITIVE, ids=_ids(POSITIVE))
def test_no_xwing_qf2_value_is_unsupported_runtime(case: Dict[str, Any], no_xwing: None) -> None:
    reads: List[str] = []

    class Spy(dict):  # type: ignore[type-arg]
        def get(self, k: str, default: Any = None) -> Any:
            reads.append(k)
            return super().get(k, default)

        def __getitem__(self, k: str) -> Any:
            reads.append(k)
            return super().__getitem__(k)

    with pytest.raises(secrets.Qf1Error) as info:
        secrets.decrypt(case["ciphertext"], env=Spy(V["positiveEnv"]))
    err = info.value
    assert err.code == "unsupported_runtime"
    msg = str(err)
    assert msg.startswith("qf2 unsupported_runtime: value is encrypted to ")
    assert f"{case['keyset']} fingerprint {case['fingerprint']}" in msg
    # Names what is missing and the version that has it (spec 9.2).
    assert "cryptography 50" in msg and "ML-KEM-768" in msg
    # No env var is read (spec 8 step 2).
    assert reads == []


def test_no_xwing_parse_errors_still_come_first(no_xwing: None) -> None:
    # Step 1 (parse) runs before the capability check.
    for name in ("trailing-colon", "kem-ct-top-bit-set", "payload-one-byte-short"):
        case = next(n for n in NEGATIVE if n["name"] == name)
        with pytest.raises(secrets.Qf1Error) as info:
            secrets.decrypt(case["ciphertext"], env=case["env"])
        assert info.value.code == case["expectedError"]


def test_no_xwing_qf2_entry_is_held_not_usable(
    no_xwing: None, caplog: pytest.LogCaptureFixture
) -> None:
    # A qf1 value on a keyset that also holds a qf2 entry decrypts normally,
    # and the qf2 entry draws no warning.
    case = next(c for c in DECRYPT_ONLY if c["name"] == "qf1-value-in-mixed-keyset")
    with caplog.at_level(logging.WARNING, logger="quonfig._qf1"):
        assert secrets.decrypt(case["ciphertext"], env=case["env"]) == case["plaintext"]
    assert [r for r in caplog.records if r.name == "quonfig._qf1"] == []
    mixed = next(c for c in KEY_ENTRY if c["name"] == "env-mixed")
    held = secrets.parse_keyset_env(mixed["keyset"], mixed["input"])
    assert sorted(held) == ["b3f48931"]  # the qf1 key only


def test_no_xwing_still_checks_the_form_of_a_qf2_entry(no_xwing: None) -> None:
    for name in ("env-qf2-short-body", "env-qf2-non-canonical-body"):
        case = next(c for c in KEY_ENTRY if c["name"] == name)
        with pytest.raises(secrets.Qf1Error) as info:
            secrets.parse_keyset_env(case["keyset"], case["input"])
        assert info.value.code == "keyset_invalid"


def test_no_xwing_cross_format_collision_is_not_detected(no_xwing: None) -> None:
    # Held-not-usable entries are left out of the collision check (6.2): the
    # qf1 key of the colliding pair is held on its own.
    case = next(c for c in KEY_ENTRY if c["name"] == "env-cross-format-collision")
    held = secrets.parse_keyset_env(case["keyset"], case["input"])
    assert len(held) == 1
    (key,) = held.values()
    assert key.version == "qf1"


def test_capability_probe_runs_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[int] = []
    real = _xwing._probe

    def counting() -> Any:
        calls.append(1)
        return real()

    monkeypatch.setattr(_xwing, "_probe", counting)
    monkeypatch.setattr(_xwing, "_probed", None)
    first = _xwing.available()
    for _ in range(5):
        assert _xwing.available() is first
    assert len(calls) == 1


def test_probe_reports_a_missing_mlkem(monkeypatch: pytest.MonkeyPatch) -> None:
    # A cryptography build whose backend has no ML-KEM raises
    # UnsupportedAlgorithm from from_seed_bytes: the probe says no, with a
    # reason, and does not raise.
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import mlkem

    def refuse(data: bytes) -> Any:
        raise UnsupportedAlgorithm("ML-KEM-768 is not supported by this backend")

    monkeypatch.setattr(mlkem.MLKEM768PrivateKey, "from_seed_bytes", staticmethod(refuse))
    ok, reason = _xwing._probe()
    assert ok is False
    assert "ML-KEM-768" in reason


def test_qf2_error_survives_pickle_with_its_prefix() -> None:
    import copy
    import pickle

    err = secrets.Qf1Error("unsupported_runtime", "detail", "qf2")
    for clone in (pickle.loads(pickle.dumps(err)), copy.deepcopy(err)):
        assert isinstance(clone, secrets.Qf1Error)
        assert str(clone) == "qf2 unsupported_runtime: detail"
        assert clone.code == "unsupported_runtime" and clone.version == "qf2"


@requires_xwing
def test_resolver_decrypts_qf2_and_names_the_config_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Through the resolver: a qf2 failure keeps its "qf2 " prefix and gains
    # the config key (the generated ITD suite covers the success path too).
    from quonfig.resolver import Resolver
    from quonfig.types import Value

    case = POSITIVE[0]
    for k, v in V["positiveEnv"].items():
        monkeypatch.setenv(k, v)
    r = Resolver(None)  # type: ignore[arg-type]  # a secret needs no store
    assert (
        r._resolve_secret(Value(type="string", value=case["ciphertext"]), "k") == case["plaintext"]
    )
    monkeypatch.delenv(case["keyset"])
    with pytest.raises(secrets.Qf1Error) as info:
        r._resolve_secret(Value(type="string", value=case["ciphertext"]), "k")
    assert str(info.value).startswith("qf2 keyset_missing: ")
    assert str(info.value).endswith("(config 'k')")
