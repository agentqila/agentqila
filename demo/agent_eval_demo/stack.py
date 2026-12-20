"""Second, isolated dashboard for the agent-eval demo: its own database (cc_agent_demo) on the local Postgres and its
own port (8743). Pattern taken from demo/framework_bench/dashboard_lab.py; the live database and ports are never used.

    python -m demo.agent_eval_demo.stack start     # create DB + seed + serve in the background + wait for health
    python -m demo.agent_eval_demo.stack status
    python -m demo.agent_eval_demo.stack stop
    python -m demo.agent_eval_demo.stack start --with-proxy   # also the scratch stack's own proxy on 8761 (see proxy.py)
    python -m demo.agent_eval_demo.stack serve     # foreground (used internally)

Credentials: the Postgres server and password come from CC_METRICS_DSN in --env-file (default
C:\\contextcompiler\\.env.local) with only the database name replaced. They are never printed or stored; the generated
demo admin password and runtime credential live in the ignored .workspace/state.json.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import guard

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = r'C:\contextcompiler\.env.local'
TOOLS = ('search_runbook', 'query_logs', 'check_service_status', 'open_ticket')
LOOPBACK = '127.0.0.1'
GATEWAY_DB, GATEWAY_PORT = 'cc_agent_demo_gw', 8749  # the gateway-lab stack


def state_path(wdir):
    return Path(wdir) / 'state.json'


def load(wdir=guard.WORKSPACE_DIR):
    return json.loads(state_path(wdir).read_text())


def save(state, wdir=guard.WORKSPACE_DIR):
    Path(wdir).mkdir(parents=True, exist_ok=True)
    state_path(wdir).write_text(json.dumps(state, indent=2))


def server_env(state, dsn, wdir):
    env = {k: v for k, v in os.environ.items() if not k.startswith('CC_')}
    env.update(state['environment'])
    env['CC_METRICS_DSN'] = dsn
    env['CC_AGENT_DEMO_DB'] = guard.DEMO_DB  # the child resolves the same demo database as the parent
    env['PYTHONPATH'] = os.pathsep.join([str(ROOT), str(ROOT / 'python')])
    return env


def create_database(env_file, reset=False):
    """Create the dedicated demo database. `reset` drops it first, used only when no finished setup is saved (the saved
    state holds the generated secrets and credentials of the earlier setup), so setup never collides with old rows."""
    import psycopg
    admin = guard.read_env_file(env_file, 'CC_METRICS_DSN')
    dsn = guard.assert_demo_dsn(guard.with_dbname(admin, guard.DEMO_DB))
    with psycopg.connect(guard.with_dbname(admin, 'postgres'), autocommit=True) as c:
        if reset and guard.DEMO_DB.startswith('cc_agent_demo'):
            c.execute(f'DROP DATABASE IF EXISTS {guard.DEMO_DB} WITH (FORCE)')
            print('reset database ' + guard.DEMO_DB + ' (no finished setup saved)')
        if not c.execute('SELECT 1 FROM pg_database WHERE datname=%s', (guard.DEMO_DB,)).fetchone():
            c.execute(f'CREATE DATABASE {guard.DEMO_DB}')
            print('created database ' + guard.DEMO_DB)
    return dsn


def prepare(env_file, port, wdir):
    """Idempotent: database, schemas, workspace, catalog tools, service principal and runtime credential."""
    wdir = Path(wdir)
    wdir.mkdir(parents=True, exist_ok=True)
    done = state_path(wdir).exists() and bool(load(wdir).get('workspace'))  # a finished earlier setup
    url = f'http://{LOOPBACK}:{port}'
    guard.assert_demo_url(url)
    if not done and health(url):  # a reset would drop the database under a stack another process is serving
        raise RuntimeError(f'a demo dashboard is already running at {url} but {wdir} holds no finished setup: refusing to '
                           'drop the database under it. Use the --workspace-dir of that stack (the .workspace of the checkout '
                           'that started it), or stop it first.')
    dsn = create_database(env_file, reset=not done)
    if state_path(wdir).exists():
        state = load(wdir)
        if state.get('workspace'):
            return state, dsn
    else:
        state = {'url': url, 'admin_env_file': env_file, 'environment': {}}
        e = state['environment']
        e.update(CC_INSTALL_MODE='shared', CC_RUNTIME_ISSUER='agent_eval_demo', CC_RUNTIME_ALLOW_LOOPBACK_HTTP='1',
                 CC_DASHBOARD_USERS_PATH=str(wdir / 'users.json'), CC_DASHBOARD_SECRET_PATH=str(wdir / 'dashboard.key'),
                 CC_DASHBOARD_PUBLIC_URL=url, CC_PROXY_URL='https://proxy.invalid/',
                 CC_CONFIG_PATH=str(wdir / 'cc.config.json'))
        for k in ('CC_ADMIN_PASSWORD', 'CC_SECRET_KEY'):
            e[k] = secrets.token_hex(32)
        sys.path[:0] = [str(ROOT / 'python')]
        from context_compiler.runtime_api import new_seed
        e['CC_RUNTIME_KEY_MAIN'] = new_seed()
        e['CC_RUNTIME_SIGNING_KEY'] = 'env:CC_RUNTIME_KEY_MAIN'
        (wdir / 'cc.config.json').write_text('{}')
        save(state, wdir)
    state['db'] = guard.DEMO_DB
    seed(state, dsn)
    save(state, wdir)
    return state, dsn


def seed(state, dsn):
    sys.path[:0] = [str(ROOT / 'python')]
    import psycopg
    from context_compiler import catalog_store as catalog, workspace_store as ws
    from context_compiler import idp_store, runtime_store, project_store
    from context_compiler import eval_runner
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn).close()
    with psycopg.connect(dsn) as conn:
        catalog.ensure_schema(conn)
        conn.commit()
        eval_runner.ensure_schema(conn)
        ws.mirror_users(conn, [('admin', 'admin', True)], complete=False)
        cat = catalog.create_catalog(conn, 'Agent eval demo', 'demo-setup')
        namespace = catalog.create_namespace(conn, cat, 'Incident triage tools', 'demo-setup')
        for tool in TOOLS:
            catalog.add_asset(conn, namespace, 'tool', tool, 'Fixture tool, no real system', 'demo-setup')
        workspace = ws.create_workspace(conn, 'Agent eval demo', 'Isolated synthetic agent evaluation demo',
                                        [{'catalog': cat, 'access': 'read_write'}], namespace,
                                        ['admin'], [], False, 'demo-setup')
        principal = idp_store.create_service_principal(conn, 'agent-eval-demo-runtime', 'demo-setup')['principal_id']
        ws.set_member(conn, workspace, principal, 'user', 'demo-setup')
        runtime_store.set_runtime(conn, workspace, {'placement': 'proxy_or_embedded'}, 'demo-setup')
        catalog.set_grant(conn, principal, cat, 'read', 'demo-setup')
        catalog.set_grant(conn, 'admin', cat, 'manage', 'demo-setup')
        project = project_store.create_project(conn, workspace, 'incident-triage-agent',
                                               [principal, 'admin'], [cat], 'demo-setup')
        issued = ws.create_token(conn, workspace, principal, 'agent-eval-demo', 30)
        conn.commit()
    state.update(workspace=workspace, catalog=cat, namespace=namespace, project=project,
                 runtime_credential=issued['token'])


def serve(wdir, port):
    state = load(wdir)
    dsn = guard.resolve_dsn(state=state)
    os.environ.update(server_env(state, dsn, wdir))
    sys.path[:0] = [str(ROOT / 'python'), str(ROOT)]
    from context_compiler.dashboard import server
    import uvicorn
    server._proxy_status = lambda: {'reachable': False, 'reason': 'agent eval demo; no proxy'}
    server._claude_projects_root = lambda: Path(wdir) / 'empty-transcripts'
    app = server.create_app(dsn, bind_host=LOOPBACK)
    app.state.execution_mode = 'embedded'
    from fastapi.responses import RedirectResponse

    @app.middleware('http')
    async def home(request, call_next):
        if request.url.path == '/':
            return RedirectResponse('/w/' + state['workspace'] + '/runs', status_code=307)
        return await call_next(request)
    uvicorn.run(app, host=LOOPBACK, port=port, proxy_headers=False)


def health(url):
    import httpx
    try:
        return httpx.get(url + '/api/health', timeout=2).status_code in (200, 401)
    except httpx.HTTPError:
        return False


def start(args):
    import socket
    state, dsn = prepare(args.env_file, args.port, args.workspace_dir)
    if getattr(args, 'with_proxy', False):
        from . import proxy
        changed = proxy.ensure_env(state, args.proxy_port)
        save(state, args.workspace_dir)
        if changed and health(state['url']):  # a running dashboard lacks the gateway probe settings: restart it
            print('restarting the demo dashboard to pick up the gateway settings')
            stop(args)
            state = load(args.workspace_dir)
    if health(state['url']):
        print('Demo dashboard already running at ' + state['url'])
        if getattr(args, 'with_proxy', False):
            proxy.start(state, dsn, args.workspace_dir, args.proxy_port, save)
        return
    with socket.socket() as s:
        if s.connect_ex((LOOPBACK, args.port)) == 0:
            raise RuntimeError(f'port {args.port} is in use by another process; refusing')
    with (Path(args.workspace_dir) / 'dashboard.log').open('ab') as log:
        p = subprocess.Popen([sys.executable, '-m', 'demo.agent_eval_demo.stack', 'serve', '--port', str(args.port),
                              '--workspace-dir', str(args.workspace_dir), '--db', args.db],
                             cwd=ROOT, env=server_env(state, dsn, args.workspace_dir), stdout=log, stderr=log,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    state['dashboard_pid'] = p.pid
    save(state, args.workspace_dir)
    for _ in range(90):
        if p.poll() is not None:
            raise RuntimeError('demo dashboard exited; see .workspace/dashboard.log')
        if health(state['url']):
            print(f"Demo dashboard listening at {state['url']} (workspace {state['workspace']})")
            print('Sign in as admin; the password is the CC_ADMIN_PASSWORD value in demo/agent_eval_demo/.workspace/state.json')
            if getattr(args, 'with_proxy', False):
                proxy.start(state, dsn, args.workspace_dir, args.proxy_port, save)
            return
        time.sleep(1)
    raise RuntimeError('demo dashboard startup timed out')


def stop(args):
    import psutil
    state = load(args.workspace_dir)
    pid = state.get('dashboard_pid')
    if pid and psutil.pid_exists(pid):
        p = psutil.Process(pid)
        cmd = ' '.join(p.cmdline())
        if 'demo.agent_eval_demo.stack' not in cmd:
            raise RuntimeError('saved PID is not the demo dashboard; refusing to stop it')
        for c in p.children(recursive=True):
            if 'demo.agent_eval_demo.stack' in ' '.join(c.cmdline()):
                c.terminate()
        p.terminate()
        p.wait(15)
    from . import proxy
    proxy.stop(state)
    print('Demo dashboard stopped; database cc_agent_demo retained.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('command', choices=['start', 'serve', 'status', 'stop'])
    ap.add_argument('--port', type=int, default=guard.DEMO_PORT)
    ap.add_argument('--env-file', default=DEFAULT_ENV_FILE)
    ap.add_argument('--with-proxy', action='store_true', help='start: also the scratch proxy on --proxy-port (scratch database only)')
    ap.add_argument('--proxy-port', type=int, default=8761)
    ap.add_argument('--db', default=guard.DEMO_DB, help='scratch database name (must start with cc_agent_demo)')
    ap.add_argument('--gateway-lab', action='store_true', help='the gateway-lab stack: --with-proxy --db cc_agent_demo_gw '
                    '--port 8744 --workspace-dir .workspace/gw (isolated from the shared 8743 stack other work uses)')
    ap.add_argument('--workspace-dir', default=str(guard.WORKSPACE_DIR))
    a = ap.parse_args(argv)
    if a.gateway_lab:
        a.with_proxy, a.db, a.port = True, GATEWAY_DB, GATEWAY_PORT
        if a.workspace_dir == str(guard.WORKSPACE_DIR):
            a.workspace_dir = str(guard.WORKSPACE_DIR / 'gw')
    if not a.db.startswith('cc_agent_demo') or a.db == 'ccdb':
        raise guard.GuardError(f'refusing database {a.db!r}: scratch databases start with cc_agent_demo')
    guard.DEMO_DB = a.db
    if a.port in guard.LIVE_PORTS or a.proxy_port in guard.LIVE_PORTS:
        raise guard.GuardError(f'refusing live port {a.port} / {a.proxy_port}')
    if a.command == 'start':
        start(a)
    elif a.command == 'serve':
        serve(a.workspace_dir, a.port)
    elif a.command == 'stop':
        stop(a)
    else:
        st = load(a.workspace_dir)
        print(json.dumps({'url': st['url'], 'listening': health(st['url']), 'workspace': st.get('workspace')}))


if __name__ == '__main__':
    main()
