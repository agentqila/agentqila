"""Key management (BYOK) without a database or network: the cloud adapters over fake SDK clients, the Rust envelope
core through a Python provider, the key ring over fake rows, and the privacy-mode wiring. No real key service is called."""
from __future__ import annotations

import os

import pytest

from context_compiler import _core, key_management as km, key_providers as kp, privacy_mode as pm

LOCAL_KEY = "ab" * 32
CANARY = "ZEBRA-CANARY-7731 quarterly plan for the Falcon account"


class FakeKms:
    """The Python provider protocol over an in-memory key: wrap / unwrap / describe, with a state."""

    def __init__(self, key_id="fake/key-1"):
        self.key_id, self.state, self.version, self.wrapped, self.calls = key_id, "active", 1, {}, []

    def _check(self):
        if self.state != "active":
            raise kp.KeyProviderError("key_disabled" if self.state == "disabled" else "key_destroyed")

    def describe(self):
        return {"provider": "fake", "key_id": self.key_id, "key_version": self.version, "state": self.state}

    def wrap(self, dek, context):
        self.calls.append("wrap")
        self._check()
        blob = b"W%d:" % len(self.wrapped) + os.urandom(8)
        self.wrapped[blob] = (bytes(dek), context)
        return self.key_id, self.version, blob

    def unwrap(self, key_id, key_version, blob, context):
        self.calls.append("unwrap")
        self._check()
        dek, ctx = self.wrapped[bytes(blob)]
        if ctx != context:
            raise kp.KeyProviderError("decrypt_failed")
        return dek


def crypto(kms, **kw):
    return _core.EnvelopeCrypto(provider=kms, legacy_key=LOCAL_KEY, **kw)


# --- the Rust core through a Python provider ---------------------------------------------------------------------

def test_round_trip_aad_tamper_and_legacy():
    kms = FakeKms()
    c = crypto(kms)
    ct = c.encrypt(CANARY, "org_a", "ws_1", "cc_content.original_text")
    assert ct.startswith("ccenc2:") and "CANARY" not in ct and _core.envelope_is_envelope(ct)
    assert _core.envelope_key_id(ct) == "fake/key-1"
    assert c.decrypt(ct, "org_a", "ws_1", "cc_content.original_text") == CANARY
    for bad in (("org_b", "ws_1", "cc_content.original_text"), ("org_a", "ws_2", "cc_content.original_text"),
                ("org_a", "ws_1", "cc_content.compressed_text")):
        with pytest.raises(ValueError, match="decrypt_failed"):
            c.decrypt(ct, *bad)
    parts = ct.split(":")
    parts[4] = parts[4][:-4] + ("AAAA" if parts[4][-4:] != "AAAA" else "BBBB")
    with pytest.raises(ValueError, match="decrypt_failed"):
        c.decrypt(":".join(parts), "org_a", "ws_1", "cc_content.original_text")
    with pytest.raises(ValueError, match="malformed"):
        c.decrypt("plain text", "org_a", "ws_1", "x")
    legacy = _core.privacy_protect(CANARY, "encrypted", LOCAL_KEY, None)[0]
    assert legacy.startswith("ccenc1:") and c.decrypt(legacy, "o", "w", "x") == CANARY, "ccenc1 values still read"


def test_batch_one_wrap_and_rewrap_leaves_the_data_alone():
    kms = FakeKms()
    c = crypto(kms)
    out = c.encrypt_batch(["a", "b", "c"], "o", "w", "col")
    assert kms.calls == ["wrap"] and len({o.split(":")[3] for o in out}) == 1
    kms.version = 2
    re = c.rewrap(out[1], "o", "w", "col")
    assert re.split(":")[2] == "2"
    assert re.split(":")[4] == out[1].split(":")[4], "data ciphertext and nonce are unchanged"
    assert re.split(":")[3] != out[1].split(":")[3], "the wrapped data key is new"
    assert c.decrypt(re, "o", "w", "col") == "b"


def test_disable_destroy_shred_with_a_clear_refusal_and_audit_without_secrets():
    kms, events = FakeKms(), []
    c = crypto(kms, audit=events.append, ttl_s=0.0)
    ct = c.encrypt(CANARY, "o", "w", "col")
    kms.state = "disabled"
    with pytest.raises(ValueError, match=r"^key_disabled: .*unreadable"):
        c.decrypt(ct, "o", "w", "col")
    with pytest.raises(ValueError, match="key_disabled"):
        c.encrypt("new", "o", "w", "col")
    kms.state = "active"
    assert c.decrypt(ct, "o", "w", "col") == CANARY, "disable is reversible"
    kms.state = "destroyed"
    with pytest.raises(ValueError, match="key_destroyed"):
        c.decrypt(ct, "o", "w", "col")
    unwraps = [(e["outcome"], e["cache_hit"]) for e in events if e["op"] == "unwrap"]
    assert unwraps == [("key_disabled", False), ("ok", False), ("key_destroyed", False)]
    assert "CANARY" not in repr(events) and "Falcon" not in repr(events)
    assert all(set(e) == {"op", "key_id", "key_version", "outcome", "cache_hit", "context"} for e in events)


def test_a_provider_error_without_a_code_is_unavailable_and_nothing_is_stored():
    class Broken(FakeKms):
        def wrap(self, dek, context):
            raise RuntimeError("socket secret-token-123 reset")
    c = crypto(Broken())
    with pytest.raises(ValueError) as e:
        c.encrypt("x", "o", "w", "col")
    assert str(e.value).startswith("key_unavailable") and "secret-token" not in str(e.value)
    with pytest.raises(ValueError, match="key_unavailable"):
        _core.privacy_protect_envelope(CANARY, "encrypted", c, "o", "w", "col")


def test_dek_cache_hits_expire_and_invalidate():
    kms = FakeKms()
    c = crypto(kms, ttl_s=60.0, max_entries=2)
    ct = c.encrypt("x", "o", "w", "col")
    c.decrypt(ct, "o", "w", "col")
    c.decrypt(ct, "o", "w", "col")
    assert kms.calls.count("unwrap") == 1 and c.cache_len() == 1
    c.invalidate()
    c.decrypt(ct, "o", "w", "col")
    assert kms.calls.count("unwrap") == 2
    for _ in range(5):
        c.decrypt(c.encrypt("y", "o", "w", "col"), "o", "w", "col")
    assert c.cache_len() <= 2


# --- adapters over fake SDK clients ---------------------------------------------------------------------------------

class ClientError(Exception):
    def __init__(self, code, msg="x"):
        super().__init__(msg)
        self.response = {"Error": {"Code": code}}


class FakeAws:
    def __init__(self):
        self.calls, self.state, self.fail = [], "Enabled", None

    def describe_key(self, KeyId):
        return {"KeyMetadata": {"Arn": "arn:aws:kms:eu-west-1:1:key/abc", "KeyState": self.state}}

    def encrypt(self, KeyId, Plaintext, EncryptionContext):
        self.calls.append(("encrypt", EncryptionContext))
        if self.fail:
            raise ClientError(self.fail)
        return {"KeyId": "arn:aws:kms:eu-west-1:1:key/abc", "CiphertextBlob": b"AWS" + bytes(Plaintext)[::-1]}

    def decrypt(self, CiphertextBlob, KeyId, EncryptionContext):
        self.calls.append(("decrypt", EncryptionContext))
        if self.fail:
            raise ClientError(self.fail)
        return {"Plaintext": CiphertextBlob[3:][::-1]}


def test_aws_adapter_end_to_end_with_a_fake_client_and_error_codes():
    cli = FakeAws()
    prov = kp.build_provider("aws", "alias/cc", {"region": "eu-west-1"}, client=cli)
    c = _core.EnvelopeCrypto(provider=prov)
    ct = c.encrypt(CANARY, "org_a", "ws_1", "col")
    assert c.decrypt(ct, "org_a", "ws_1", "col") == CANARY
    assert cli.calls[0] == ("encrypt", {"cc": "org=org_a|workspace=ws_1|column=col"}), "the context is the EncryptionContext"
    assert c.describe() == {"provider": "aws", "key_id": "arn:aws:kms:eu-west-1:1:key/abc", "key_version": 1, "state": "active"}
    cli.state = "PendingDeletion"
    assert c.describe()["state"] == "destroyed"
    c.invalidate()
    for aws_code, want in (("DisabledException", "key_disabled"), ("KMSInvalidStateException", "key_disabled"),
                           ("NotFoundException", "key_not_found"), ("AccessDeniedException", "key_denied"),
                           ("InvalidCiphertextException", "decrypt_failed"), ("ThrottlingException", "key_unavailable")):
        cli.fail = aws_code
        with pytest.raises(ValueError, match=want):
            c.decrypt(ct, "org_a", "ws_1", "col")


def test_aws_adapter_without_boto3_is_unavailable_not_a_crash(monkeypatch):
    import builtins
    real = builtins.__import__

    def deny(name, *a, **k):
        if name == "boto3":
            raise ImportError("no boto3")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", deny)
    with pytest.raises(kp.KeyProviderError) as e:
        kp.AwsKmsProvider("alias/x").wrap(b"k" * 32, "ctx")
    assert e.value.code == "key_unavailable"


class FakeAzureCrypto:
    def __init__(self, url, log):
        self.url, self.log = url, log

    def wrap_key(self, alg, key):
        self.log.append(("wrap", alg))
        return type("R", (), {"key_id": self.url + "/ver1", "encrypted_key": b"AZ" + bytes(key)})()

    def unwrap_key(self, alg, blob):
        self.log.append(("unwrap", self.url))
        if "disabled" in self.url:
            raise type("HttpResponseError", (Exception,), {"status_code": 403})("Key is disabled")
        return type("R", (), {"key": bytes(blob)[2:]})()


def test_azure_adapter_with_fake_crypto_client():
    log = []
    key = "https://v.vault.azure.net/keys/cc"
    kv = type("KC", (), {"get_key": lambda self, n, v=None: type("K", (), {
        "id": key + "/ver1", "properties": type("P", (), {"enabled": True})()})()})()
    prov = kp.build_provider("azure", key, crypto_factory=lambda url: FakeAzureCrypto(url, log), key_client=kv)
    c = _core.EnvelopeCrypto(provider=prov)
    ct = c.encrypt(CANARY, "o", "w", "col")
    assert _core.envelope_key_id(ct) == key + "/ver1", "the value names the key version that wrapped it"
    assert c.decrypt(ct, "o", "w", "col") == CANARY and log[0] == ("wrap", "RSA-OAEP-256")
    assert c.describe()["state"] == "active"
    dis = kp.build_provider("azure", key, crypto_factory=lambda url: FakeAzureCrypto("https://x/disabled", log), key_client=kv)
    c2 = _core.EnvelopeCrypto(provider=dis)
    ct2 = c2.encrypt("x", "o", "w", "col")
    c2.invalidate()
    with pytest.raises(ValueError, match="key_disabled"):
        c2.decrypt(ct2, "o", "w", "col")


class FakeGcp:
    def __init__(self):
        self.reqs, self.state = [], "ENABLED"

    def encrypt(self, request):
        self.reqs.append(request)
        return type("R", (), {"name": request["name"] + "/cryptoKeyVersions/7",
                              "ciphertext": b"G" + request["plaintext"]})()

    def decrypt(self, request):
        if self.state == "DISABLED":
            raise type("FailedPrecondition", (Exception,), {})("Key version is disabled")
        return type("R", (), {"plaintext": request["ciphertext"][1:]})()

    def get_crypto_key(self, request):
        prim = type("V", (), {"name": request["name"] + "/cryptoKeyVersions/7",
                              "state": type("S", (), {"name": self.state})()})()
        return type("K", (), {"primary": prim})()


def test_gcp_adapter_with_fake_client():
    cli, ref = FakeGcp(), "projects/p/locations/l/keyRings/r/cryptoKeys/k"
    c = _core.EnvelopeCrypto(provider=kp.build_provider("gcp", ref, client=cli))
    ct = c.encrypt(CANARY, "org_a", "ws_1", "col")
    assert ct.split(":")[2] == "7", "the version is the primary version at wrap time"
    assert cli.reqs[0]["additional_authenticated_data"] == b"org=org_a|workspace=ws_1|column=col"
    assert c.decrypt(ct, "org_a", "ws_1", "col") == CANARY
    assert c.describe()["state"] == "active"
    cli.state = "DISABLED"
    c.invalidate()
    assert c.describe()["state"] == "disabled"
    with pytest.raises(ValueError, match="key_disabled"):
        c.decrypt(ct, "org_a", "ws_1", "col")


def test_classify_and_build_provider():
    assert kp.classify(RuntimeError("boom")) == "key_unavailable"
    assert kp.classify(Exception("key scheduled for destruction")) == "key_destroyed"
    with pytest.raises(kp.KeyProviderError):
        kp.build_provider("oracle", "x")


def test_validate_ref():
    assert km.validate_ref("aws", "arn:aws:kms:eu-west-1:1:key/abc").startswith("arn:")
    for provider, ref in (("local", "x"), ("aws", ""), ("aws", "has space"), ("azure", "vault/keys/x"),
                          ("gcp", "keys/x"), ("aws", "x" * 600)):
        with pytest.raises(km.KeyConfigError):
            km.validate_ref(provider, ref)


# --- the ring and the privacy modes ---------------------------------------------------------------------------------

class Conn:
    """Rows for KeyRing._load / org_of without a database."""

    def __init__(self, rows, ws_org):
        self.rows, self.ws_org = rows, ws_org

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=()):
        outer = self

        class Cur:
            def fetchall(self):
                return [(o,) for o in outer.rows] if "FROM cc_org_keys" in sql and "SELECT org_id" in sql else []

            def fetchone(self):
                if "FROM cc_workspaces" in sql:
                    o = outer.ws_org.get(args[0])
                    return (o,) if o else None
                r = outer.rows.get(args[0])
                return None if r is None else tuple(r[c] for c in km._COLS)
        return Cur()


def row(org, provider="aws", status="active", ref="arn:aws:kms:x:1:key/a", version=1):
    return {"org_id": org, "provider": provider, "key_ref": ref, "key_version": version, "status": status,
            "config": "{}", "rotated_at": None, "updated_at": None, "updated_by": ""}


@pytest.fixture
def ring(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", LOCAL_KEY)
    kms = {"org_k": FakeKms("kms/org_k"), "org_z": FakeKms("kms/org_z")}
    rows = {"org_k": row("org_k"), "org_z": row("org_z")}
    conn = Conn(rows, {"ws_k": "org_k", "ws_z": "org_z", "ws_plain": "org_plain"})
    r = km.KeyRing(lambda: conn, factory=lambda kind, ref, cfg: kms[next(o for o in rows if rows[o]["key_ref"] == ref)],
                   row_ttl=0.0)
    rows["org_z"]["key_ref"] = "arn:aws:kms:x:1:key/z"
    km.set_ring(r)
    pm.set_resolver(None)
    yield type("R", (), {"ring": r, "kms": kms, "rows": rows})()
    km.set_ring(None)
    pm.set_resolver(None)


def test_encrypted_mode_uses_the_orgs_key_service_and_the_local_key_elsewhere(ring):
    pm.CURRENT_WORKSPACE.set("ws_k")
    ct = pm.protect_text(CANARY, "encrypted")
    assert ct.startswith("ccenc2:") and "CANARY" not in ct
    assert pm.decrypt(ct, workspace="ws_k") == CANARY
    with pytest.raises(ValueError, match="decrypt_failed"):
        pm.decrypt(ct, workspace="ws_z", org="org_k")  # another workspace
    with pytest.raises(ValueError, match="decrypt_failed"):
        pm.decrypt(ct, workspace="ws_k", column="cc_content.original_text")
    pm.CURRENT_WORKSPACE.set("ws_plain")  # an org with no key row: the local key, ccenc1 exactly as before
    local = pm.protect_text(CANARY, "encrypted")
    assert local.startswith("ccenc1:") and pm.decrypt(local) == CANARY
    pm.CURRENT_WORKSPACE.set(None)
    # a ccenc1 value of an org that later got a key still reads (the installation key is kept as legacy)
    assert pm.decrypt(local, workspace="ws_k") == CANARY


def test_pairs_bind_the_two_columns_and_sealed_and_standard_ignore_the_key_service(ring):
    pm.CURRENT_WORKSPACE.set("ws_k")
    o, c, prot = pm.protect_pair("original text", "compressed text", "encrypted")
    assert prot == "encrypted" and o.startswith("ccenc2:") and c.startswith("ccenc2:")
    assert pm.decrypt(o, workspace="ws_k", column=km.COL_ORIGINAL) == "original text"
    assert pm.decrypt(c, workspace="ws_k", column=km.COL_COMPRESSED) == "compressed text"
    with pytest.raises(ValueError):
        pm.decrypt(o, workspace="ws_k", column=km.COL_COMPRESSED)
    n_before = len(ring.kms["org_k"].calls)
    z = pm.protect_pair("original text", "compressed text", "sealed")
    assert z[2] == "sealed" and z[0].startswith("[SEALED") and len(ring.kms["org_k"].calls) == n_before
    pm.CURRENT_WORKSPACE.set(None)


def test_disabled_or_destroyed_key_fails_closed_for_writes_and_reads(ring):
    pm.CURRENT_WORKSPACE.set("ws_k")
    ct = pm.protect_text(CANARY, "encrypted")
    ring.kms["org_k"].state = "destroyed"
    ring.ring.purge("org_k")
    assert pm.protect_text(CANARY, "encrypted") == pm.UNAVAILABLE, "nothing is stored in the clear"
    assert pm.protect_pair("a", "b", "encrypted") is None
    with pytest.raises(ValueError, match="key_destroyed"):
        pm.decrypt(ct, workspace="ws_k")
    ring.kms["org_k"].state = "active"
    ring.rows["org_k"]["status"] = "disabled"  # the application-level switch
    assert pm.protect_text(CANARY, "encrypted") == pm.UNAVAILABLE
    with pytest.raises(ValueError, match=r"key_disabled: .*unreadable"):
        pm.decrypt(ct, workspace="ws_k")
    ring.rows["org_k"]["status"] = "active"
    assert pm.decrypt(ct, workspace="ws_k") == CANARY
    pm.CURRENT_WORKSPACE.set(None)


def test_ring_records_events_without_secrets_and_forwards_to_the_sink(ring):
    seen = []
    ring.ring._audit = seen.append
    pm.CURRENT_WORKSPACE.set("ws_k")
    ct = pm.protect_text(CANARY, "encrypted")
    pm.decrypt(ct, workspace="ws_k")
    pm.CURRENT_WORKSPACE.set(None)
    assert {e["op"] for e in seen} == {"wrap", "unwrap"}
    assert "CANARY" not in repr(seen) and "CANARY" not in repr(list(ring.ring.recent))
    assert ring.ring.counts["wrap:ok"] == 1 and ring.ring.counts["unwrap:ok"] == 1


def test_encrypted_can_be_chosen_without_a_local_key_when_the_org_has_a_key(ring, monkeypatch):
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    assert pm._org_has_key("ws_k") is True and pm._org_has_key("ws_plain") is False
    pm.CURRENT_WORKSPACE.set("ws_k")
    assert pm.protect_text(CANARY, "encrypted").startswith("ccenc2:")
    pm.CURRENT_WORKSPACE.set(None)


def test_routes_are_registered_in_both_tables_as_org_admin_config():
    from context_compiler import key_api
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES
    assert len(key_api.ROUTES) == 5
    for r in key_api.ROUTES:
        assert ROUTE_PERMISSIONS[r] == "config" and ROUTE_SCOPES[r] == ACCOUNT, r


def test_an_unchanged_text_is_sealed_again_for_the_second_column(ring):
    pm.CURRENT_WORKSPACE.set("ws_k")
    o, c, _ = pm.protect_pair("same text", "same text", "encrypted")
    assert o != c, "separate values: each is bound to its own column"
    assert pm.decrypt(c, workspace="ws_k", column=km.COL_COMPRESSED) == "same text"
    pm.CURRENT_WORKSPACE.set("ws_plain")
    lo, lc, _ = pm.protect_pair("same text", "same text", "encrypted")
    assert lo == lc and lo.startswith("ccenc1:"), "the local path is unchanged"
    pm.CURRENT_WORKSPACE.set(None)


def test_envelope_rotation_never_touches_immutable_workflow_capture_tables():
    """Integration check (d): rotation rewraps only the retained ciphertext stores. Main's immutable capture
    records (versions, approvals, promotions) and the metadata run links carry no envelope and stay untouched."""
    import inspect
    from context_compiler import envelope_rotation
    source = inspect.getsource(envelope_rotation)
    for table in ("cc_workflow_versions", "cc_workflow_approvals", "cc_workflow_promotions",
                  "cc_workflow_run_links", "cc_workflow_reviews", "cc_flight_events"):
        assert table not in source, table
    for table in ("cc_workflow_artifacts", "cc_workflow_experiments", "cc_rule_versions"):
        assert table in source, table
