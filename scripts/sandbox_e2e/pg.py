"""Throwaway Postgres in Docker. Only cc-sandbox-e2e-* containers we own (or whose owner is dead) are touched."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from .config import CONTAINER_LABEL, OWNER_LABEL, SANDBOX_DB, SANDBOX_HOST, SandboxConfig, UnsafeConfig, check_dsn, \
    is_sandbox_name
from . import recovery


def docker_available() -> bool:
    exe = shutil.which("docker")
    if not exe:
        return False
    try:
        return subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                              timeout=20).returncode == 0
    except Exception:
        return False


def _docker(*args, check=True, timeout=120):
    exe = shutil.which("docker")
    if not exe:
        raise RuntimeError("docker is not on PATH")
    r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {r.stderr.strip()[:400]}")
    return r


def remove_stale(temp_root: Path, docker=_docker, info_fn=recovery.proc_info) -> list:
    """Remove leftover sandbox containers of crashed runs (recovery.containers_to_remove: exact name prefix, our
    label, owner dead or owner.json gone). A concurrent sandbox with a live owner keeps its Postgres."""
    r = docker("ps", "-a", "--filter", f"label={CONTAINER_LABEL}=1", "--format", recovery.DOCKER_PS_FORMAT,
               check=False)
    names = recovery.containers_to_remove((r.stdout or "").splitlines(), temp_root, info_fn)
    for name in names:
        if is_sandbox_name(name):  # re-checked right before the call
            docker("rm", "-f", name, check=False)
    return names


class SandboxPostgres:
    def __init__(self, cfg: SandboxConfig, docker=_docker):
        self.cfg, self._docker = cfg, docker
        self.started = False

    @property
    def name(self) -> str:
        if not is_sandbox_name(self.cfg.container_name):
            raise UnsafeConfig("bad container name")
        return self.cfg.container_name

    def start(self, timeout=90.0):
        cfg = self.cfg
        check_dsn(cfg.dsn, cfg)
        self.started = True  # from here on close() removes the container by name, whatever happens
        try:
            self._docker("run", "-d", "--name", self.name, "--label", f"{CONTAINER_LABEL}=1",
                         "--label", f"{OWNER_LABEL}={os.getpid()}",
                         "-e", f"POSTGRES_PASSWORD={cfg.pg_password}", "-e", f"POSTGRES_DB={SANDBOX_DB}",
                         "-p", f"{SANDBOX_HOST}:{cfg.pg_port}:5432", cfg.pg_image, timeout=300)
        except subprocess.TimeoutExpired:
            self.stop()
            raise RuntimeError("docker run timed out; the sandbox container was removed")
        self.wait_ready(timeout)
        return self

    def wait_ready(self, timeout=90.0):
        import psycopg
        deadline, last = time.time() + timeout, None
        while time.time() < deadline:
            try:
                with psycopg.connect(self.cfg.dsn, connect_timeout=3) as conn:
                    conn.execute("SELECT 1")
                return
            except Exception as e:  # starting up (the image restarts once after initdb)
                last = type(e).__name__
                time.sleep(1.0)
        raise RuntimeError(f"sandbox Postgres not ready after {timeout:.0f}s ({last})")

    def down(self):
        """Stop our own container (data kept): the proxy sees the database go away."""
        self._docker("stop", "-t", "2", self.name, timeout=60)

    def up(self, timeout=60.0):
        self._docker("start", self.name, timeout=60)
        self.wait_ready(timeout)

    def stop(self):
        if self.started:
            self._docker("rm", "-f", self.name, check=False, timeout=60)  # by our own name only
            self.started = False
