"""qf1 fixes from the second independent validation (qfg-8seuf.10).

Errors survive pickle / copy; the keyset cache holds no env text; a
secret's value type must be string; no plaintext is kept in module or client
state after a read; a ``secrets/`` file that is not UTF-8 warns with its path
and error type only.
"""

from __future__ import annotations

import copy
import gc
import json
import logging
import pickle
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from quonfig import QuonfigDecryptionError
from quonfig import _qf1 as qf1
from quonfig.datadir import load_datadir

from .test_qf1_hardening import ENV, _client, _doc
from .test_qf1_secrets import RuntimeKey
from .test_qf1_vectors import NEGATIVE, POSITIVE, V, _env_unchanged  # noqa: F401

SHORT = POSITIVE[0]


@pytest.fixture(autouse=True)
def _cold_cache() -> Iterator[None]:
    qf1._clear_keyset_cache()
    yield
    qf1._clear_keyset_cache()


# --------------------------------------------------------------------------
# 1. errors round-trip through pickle, copy and deepcopy
# --------------------------------------------------------------------------


def _errors() -> List[QuonfigDecryptionError]:
    out: List[QuonfigDecryptionError] = []
    for case in NEGATIVE[:6] + [n for n in NEGATIVE if n["expectedError"] == "key_not_held"][:1]:
        try:
            qf1.decrypt(case["ciphertext"], env=case["env"])
        except QuonfigDecryptionError as e:
            out.append(e)
    out.append(QuonfigDecryptionError("plain", code="decrypt_with_unsupported"))
    out.append(QuonfigDecryptionError("no code"))
    return out


@pytest.mark.parametrize(
    "roundtrip",
    [
        lambda e: pickle.loads(pickle.dumps(e)),
        lambda e: pickle.loads(pickle.dumps(e, protocol=0)),
        copy.copy,
        copy.deepcopy,
    ],
    ids=["pickle", "pickle-p0", "copy", "deepcopy"],
)
def test_errors_round_trip(roundtrip: Any) -> None:
    errors = _errors()
    assert len(errors) == 9
    for e in errors:
        r = roundtrip(e)
        assert type(r) is type(e)
        assert isinstance(r, QuonfigDecryptionError)
        assert str(r) == str(e)
        assert r.code == e.code
        assert r.args == e.args
        if isinstance(e, qf1.Qf1Error):
            assert r.detail == e.detail


def test_client_raised_error_pickles(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client([_doc("s", {"type": "string", "value": SHORT["ciphertext"]}, "secret")])
    with pytest.raises(QuonfigDecryptionError) as info:
        c.get_string("s")
    r = pickle.loads(pickle.dumps(info.value))
    assert r.code == "keyset_missing" and str(r) == str(info.value)


# --------------------------------------------------------------------------
# 2. the keyset cache holds no env text
# --------------------------------------------------------------------------


def _walk(obj: Any, seen: set) -> Iterator[Any]:
    if id(obj) in seen:
        return
    seen.add(id(obj))
    yield obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(k, seen)
            yield from _walk(v, seen)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            yield from _walk(v, seen)
    elif hasattr(obj, "__dataclass_fields__") and not isinstance(obj, type):
        for name in obj.__dataclass_fields__:
            yield from _walk(getattr(obj, name), seen)


def test_keyset_cache_holds_no_env_entry_text() -> None:
    env = dict(V["positiveEnv"])
    for case in POSITIVE:
        assert qf1.decrypt(case["ciphertext"], env=env) == case["plaintext"]
    assert len(qf1._keyset_cache) == 3
    forbidden: List[str] = []
    for value in env.values():
        forbidden.append(value)
        for piece in value.split(","):
            piece = piece.strip(" \t\r\n")
            if piece:
                forbidden += [piece, piece[len("qf1-priv-") :]]
    blob = repr(qf1._keyset_cache)
    for item in _walk(qf1._keyset_cache, set()):
        if isinstance(item, (str, bytes)):
            text = item if isinstance(item, str) else item.decode("latin-1")
            for f in forbidden:
                assert f not in text
    for f in forbidden:
        assert f not in blob


# --------------------------------------------------------------------------
# 4. a secret's value type must be string, even with a valid qf1 value
# --------------------------------------------------------------------------


@pytest.mark.parametrize("vtype", ["int", "json", "double", "bool", "string_list"])
def test_valid_qf1_value_under_a_non_string_type_fails(
    monkeypatch: pytest.MonkeyPatch, vtype: str
) -> None:
    monkeypatch.setenv(SHORT["keyset"], V["positiveEnv"][SHORT["keyset"]])
    c = _client([_doc("s", {"type": vtype, "value": SHORT["ciphertext"]}, "secret")])
    with pytest.raises(QuonfigDecryptionError) as info:
        c.get("s")
    assert info.value.code == "malformed"
    assert SHORT["plaintext"] not in str(info.value)


# --------------------------------------------------------------------------
# 5. no plaintext retained in module or client state after a read
# --------------------------------------------------------------------------


def test_plaintext_not_retained_after_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import quonfig.resolver as resolver_mod

    key = RuntimeKey()
    monkeypatch.setenv("QUONFIG_KEYSET_RETAIN", key.entry)
    plaintext = "retained-sentinel-" + key.fp
    ct = key.seal("QUONFIG_KEYSET_RETAIN", plaintext.encode())
    c = _client([_doc("s", {"type": "string", "value": ct, "confidential": True}, "secret")])
    got = c.get_string("s")
    assert got == plaintext
    del got
    c.get_string_details("s")
    c.evaluate_details("s")
    gc.collect()
    roots: Dict[str, Any] = {
        "qf1 module": vars(qf1),
        "resolver module": vars(resolver_mod),
        "client": vars(c),
        "store": vars(c._store),
    }
    for label, root in roots.items():
        for item in _walk(root, set()):
            if isinstance(item, str):
                assert plaintext not in item, label
            elif isinstance(item, (bytes, bytearray)):
                assert plaintext.encode() not in item, label


# --------------------------------------------------------------------------
# 6. a non-UTF-8 file in secrets/ warns with path and type only
# --------------------------------------------------------------------------


def test_secrets_file_that_is_not_utf8_warns_path_and_type_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    base = tmp_path / "ws"
    (base / "configs").mkdir(parents=True)
    (base / "secrets").mkdir()
    (base / "quonfig.json").write_text(json.dumps({"environments": [ENV]}))
    (base / "configs" / "ok.json").write_text(
        json.dumps(_doc("ok", {"type": "string", "value": "v"}))
    )
    bad = base / "secrets" / "bad.json"
    bad.write_bytes(b'{"key": "x", "value": "SECRET-\xff\xfe-BYTES"}')
    with caplog.at_level(logging.WARNING, logger="quonfig.datadir"):
        env = load_datadir(str(base), ENV)
    assert [c.key for c in env.configs] == ["ok"]
    msgs = [r.getMessage() for r in caplog.records if "bad.json" in r.getMessage()]
    assert msgs == [f"Failed to load {bad}: UnicodeDecodeError"]
    assert "0xff" not in caplog.text and "SECRET" not in caplog.text
