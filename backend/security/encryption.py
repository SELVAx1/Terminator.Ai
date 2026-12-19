"""Symmetric encryption for Credential Vault secrets and cryptographic hashing helpers."""

import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken


class TokenEncryptionError(RuntimeError):
    """Raised when encryption/decryption configuration or ciphertext is invalid."""


class TokenEncryptor:
    """Encrypts and decrypts vault credentials using Fernet symmetric authenticated encryption."""

    def __init__(self, key: str) -> None:
        if not key or key.startswith("REPLACE_WITH"):
            raise TokenEncryptionError(
                "TOKEN_ENCRYPTION_KEY is missing or unconfigured. Generate a valid Fernet key."
            )
        try:
            self._fernet = Fernet(key.encode("utf-8"))
        except Exception as exc:
            raise TokenEncryptionError("Invalid TOKEN_ENCRYPTION_KEY format.") from exc

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            raise ValueError("Cannot encrypt an empty secret.")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise TokenEncryptionError("Failed to decrypt vault credential secret.") from exc

    def encrypt_bytes(self, plaintext: bytes) -> bytes:
        if not plaintext:
            raise ValueError("Cannot encrypt empty bytes.")
        return self._fernet.encrypt(plaintext)

    def decrypt_bytes(self, ciphertext: bytes) -> bytes:
        try:
            return self._fernet.decrypt(ciphertext)
        except InvalidToken as exc:
            raise TokenEncryptionError("Failed to decrypt encrypted profile archive.") from exc


def hash_identifier(value: str, salt: str = "terminator-id-v1") -> str:
    """Create a deterministic normalized SHA-256 hash for emails/identifiers."""
    normalized = value.strip().lower()
    return hmac.new(salt.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def sha256_text(value: str) -> str:
    """Return hex SHA-256 digest of arbitrary text."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
