# AUTO-GENERATED from integration-test-data/tests/eval-qf2/secrets_qf2.yaml. DO NOT EDIT.
# Regenerate with:
#   cd integration-test-data/generators && npm run generate -- --target=python --with=qf2
# Source: integration-test-data/generators/src/targets/python.ts

from __future__ import annotations

import base64
import hashlib
import os

from quonfig import Quonfig

from .qf2_runtime import xwing_available

DATADIR = os.path.join(
    os.path.dirname(__file__),
    "../../../integration-test-data/data/integration-tests",
)


def _qf1_test_keyset(*labels: str) -> str:
    entries = []
    for label in labels:
        digest = hashlib.sha256(("qf1 test vector private key: " + label).encode("utf-8")).digest()
        entries.append("qf1-priv-" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"))
    return ",".join(entries)


def _qf2_test_keyset(*labels: str) -> str:
    entries = []
    for label in labels:
        if label.startswith("qf2:"):
            seed = ("quonfig qf2 test vector: key " + label[4:] + " #0").encode("utf-8")
            prefix = "qf2-priv-"
        else:
            seed = ("qf1 test vector private key: " + label).encode("utf-8")
            prefix = "qf1-priv-"
        digest = hashlib.sha256(seed).digest()
        entries.append(prefix + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"))
    return ",".join(entries)


# decrypts a qf2 secret on a keyset holding a qf1 and a qf2 key
def test_decrypts_a_qf2_secret_on_a_keyset_holding_a_qf1_and_a_qf2_key() -> None:
    if xwing_available():
        env_backup: dict[str, str | None] = {}
        env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
        os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
        env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
        os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
        env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
        os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
        env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
        os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
            "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
        )
        env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
        os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
            "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
        )
        try:
            c = Quonfig(
                datadir=DATADIR, environment="Production", on_init_failure="return_zero_value"
            )
            c.init()
            result = c.get_string("qf2.secret.mixed", default="DEFAULT")
            assert result == "sk_test_mixed_keyset_value"
        finally:
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    else:
        env_backup: dict[str, str | None] = {}
        env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
        os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
        env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
        os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
        env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
        os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
        env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
        os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
            "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
        )
        env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
        os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
            "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
        )
        try:
            c = Quonfig(
                datadir=DATADIR, environment="Production", on_init_failure="return_zero_value"
            )
            c.init()
            result = c.get_string("qf2.secret.mixed", default="DEFAULT")
            assert result == "DEFAULT"
        finally:
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


# decrypts a qf1 secret on a keyset that also holds a qf2 key, on every runtime
def test_decrypts_a_qf1_secret_on_a_keyset_that_also_holds_a_qf2_key_on_every_runtime() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.mixed.legacy", default="DEFAULT")
        assert result == "qf1 value, mixed keyset"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# qf2 secret whose fingerprint names the keyset's qf1 key returns the default
def test_qf2_secret_whose_fingerprint_names_the_keyset_s_qf1_key_returns_the_default() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.names.legacy", default="DEFAULT")
        assert result == "DEFAULT"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# qf1 secret whose fingerprint names the keyset's qf2 key returns the default
def test_qf1_secret_whose_fingerprint_names_the_keyset_s_qf2_key_returns_the_default() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.legacy.names.pq", default="DEFAULT")
        assert result == "DEFAULT"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# qf2 secret on a keyset that holds only a qf1 key returns the default
def test_qf2_secret_on_a_keyset_that_holds_only_a_qf1_key_returns_the_default() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.keyset.legacy.only", default="DEFAULT")
        assert result == "DEFAULT"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# secret in a later format (qf3) returns the default
def test_secret_in_a_later_format_qf3_returns_the_default() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.future.version", default="DEFAULT")
        assert result == "DEFAULT"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# qf2 secret whose X25519 ciphertext has the top bit set is refused
def test_qf2_secret_whose_x25519_ciphertext_has_the_top_bit_set_is_refused() -> None:
    env_backup: dict[str, str | None] = {}
    env_backup["QUONFIG_KEYSET"] = os.environ.get("QUONFIG_KEYSET")
    os.environ["QUONFIG_KEYSET"] = _qf1_test_keyset("QUONFIG_KEYSET/1")
    env_backup["QUONFIG_KEYSETX"] = os.environ.get("QUONFIG_KEYSETX")
    os.environ["QUONFIG_KEYSETX"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST"] = os.environ.get("QUONFIG_KEYSET_TEST")
    os.environ["QUONFIG_KEYSET_TEST"] = _qf1_test_keyset("QUONFIG_KEYSET_TEST/1")
    env_backup["QUONFIG_KEYSET_TEST_MIXED"] = os.environ.get("QUONFIG_KEYSET_TEST_MIXED")
    os.environ["QUONFIG_KEYSET_TEST_MIXED"] = _qf2_test_keyset(
        "QUONFIG_KEYSET_TEST/1", "qf2:QUONFIG_KEYSET_TEST_MIXED key 2"
    )
    env_backup["QUONFIG_KEYSET_TEST_PROD"] = os.environ.get("QUONFIG_KEYSET_TEST_PROD")
    os.environ["QUONFIG_KEYSET_TEST_PROD"] = _qf1_test_keyset(
        "QUONFIG_KEYSET_TEST_PROD/new", "QUONFIG_KEYSET_TEST_PROD/old"
    )
    try:
        c = Quonfig(datadir=DATADIR, environment="Production", on_init_failure="return_zero_value")
        c.init()
        result = c.get_string("qf2.secret.kem.top.bit", default="DEFAULT")
        assert result == "DEFAULT"
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
