"""Opt-in, non-destructive checks of existing enterprise test keys and Entra discovery.

Run with Python 3.12 and PYTHONPATH=python. No key or identity resources are created,
disabled, deleted or rotated. Reports contain no credentials, key references or exception text.
Entra discovery is only a connectivity check, never proof of SSO/SCIM/MFA behavior.
"""
import json
import os
import secrets
import sys
import urllib.request
import uuid


def check_keys(environ, factory=None):
    if factory is None:
        from context_compiler.key_providers import build_provider
        factory = build_provider
    results = {}
    for kind, variable in (("aws", "CC_ENTERPRISE_AWS_KEY_REF"),
                           ("azure", "CC_ENTERPRISE_AZURE_KEY_REF"),
                           ("gcp", "CC_ENTERPRISE_GCP_KEY_REF")):
        reference = environ.get(variable, "").strip()
        if not reference:
            results[kind] = {"status": "not_configured", "required": variable}
            continue
        try:
            provider = factory(kind, reference, {"region": environ.get("AWS_REGION", "")})
            if provider.describe()["state"] != "active":
                results[kind] = {"status": "failed", "check": "key_active"}
                continue
            data = secrets.token_bytes(32)
            context = "enterprise-validation/" + uuid.uuid4().hex
            key_id, version, wrapped = provider.wrap(data, context)
            valid = secrets.compare_digest(provider.unwrap(key_id, version, wrapped, context), data)
            results[kind] = {"status": "passed" if valid else "failed", "check": "wrap_unwrap"}
        except Exception:
            results[kind] = {"status": "failed", "check": "provider_access_or_operation"}
    return results


def check_entra(environ):
    tenant = environ.get("CC_ENTERPRISE_ENTRA_TENANT_ID", "").strip()
    if not tenant:
        return {"status": "not_configured", "required": "CC_ENTERPRISE_ENTRA_TENANT_ID"}
    try:
        tenant = str(uuid.UUID(tenant))
        url = f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
        with urllib.request.urlopen(url, timeout=10) as response:
            document = json.loads(response.read(262144))
        expected = f"https://login.microsoftonline.com/{tenant}/v2.0"
        valid = document.get("issuer") == expected and document.get("jwks_uri", "").startswith("https://login.microsoftonline.com/")
        return {"status": "passed" if valid else "failed", "check": "discovery_only", "sso_scim_mfa": "unverified"}
    except Exception:
        return {"status": "failed", "check": "discovery_only", "sso_scim_mfa": "unverified"}


def main():
    results = {"entra": check_entra(os.environ), **check_keys(os.environ)}
    print(json.dumps(results, sort_keys=True))
    return 0 if all(row["status"] == "passed" for row in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
