"""Encryption for stored test account credentials.

Credentials a user saves for their own site's test account are stored
encrypted at rest with Fernet (AES in CBC mode with HMAC), from the
cryptography library. The key comes from the WATCHDOG_SECRET_KEY
environment variable and never lives in code or in the database.

Key handling: a value that is already a valid Fernet key is used as
is. Any other non empty value is treated as a passphrase and stretched
with SHA 256 into a Fernet key, so an operator can set a plain secret
in the host's environment settings.

When no key is set, credentials_available() is False and the app
refuses to store credentials at all, with a clear message, rather than
falling back to plaintext. That refusal is deliberate.
"""
import base64
import hashlib
import os


def _fernet():
    key_value = os.environ.get("WATCHDOG_SECRET_KEY", "").strip()
    if not key_value:
        return None
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    try:
        return Fernet(key_value.encode("utf-8"))
    except Exception:
        digest = hashlib.sha256(key_value.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def credentials_available():
    """True when a secret key is configured and encryption can run."""
    return _fernet() is not None


def encrypt_credential(plaintext):
    """Encrypt one credential string. Raises RuntimeError when no key
    is configured, so callers can never store plaintext by accident."""
    fernet = _fernet()
    if fernet is None:
        raise RuntimeError(
            "WATCHDOG_SECRET_KEY is not set, so credentials cannot be stored")
    return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_credential(ciphertext):
    fernet = _fernet()
    if fernet is None or not ciphertext:
        return ""
    try:
        return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""
