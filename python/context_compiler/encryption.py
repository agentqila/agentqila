"""End-to-end encryption for AgentQila data.

Encrypts content at rest (database) and in transit using AES-256-GCM.
Key management via environment variable CC_ENCRYPTION_KEY or explicit key.

Usage:
    from context_compiler.encryption import EncryptionManager

    em = EncryptionManager()  # uses CC_ENCRYPTION_KEY env var

    # Encrypt before storing
    encrypted = em.encrypt("sensitive user message")

    # Decrypt when reading
    original = em.decrypt(encrypted)

    # Generate a new key
    key = EncryptionManager.generate_key()
    print(f"Set CC_ENCRYPTION_KEY={key}")
"""
from __future__ import annotations
import hashlib
import logging
import os
import secrets
from typing import Optional

logger = logging.getLogger("context_compiler.encryption")

# Try Rust implementation first (AES-256-GCM, fastest)
_rust_available = False
try:
    from context_compiler._core import encrypt as _rust_encrypt, decrypt as _rust_decrypt
    _rust_available = True
except ImportError:
    pass

# Python fallback using cryptography library
_python_crypto = False
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _python_crypto = True
except ImportError:
    pass


class EncryptionManager:
    """Manages encryption/decryption of content.

    Supports:
    - AES-256-GCM via Rust (fastest, preferred)
    - AES-256-GCM via Python cryptography library (fallback)
    - Key rotation support
    - Field-level encryption (encrypt specific fields, not entire records)
    """

    def __init__(self, key: str = "", key_env: str = "CC_ENCRYPTION_KEY"):
        self._key = key or os.environ.get(key_env, "")
        self._enabled = bool(self._key)
        if self._enabled and len(self._key) != 64:
            raise ValueError(f"Encryption key must be 64 hex characters (32 bytes). Got {len(self._key)} chars.")
        if self._enabled:
            backend = "rust_aes256gcm" if _rust_available else "python_aesgcm" if _python_crypto else "none"
            logger.info("Encryption enabled using %s", backend)
        else:
            logger.debug("Encryption disabled — no key configured")

    @property
    def enabled(self) -> bool:
        return self._enabled

    def encrypt(self, plaintext: str) -> str:
        """Encrypt plaintext. Returns base64-encoded ciphertext."""
        if not self._enabled:
            return plaintext
        if not plaintext:
            return plaintext

        if _rust_available:
            return _rust_encrypt(plaintext, self._key)

        if _python_crypto:
            return self._python_encrypt(plaintext)

        logger.warning("No encryption backend available — storing plaintext")
        return plaintext

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt ciphertext back to plaintext."""
        if not self._enabled:
            return ciphertext
        if not ciphertext:
            return ciphertext

        # Detect if content is actually encrypted (base64-encoded)
        if not self._looks_encrypted(ciphertext):
            return ciphertext

        try:
            if _rust_available:
                return _rust_decrypt(ciphertext, self._key)
            if _python_crypto:
                return self._python_decrypt(ciphertext)
        except Exception as e:
            logger.error("Decryption failed: %s", e)
            return f"[ENCRYPTED — decryption failed: {e}]"

        return ciphertext

    def encrypt_dict(self, data: dict, fields: list = None) -> dict:
        """Encrypt specific fields in a dictionary.

        If fields is None, encrypts all string values.
        """
        if not self._enabled:
            return data
        result = dict(data)
        target_fields = fields or [k for k, v in data.items() if isinstance(v, str) and len(v) > 0]
        for field in target_fields:
            if field in result and isinstance(result[field], str):
                result[field] = self.encrypt(result[field])
        return result

    def decrypt_dict(self, data: dict, fields: list = None) -> dict:
        """Decrypt specific fields in a dictionary."""
        if not self._enabled:
            return data
        result = dict(data)
        target_fields = fields or [k for k, v in data.items() if isinstance(v, str) and self._looks_encrypted(v)]
        for field in target_fields:
            if field in result and isinstance(result[field], str):
                result[field] = self.decrypt(result[field])
        return result

    @staticmethod
    def generate_key() -> str:
        """Generate a new random 256-bit encryption key (64 hex chars)."""
        return secrets.token_hex(32)

    @staticmethod
    def derive_key(password: str, salt: str = "") -> str:
        """Derive an encryption key from a password using PBKDF2."""
        salt_bytes = (salt or "context-compiler-v1").encode()
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt_bytes, iterations=100_000)
        return key.hex()

    def _looks_encrypted(self, text: str) -> bool:
        """Check if text looks like base64-encoded ciphertext."""
        if len(text) < 20:
            return False
        import re
        return bool(re.match(r'^[A-Za-z0-9+/]+=*$', text.strip()))

    def _python_encrypt(self, plaintext: str) -> str:
        """Encrypt using Python cryptography library."""
        import base64
        key_bytes = bytes.fromhex(self._key)
        aesgcm = AESGCM(key_bytes)
        nonce = secrets.token_bytes(12)
        ct = aesgcm.encrypt(nonce, plaintext.encode(), None)
        return base64.b64encode(nonce + ct).decode()

    def _python_decrypt(self, ciphertext: str) -> str:
        """Decrypt using Python cryptography library."""
        import base64
        key_bytes = bytes.fromhex(self._key)
        combined = base64.b64decode(ciphertext)
        nonce, ct = combined[:12], combined[12:]
        aesgcm = AESGCM(key_bytes)
        return aesgcm.decrypt(nonce, ct, None).decode()

    def rotate_key(self, new_key: str, data_to_reencrypt: list = None) -> dict:
        """Rotate encryption key. Re-encrypts provided data with new key.

        Usage:
            new_key = EncryptionManager.generate_key()
            result = em.rotate_key(new_key, data_to_reencrypt=[
                {"id": "1", "ciphertext": old_encrypted_text},
                ...
            ])
        """
        if len(new_key) != 64:
            raise ValueError("New key must be 64 hex characters")

        old_key = self._key
        reencrypted = []
        failed = []

        if data_to_reencrypt:
            for item in data_to_reencrypt:
                try:
                    # Decrypt with old key
                    self._key = old_key
                    plaintext = self.decrypt(item.get("ciphertext", ""))
                    # Encrypt with new key
                    self._key = new_key
                    new_ciphertext = self.encrypt(plaintext)
                    reencrypted.append({"id": item.get("id", ""), "ciphertext": new_ciphertext})
                except Exception as e:
                    failed.append({"id": item.get("id", ""), "error": str(e)})

        self._key = new_key
        return {
            "rotated": True,
            "reencrypted": len(reencrypted),
            "failed": len(failed),
            "items": reencrypted,
            "errors": failed,
        }

    def info(self) -> dict:
        return {
            "enabled": self._enabled,
            "backend": "rust_aes256gcm" if _rust_available else "python_aesgcm" if _python_crypto else "none",
            "key_configured": bool(self._key),
            "algorithm": "AES-256-GCM",
            "nonce_size": "96-bit",
            "key_size": "256-bit",
        }
