"""Safety guard: this demo only ever touches its own database and its own dashboard, never the live ones."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

#: `CC_AGENT_DEMO_DB` lets a second, private demo stack run beside the default one (two sessions sharing cc_agent_demo
#: reset each other's data); it must still start with `cc_agent_demo`, and `ccdb` is refused as ever.
DEMO_DB = os.environ.get('CC_AGENT_DEMO_DB', 'cc_agent_demo')
assert DEMO_DB.startswith('cc_agent_demo') and DEMO_DB != 'ccdb', 'CC_AGENT_DEMO_DB must start with cc_agent_demo'
DEMO_PORT = 8743
LIVE_PORTS = {8741, 8760}
WORKSPACE_DIR = Path(__file__).parent / '.workspace'


class GuardError(RuntimeError):
    pass


def dbname(dsn):
    from psycopg.conninfo import conninfo_to_dict
    return conninfo_to_dict(dsn).get('dbname') or ''


def with_dbname(dsn, name):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    return make_conninfo(**{**conninfo_to_dict(dsn), 'dbname': name})


def assert_demo_dsn(dsn):
    """Refuse anything but the demo database: 'ccdb' always, and any name not starting with cc_agent_demo."""
    name = dbname(dsn)
    if name == 'ccdb':
        raise GuardError("refusing to use database 'ccdb': it is the live AgentQila database")
    if not name.startswith(DEMO_DB):
        raise GuardError(f'refusing database {name!r}: this demo only uses {DEMO_DB}')
    return dsn


def assert_demo_url(url):
    p = urlsplit(url)
    if p.port in LIVE_PORTS:
        raise GuardError(f'refusing dashboard/proxy port {p.port}: it is a live AgentQila port')
    if p.hostname not in ('127.0.0.1', 'localhost', '::1'):
        raise GuardError('the demo dashboard must be on loopback')
    return url


def read_env_file(path, key):
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        if line.startswith(key + '='):
            return line.split('=', 1)[1].strip()
    raise GuardError(f'{key} not found in the env file')


def derive_demo_dsn(env_file):
    """The demo DSN: the server and credentials of CC_METRICS_DSN in `env_file`, with the database name replaced."""
    return with_dbname(read_env_file(env_file, 'CC_METRICS_DSN'), DEMO_DB)


def resolve_dsn(explicit=None, state=None, environ=None):
    """--dsn, else the DSN derived from the state's env file, else CC_AGENT_DEMO_DSN. CC_METRICS_DSN is never read."""
    env = os.environ if environ is None else environ
    own = (with_dbname(derive_demo_dsn(state['admin_env_file']), state['db'])  # a stack that saved its own scratch db (gateway lab)
           if state and state.get('db') and state.get('admin_env_file') else None)
    dsn = explicit or own or (derive_demo_dsn(state['admin_env_file']) if state and state.get('admin_env_file') else None) \
        or env.get('CC_AGENT_DEMO_DSN')
    if not dsn:
        raise GuardError('no demo database configured: run start_demo_dashboard.ps1 first or pass --dsn')
    return assert_demo_dsn(dsn)
