"""The scratch stack's OWN proxy (optional): a second proxy instance, never the live one.

    python -m demo.agent_eval_demo.stack start --with-proxy     # dashboard 8743 + proxy 8761, both on cc_agent_demo
    python -m demo.agent_eval_demo.stack stop                   # stops both

What it is: `proxy/cc_proxy.py` started as a separate process in shared mode on 127.0.0.1:8761 with its database set to
the scratch database (CC_PROXY_DSN = the stack's cc_agent_demo DSN, nothing else), a config file inside the stack's
.workspace (so the live cc.config.json is never read), and a private home directory (the outbox, checkpoint and vault
files go under .workspace/proxy-home, never ~/.context-compiler of the live install). It exists so the lab can exercise
the MCP and A2A gateways, which answer in shared mode only. Model traffic is not routed through it (CC_UPSTREAM is a
dead address); only /mcp/... and /a2a/... matter here.

Refused: ports 8741/8760 (guard), any database but cc_agent_demo, any non-loopback host.
"""
from __future__ import annotations

import base64
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from . import guard

PROXY_PORT = 8761
LOOPBACK = '127.0.0.1'
#: Settings both the dashboard (probes) and the proxy (traffic) need to reach the lab's loopback servers over http.
GATEWAY_ENV = ('CC_MCP_ALLOW_LOOPBACK_HTTP', 'CC_A2A_ALLOW_LOOPBACK_HTTP')


def _b64_seed() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


def ensure_env(state: dict, port: int = PROXY_PORT) -> bool:
    """Add the gateway settings to the saved stack environment (idempotent). True when something was added, which
    means a running dashboard must be restarted to pick it up."""
    e = state.setdefault('environment', {})
    before = dict(e)
    for k in GATEWAY_ENV:
        e.setdefault(k, '1')
    e.setdefault('CC_A2A_KEY_LAB', _b64_seed())
    e.setdefault('CC_A2A_SIGNING_KEY', 'env:CC_A2A_KEY_LAB')
    e.setdefault('CC_A2A_PAIRWISE_KEY', _b64_seed())
    e['CC_A2A_PUBLIC_URL'] = f'http://{LOOPBACK}:{port}'
    state['proxy_url'] = f'http://{LOOPBACK}:{port}'
    return e != before


def proxy_env(state: dict, dsn: str, wdir, port: int) -> dict:
    from .stack import server_env
    wdir = Path(wdir)
    home = wdir / 'proxy-home'
    home.mkdir(parents=True, exist_ok=True)
    env = server_env(state, dsn, wdir)
    env.update(CC_PROXY_DSN=dsn, CC_PROXY_PORT=str(port), CC_PROXY_HOST=LOOPBACK, CC_CONFIG_FILE=str(wdir / 'cc.config.json'),
               CC_UPSTREAM='http://127.0.0.1:9', CC_PROXY_PROMPT_SCORING='0', CC_PROXY_OTEL='0', CC_VAULT='0',
               CC_OUTBOX_DIR=str(home / 'outbox'), CC_CHECKPOINT_DIR=str(home / 'checkpoint'),
               CC_HANDOFF_KEY_PATH=str(home / 'handoff.key'), CC_REPLICA_ID='lab-proxy',
               ANTHROPIC_API_KEY='sk-ant-lab-not-a-key', OPENAI_API_KEY='sk-lab-not-a-key',
               USERPROFILE=str(home), HOME=str(home))
    env.pop('CC_PROXY_NO_DB', None)
    if guard.dbname(env['CC_PROXY_DSN']) != guard.DEMO_DB:
        raise guard.GuardError('the lab proxy only runs against the scratch database')
    return env


def health(url: str) -> bool:
    import httpx
    try:
        return httpx.get(url + '/__cc_status', timeout=2, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


def start(state: dict, dsn: str, wdir, port: int = PROXY_PORT, save=None) -> str:
    import socket
    if port in guard.LIVE_PORTS:
        raise guard.GuardError(f'refusing live port {port}')
    url = guard.assert_demo_url(f'http://{LOOPBACK}:{port}')
    if health(url):
        print('Lab proxy already running at ' + url)
        return url
    with socket.socket() as s:
        if s.connect_ex((LOOPBACK, port)) == 0:
            raise RuntimeError(f'port {port} is in use by another process; refusing')
    root = Path(__file__).resolve().parents[2]
    with (Path(wdir) / 'proxy.log').open('ab') as log:
        p = subprocess.Popen([sys.executable, str(root / 'proxy' / 'cc_proxy.py')], cwd=root,
                             env=proxy_env(state, dsn, wdir, port), stdout=log, stderr=log,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    state['proxy_pid'] = p.pid
    if save:
        save(state, wdir)
    for _ in range(90):
        if p.poll() is not None:
            raise RuntimeError('lab proxy exited; see .workspace/proxy.log')
        if health(url):
            print(f'Lab proxy listening at {url} (scratch database {guard.DEMO_DB}; the live proxy 8760 is not involved)')
            return url
        time.sleep(1)
    raise RuntimeError('lab proxy startup timed out; see .workspace/proxy.log')


def stop(state: dict) -> None:
    import psutil
    pid = state.get('proxy_pid')
    if pid and psutil.pid_exists(pid):
        p = psutil.Process(pid)
        cmd = ' '.join(p.cmdline())
        if 'cc_proxy.py' not in cmd:
            raise RuntimeError('saved PID is not the lab proxy; refusing to stop it')
        for c in p.children(recursive=True):
            c.terminate()
        p.terminate()
        p.wait(15)
        print('Lab proxy stopped.')
