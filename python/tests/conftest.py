"""Ensure tests import from the local source tree, not the installed package."""
import sys
import os

# Insert the local python/ directory at the front of sys.path so that
# `import context_compiler` resolves to the working-tree copy rather
# than whatever is installed in site-packages.
_local_src = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _local_src not in sys.path:
    sys.path.insert(0, _local_src)
# The same for child Python processes (tests that need a fresh interpreter): a source checkout, as in CI, has no
# installed context_compiler for them to fall back on.
if _local_src not in os.environ.get("PYTHONPATH", "").split(os.pathsep):
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (_local_src, os.environ.get("PYTHONPATH")) if p)

# Importing proxy/cc_proxy.py must never connect to (or apply schema.sql to) the database in
# cc.config.json: that is the user's real one. Tests that need Postgres use CC_TEST_POSTGRES_DSN.
# Assigned, not setdefault: an inherited CC_PROXY_NO_DB=0 must not reach the real database.
os.environ["CC_PROXY_NO_DB"] = "1"
# A stale _core fails the run instead of passing tests against old Rust code (context_compiler._build).
os.environ["CC_CORE_STRICT"] = "1"
# Never export telemetry to a collector configured on this machine (cc.config.json "otel"): the proxy honours this.
os.environ["CC_PROXY_OTEL"] = "0"
# Nor through the interceptor's deprecated in-process path: an inherited CC_OTEL_ENDPOINT would start the legacy
# exporter in every ContextInterceptor (and create ~/.context-compiler/telemetry.key). Tests that need it set it.
for _k in ("CC_OTEL_ENDPOINT", "CC_OTEL_ENABLED"):
    os.environ.pop(_k, None)
# Never push live events to the user's dashboard (8741) from tests: an unused local port refuses at once.
os.environ["CC_DASHBOARD_URL"] = "http://localhost:9"
# The test install's operator lists the default judge key name (audit H1: a credential reference may only name
# CC_MODEL_SECRET_<NAME> or a listed variable); the model-credential policy never follows the developer's shell.
os.environ["CC_MODEL_ENV_ALLOW"] = "ANTHROPIC_API_KEY"
os.environ.pop("CC_MODEL_SECRETS_DIR", None)
# The proxy's PII vault is on by default and would create ~/.context-compiler/vault.key: tests use a fixed key.
# A test that needs the key file sets CC_VAULT_KEY_PATH and removes CC_VAULT_KEY itself.
os.environ["CC_VAULT_KEY"] = "5" * 64
os.environ.pop("CC_VAULT", None)
# The proxy's compile checkpoint is on by default and would open ~/.context-compiler/checkpoint/ (and its key) in every
# test that imports the proxy: off unless a test turns it on (test_proxy_checkpoint.py, with its own dir and key).
os.environ["CC_PROXY_CHECKPOINT"] = "0"
for _k in ("CC_CHECKPOINT_DIR", "CC_CHECKPOINT_STORE", "CC_CHECKPOINT_TTL_S"):
    os.environ.pop(_k, None)


def pytest_collection_modifyitems(config, items):
    """Timing benchmarks (@pytest.mark.perf) only run when asked for (-m perf, or any -m naming perf): on a busy
    machine their budgets are noise, not regressions. Their budgets are unchanged."""
    if "perf" in (config.getoption("markexpr", "") or ""):
        return
    perf = [i for i in items if i.get_closest_marker("perf") is not None]
    if perf:
        config.hook.pytest_deselected(items=perf)
        items[:] = [i for i in items if i.get_closest_marker("perf") is None]


# Dashboard state (users, token secret) lives in a throwaway directory, never ~/.context-compiler. Seeded admins
# "admin", "test" and "tester" (random passwords) back the tokens existing tests mint with create_token(...): the
# access middleware only accepts tokens of users that exist in the store.
import secrets as _secrets  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:  # _isolate, as the helpers import it
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _isolate import ensure_throwaway as _ensure_throwaway  # noqa: E402

# Users, token secret and the governed-handoff and attachment keys (tests that need a key file pass one).
_DASH_STATE = _ensure_throwaway(force=True)
os.environ.pop("CC_PROXY_ATTACHMENTS", None)
os.environ.pop("CC_HANDOFF_MODE", None)
for _name in ("CC_SECRET_KEY", "CC_ADMIN_PASSWORD", "CC_DASHBOARD_API_KEY", "CC_DASHBOARD_PUSH_TOKEN",
              "CC_DASHBOARD_CORS_ORIGINS", "CC_DASHBOARD_HOST", "CC_PROXY_STORE_CONTENT", "CC_PROXY_DEBUG_LOG",
              "CC_PROXY_DEBUG_LOG_MAX_MB", "CC_INSTALL_MODE"):
    os.environ.pop(_name, None)
# Host names the test clients send (TestClient's default `testserver`, _dash.REMOTE, the browser tests' `cc.test`);
# tests of the Host allowlist itself remove or replace this.
os.environ["CC_DASHBOARD_ALLOWED_HOSTS"] = "testserver,dash.example,cc.test"


def _seed_dashboard_users() -> None:
    from context_compiler.dashboard.auth import Role, UserStore
    store = UserStore(_Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
    for name in ("admin", "test", "tester"):
        if store.get_user(name) is None:
            store.create_user(name, _secrets.token_urlsafe(18), Role.ADMIN)


_seed_dashboard_users()


def _assert_dashboard_state_is_throwaway() -> None:
    """The dashboard secret and users files must resolve inside _DASH_STATE, never the real ~/.context-compiler.
    (Not "outside Path.home()": on Windows the temp directory itself lives in the user profile.)"""
    from context_compiler.dashboard import security
    state, real = _Path(_DASH_STATE).resolve(), security.state_dir().resolve()
    for p in (security.secret_path().resolve(), security.users_path().resolve()):
        assert p.is_relative_to(state) and not p.is_relative_to(real), (
            f"dashboard state {p} is outside the test directory {state}: a test would write the real home dir")


_assert_dashboard_state_is_throwaway()


import pytest as _pytest  # noqa: E402


@_pytest.fixture(autouse=True)
def _dashboard_state_stays_throwaway():
    # Before every test: a test that changes the paths does so with monkeypatch inside itself (undone afterwards).
    _assert_dashboard_state_is_throwaway()
    yield


@_pytest.fixture(autouse=True)
def _never_reach_the_live_proxy(monkeypatch):
    """No test may reach the proxy on this machine (127.0.0.1:8760 when it runs): CC_PROXY_URL points at a closed port
    unless the test sets its own (its monkeypatch.setenv/delenv runs after this and wins, and is undone first)."""
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")
    yield


@_pytest.fixture(autouse=True)
def _embedded_hooks_start_and_end_clean():
    """The egress tripwire, the provider-client constructor patches and the LangGraph exec states are process-wide: a
    test that called `auto_instrument` must not leak them into the next one. Nothing happens (nothing is imported) when
    the embedded modules were never loaded."""
    def _reset():
        mod = sys.modules.get("context_compiler.embedded_auto")
        if mod is not None:
            mod.reset()
    _reset()
    yield
    _reset()


@_pytest.fixture
def restore_sdk_constructors():
    """`embedded_clients.patch_constructors` patches SDK constructors (Anthropic, OpenAI, Cohere, google.genai.Client)
    and `boto3.Session.client` for the life of the process, holding only a weakref to the runtime. A test that calls it
    uses this fixture so the patch does not outlive its runtime (later tests would raise "the embedded runtime is
    gone")."""
    import importlib
    saved = []
    for mod, names in (("anthropic", ("Anthropic", "AsyncAnthropic")), ("openai", ("OpenAI", "AsyncOpenAI")),
                       ("cohere", ("ClientV2", "AsyncClientV2")), ("google.genai", ("Client",)),
                       ("boto3.session", ("Session",))):
        try:
            m = importlib.import_module(mod)
        except ImportError:
            continue
        for n in names:
            cls = getattr(m, n, None)
            if cls is None:
                continue
            attr = "client" if n == "Session" else "__init__"
            saved.append((cls, attr, cls.__dict__.get(attr)))
    yield
    for cls, attr, value in saved:
        if value is None:
            if attr in cls.__dict__:
                delattr(cls, attr)
        else:
            setattr(cls, attr, value)
