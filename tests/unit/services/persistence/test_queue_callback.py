"""The cipher of the queue's callback tokens."""

from __future__ import annotations

import pytest
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from services.persistence.queue_callback import queue_callback_cipher


def test_the_cipher_encrypts_with_the_first_key_and_decrypts_with_any(monkeypatch):
    current, older = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setenv("INDEXING_SECRETS_KEY", f" {current} , {older},")

    cipher = queue_callback_cipher()

    assert Fernet(current).decrypt(cipher.encrypt(b"token")) == b"token"
    assert cipher.decrypt(Fernet(older).encrypt(b"token")) == b"token"


@pytest.mark.parametrize("value", [None, " , ", "not-a-key"])
def test_the_cipher_refuses_what_the_startup_refuses(monkeypatch, value):
    """One reader for both, so the startup can't accept keys the cipher then fails on."""
    if value is None:
        monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)
    else:
        monkeypatch.setenv("INDEXING_SECRETS_KEY", value)

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY"):
        queue_callback_cipher()


def test_the_cipher_reads_its_keys_where_the_startup_does(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("INDEXING_SECRETS_KEY", "unused")
    monkeypatch.setattr("services.persistence.queue_callback.indexing_secrets_keys", lambda: [key])

    assert Fernet(key).decrypt(queue_callback_cipher().encrypt(b"token")) == b"token"
