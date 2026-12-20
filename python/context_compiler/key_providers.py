"""Key service adapters for envelope encryption (BYOK): AWS KMS, Azure Key Vault, Google Cloud KMS.

Thin glue only. The contract is defined by Rust (`cc_safety::envelope::KeyProvider`, bound as `_core.EnvelopeCrypto`):
an adapter has three methods and holds no crypto logic of its own.

    describe() -> {"provider", "key_id", "key_version", "state"}     (state: active | disabled | destroyed | unknown)
    wrap(dek: bytes, context: str) -> (key_id, key_version, blob)    (the CMK encrypts a 32-byte data key)
    unwrap(key_id, key_version, blob, context: str) -> bytes

A failure is a `KeyProviderError` whose `code` is one of the fixed codes Rust knows (`key_disabled`, `key_destroyed`,
`key_not_found`, `key_denied`, `key_unavailable`, `decrypt_failed`); no key material, request text or SDK message
travels in it. The cloud SDKs are imported lazily (optional extras `kms-aws`, `kms-azure`, `kms-gcp`) and every
adapter accepts an injected client, so tests run with fakes and no network. Credentials come from the SDKs' own
default chains (environment, instance role, workload identity); none is read, stored or logged here.

The `context` string (org, workspace, table.column) is passed to the service as its additional authenticated data where
the service supports one (AWS encryption context, GCP AAD). Azure Key Vault wrap has no AAD; the context is still bound
by the AES-GCM seal in Rust, so a value moved to another place does not open under any provider.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple

PROVIDERS = ("aws", "azure", "gcp")
EXTRAS = {"aws": "kms-aws", "azure": "kms-azure", "gcp": "kms-gcp"}


class KeyProviderError(Exception):
    """A key service refused or failed. `code` is fixed (see the module docs); the message is the code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _missing(kind: str) -> KeyProviderError:
    return KeyProviderError("key_unavailable")


def classify(exc: BaseException) -> str:
    """The fixed error code for an exception raised by a cloud SDK. Matches on class names, error codes and status
    codes, so no SDK has to be installed to classify its errors."""
    if isinstance(exc, KeyProviderError):
        return exc.code
    name = type(exc).__name__
    text = str(exc).lower()
    resp = getattr(exc, "response", None)
    aws_code = ""
    if isinstance(resp, dict):
        aws_code = str((resp.get("Error") or {}).get("Code") or "")
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if "pending deletion" in text or "scheduled for destruction" in text or "destroyed" in text:
        return "key_destroyed"
    if aws_code in ("DisabledException",) or "disabled" in text:
        return "key_disabled"
    if aws_code == "KMSInvalidStateException":
        return "key_disabled"
    if aws_code in ("NotFoundException", "InvalidKeyUsageException") or name in ("NotFound", "ResourceNotFoundError"):
        return "key_not_found"
    if (aws_code in ("AccessDeniedException", "UnrecognizedClientException", "ExpiredTokenException")
            or name in ("PermissionDenied", "Unauthenticated", "ClientAuthenticationError")
            or (name == "HttpResponseError" and status in (401, 403))):
        return "key_denied"
    if aws_code == "InvalidCiphertextException" or name == "InvalidTag":
        return "decrypt_failed"
    return "key_unavailable"


def _describe(provider: str, key_id: str, version: int, state: str) -> Dict[str, Any]:
    return {"provider": provider, "key_id": key_id, "key_version": int(version), "state": state}


class AwsKmsProvider:
    """AWS KMS (`boto3`, extra `kms-aws`). `key_ref` is a key ARN, key id or alias. The CMK stays in KMS; `Encrypt`
    and `Decrypt` carry only the 32-byte DEK, with the context as the EncryptionContext. AWS rotates backing keys
    itself (a rotated CMK still decrypts old ciphertext), so the version is fixed at 1."""

    name = "aws"

    def __init__(self, key_ref: str, region: str = "", client: Any = None):
        self.key_ref, self.region, self._client = key_ref, region, client

    def _kms(self) -> Any:
        if self._client is None:
            try:
                import boto3  # type: ignore
            except ImportError as e:
                raise _missing("aws") from e
            self._client = boto3.client("kms", region_name=self.region or None)
        return self._client

    def describe(self) -> Dict[str, Any]:
        try:
            meta = self._kms().describe_key(KeyId=self.key_ref)["KeyMetadata"]
        except Exception as e:  # noqa: BLE001 - classified, never echoed
            raise KeyProviderError(classify(e)) from None
        st = str(meta.get("KeyState") or "")
        state = {"Enabled": "active", "Disabled": "disabled", "PendingDeletion": "destroyed",
                 "PendingReplicaDeletion": "destroyed"}.get(st, "unknown")
        return _describe("aws", str(meta.get("Arn") or self.key_ref), 1, state)

    def wrap(self, dek: bytes, context: str) -> Tuple[str, int, bytes]:
        try:
            r = self._kms().encrypt(KeyId=self.key_ref, Plaintext=bytes(dek), EncryptionContext={"cc": context})
            return str(r.get("KeyId") or self.key_ref), 1, bytes(r["CiphertextBlob"])
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None

    def unwrap(self, key_id: str, key_version: int, blob: bytes, context: str) -> bytes:
        try:
            r = self._kms().decrypt(CiphertextBlob=bytes(blob), KeyId=key_id, EncryptionContext={"cc": context})
            return bytes(r["Plaintext"])
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None


class AzureKeyVaultProvider:
    """Azure Key Vault (`azure-keyvault-keys` + `azure-identity`, extra `kms-azure`). `key_ref` is a key URL
    (`https://<vault>.vault.azure.net/keys/<name>[/<version>]`). A DEK is wrapped with RSA-OAEP-256 by the vault; the
    stored key id is the versioned key URL, so a value keeps naming the key version that wrapped it."""

    name = "azure"
    ALGORITHM = "RSA-OAEP-256"

    def __init__(self, key_ref: str, crypto_factory: Optional[Callable[[str], Any]] = None, key_client: Any = None):
        self.key_ref, self._factory, self._key_client = key_ref.rstrip("/"), crypto_factory, key_client

    def _split(self) -> Tuple[str, str, str]:
        parts = self.key_ref.split("/keys/", 1)
        if len(parts) != 2:
            raise KeyProviderError("key_not_found")
        name, _, version = parts[1].partition("/")
        return parts[0], name, version

    def _crypto(self, key_url: str) -> Any:
        if self._factory is not None:
            return self._factory(key_url)
        try:
            from azure.identity import DefaultAzureCredential  # type: ignore
            from azure.keyvault.keys.crypto import CryptographyClient  # type: ignore
        except ImportError as e:
            raise _missing("azure") from e
        return CryptographyClient(key_url, DefaultAzureCredential())

    def _keys(self) -> Any:
        if self._key_client is None:
            try:
                from azure.identity import DefaultAzureCredential  # type: ignore
                from azure.keyvault.keys import KeyClient  # type: ignore
            except ImportError as e:
                raise _missing("azure") from e
            self._key_client = KeyClient(self._split()[0], DefaultAzureCredential())
        return self._key_client

    def describe(self) -> Dict[str, Any]:
        _, name, version = self._split()
        try:
            key = self._keys().get_key(name, version or None)
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None
        enabled = getattr(getattr(key, "properties", None), "enabled", None)
        state = "active" if enabled is True else "disabled" if enabled is False else "unknown"
        return _describe("azure", str(getattr(key, "id", None) or self.key_ref), 1, state)

    def wrap(self, dek: bytes, context: str) -> Tuple[str, int, bytes]:
        try:
            r = self._crypto(self.key_ref).wrap_key(self.ALGORITHM, bytes(dek))
            return str(getattr(r, "key_id", None) or self.key_ref), 1, bytes(r.encrypted_key)
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None

    def unwrap(self, key_id: str, key_version: int, blob: bytes, context: str) -> bytes:
        try:
            r = self._crypto(key_id).unwrap_key(self.ALGORITHM, bytes(blob))
            return bytes(r.key)
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None


class GcpKmsProvider:
    """Google Cloud KMS (`google-cloud-kms`, extra `kms-gcp`). `key_ref` is a CryptoKey resource name
    (`projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>`); Encrypt uses the primary version and the context as
    additional authenticated data. The version is the primary version number at wrap time."""

    name = "gcp"

    def __init__(self, key_ref: str, client: Any = None):
        self.key_ref, self._client = key_ref, client

    def _kms(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import kms  # type: ignore
            except ImportError as e:
                raise _missing("gcp") from e
            self._client = kms.KeyManagementServiceClient()
        return self._client

    @staticmethod
    def _version_of(name: str) -> int:
        tail = str(name).rsplit("/", 1)[-1]
        return int(tail) if tail.isdigit() else 1

    def describe(self) -> Dict[str, Any]:
        try:
            key = self._kms().get_crypto_key(request={"name": self.key_ref})
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None
        primary = getattr(key, "primary", None)
        st = getattr(getattr(primary, "state", None), "name", str(getattr(primary, "state", "")))
        state = {"ENABLED": "active", "DISABLED": "disabled", "DESTROYED": "destroyed",
                 "DESTROY_SCHEDULED": "destroyed"}.get(st, "unknown")
        return _describe("gcp", self.key_ref, self._version_of(getattr(primary, "name", "")), state)

    def wrap(self, dek: bytes, context: str) -> Tuple[str, int, bytes]:
        try:
            r = self._kms().encrypt(request={"name": self.key_ref, "plaintext": bytes(dek),
                                             "additional_authenticated_data": context.encode()})
            return self.key_ref, self._version_of(getattr(r, "name", "")), bytes(r.ciphertext)
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None

    def unwrap(self, key_id: str, key_version: int, blob: bytes, context: str) -> bytes:
        try:
            r = self._kms().decrypt(request={"name": key_id, "ciphertext": bytes(blob),
                                             "additional_authenticated_data": context.encode()})
            return bytes(r.plaintext)
        except Exception as e:  # noqa: BLE001
            raise KeyProviderError(classify(e)) from None


def build_provider(kind: str, key_ref: str, config: Optional[Dict[str, Any]] = None, **injected: Any) -> Any:
    """The adapter for `kind` (aws | azure | gcp). `config` holds non-secret settings (`region` for AWS). `injected`
    passes a fake client in tests (`client=`, `crypto_factory=`, `key_client=`). No network happens here."""
    cfg = config or {}
    if kind == "aws":
        return AwsKmsProvider(key_ref, region=str(cfg.get("region") or ""), **injected)
    if kind == "azure":
        return AzureKeyVaultProvider(key_ref, **injected)
    if kind == "gcp":
        return GcpKmsProvider(key_ref, **injected)
    raise KeyProviderError("key_not_found")


__all__ = ["PROVIDERS", "EXTRAS", "KeyProviderError", "classify", "AwsKmsProvider", "AzureKeyVaultProvider",
           "GcpKmsProvider", "build_provider"]
