"""Encryption for callback credentials in the durable indexing queue."""

from core.config.indexing_backend import indexing_secrets_keys
from cryptography.fernet import Fernet, MultiFernet


def queue_callback_cipher() -> MultiFernet:
    """Encrypt with the first dedicated key and decrypt with all configured keys."""
    return MultiFernet([Fernet(key) for key in indexing_secrets_keys()])
