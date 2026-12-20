"""Ownership and hard-kill recovery.

Every run dir (`<temp>/cc-sandbox-e2e-<tag>`) holds:
- owner.json: the harness PID and its process creation time;
- pids.json: every child the harness started (PID, creation time, expected command line, cwd).

At startup, a crashed run's leftovers are recovered:
- a listed child is killed (`taskkill /T /F`) only if it is alive and its creation time, command line and cwd
  (when the OS lets us read it) all match the record: a reused PID never matches;
- a run dir is deleted only when its owner is dead;
- a container is removed only if its name starts with `cc-sandbox-e2e-`, it has the `cc-sandbox-e2e=1` label, and
  its owner is dead (or its owner.json is gone).

Children are also put in a Windows Job Object with KILL_ON_JOB_CLOSE (best effort): when the harness dies, even
from a hard kill, Windows kills them. If the job cannot be created or assigned, this falls back silently to the
startup recovery above.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import CONTAINER_LABEL, CONTAINER_PREFIX, OWNER_LABEL, is_sandbox_name

_WIN = sys.platform == "win32"
CREATED_TOLERANCE_S = 2.0


# ── process identity ──
def proc_info(pid: int):
    """{"pid", "created" (epoch s), "cmdline", "cwd" (None when unreadable)} for a live process, else None."""
    try:
        import psutil  # optional
        p = psutil.Process(pid)
        try:
            cwd = p.cwd()
        except Exception:
            cwd = None
        return {"pid": pid, "created": p.create_time(), "cmdline": " ".join(p.cmdline()), "cwd": cwd}
    except ImportError:
        pass
    except Exception:
        return None
    if not _WIN:
        try:
            st = os.stat(f"/proc/{pid}")
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            return {"pid": pid, "created": st.st_mtime, "cmdline": cmd, "cwd": os.readlink(f"/proc/{pid}/cwd")}
        except Exception:
            return None
    ps = ("$p = Get-CimInstance Win32_Process -Filter 'ProcessId=%d'; if ($p) { "
          "[pscustomobject]@{c=$p.CommandLine; t=([DateTimeOffset]$p.CreationDate).ToUnixTimeMilliseconds()} "
          "| ConvertTo-Json -Compress }" % int(pid))
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           text=True, timeout=30)
        out = (r.stdout or "").strip()
        if not out:
            return None
        d = json.loads(out)
        return {"pid": pid, "created": float(d["t"]) / 1000.0, "cmdline": d.get("c") or "", "cwd": None}
    except Exception:
        return None


def _norm(s) -> str:
    return " ".join(str(s or "").replace("\\", "/").replace('"', "").lower().split())


def matches(record: dict, info) -> bool:
    """Whether a live process is the child described by `record` (pids.json entry). All must hold: alive, creation
    time within tolerance, the expected command line (normalised: case, slashes, quotes, spaces), and the run dir
    as cwd when the cwd is readable. The expected command line embeds the run dir, so it is unique per run."""
    if not info or not record:
        return False
    if abs(float(info.get("created") or 0) - float(record.get("created") or -1e9)) > CREATED_TOLERANCE_S:
        return False
    if not record.get("cmdline") or _norm(info.get("cmdline")) != _norm(record["cmdline"]):
        return False
    if info.get("cwd") is not None and _norm(info["cwd"]).rstrip("/") != _norm(record.get("cwd")).rstrip("/"):
        return False
    return True


def kill_tree(pid: int) -> None:
    if _WIN:
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(int(pid), 9)
        except Exception:
            pass


# ── owner / pids files ──
def write_owner(work_dir: Path) -> dict:
    me = proc_info(os.getpid()) or {}
    rec = {"pid": os.getpid(), "created": me.get("created"), "started": time.time()}
    (work_dir / "owner.json").write_text(json.dumps(rec))
    return rec


def _read_json(p: Path):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def owner_alive(work_dir: Path, info_fn=proc_info) -> bool:
    """The run dir's harness is still running (same PID *and* creation time)."""
    rec = _read_json(work_dir / "owner.json")
    if not rec or not rec.get("pid"):
        return False
    if int(rec["pid"]) == os.getpid():
        return True
    info = info_fn(int(rec["pid"]))
    if not info:
        return False
    return rec.get("created") is None or abs(float(info["created"]) - float(rec["created"])) <= CREATED_TOLERANCE_S


def record_child(work_dir: Path, name: str, pid: int, cmdline: str, cwd: str, info_fn=proc_info) -> None:
    p = work_dir / "pids.json"
    data = _read_json(p) or []
    info = info_fn(pid) or {}
    data.append({"name": name, "pid": pid, "created": info.get("created"), "cmdline": cmdline, "cwd": cwd})
    p.write_text(json.dumps(data))


def recover_stale_runs(temp_root: Path, info_fn=proc_info, kill_fn=kill_tree, log=print) -> dict:
    """Kill the matching children of dead owners' run dirs and delete those dirs. Never touches a live owner's dir
    or any process that does not match its record exactly."""
    killed, removed = [], []
    for d in sorted(Path(temp_root).glob(CONTAINER_PREFIX + "*")):
        if not d.is_dir() or not is_sandbox_name(d.name) or owner_alive(d, info_fn):
            continue
        for rec in _read_json(d / "pids.json") or []:
            info = info_fn(int(rec.get("pid") or 0)) if rec.get("pid") else None
            if matches(rec, info):
                kill_fn(int(rec["pid"]))
                killed.append(rec["pid"])
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    if killed or removed:
        log(f"[sandbox] recovered crashed runs: killed {killed}, removed {removed}")
    return {"killed": killed, "removed": removed}


def containers_to_remove(ps_lines, temp_root: Path, info_fn=proc_info) -> list:
    """From `docker ps -a --format '{{.Names}}\t{{.Label "cc-sandbox-e2e"}}\t{{.Label "cc-sandbox-owner-pid"}}'`
    output: the names that are ours (exact prefix + label) and whose owner is dead or whose owner.json is gone."""
    out = []
    for line in ps_lines:
        parts = (line.rstrip("\r\n").split("\t") + ["", "", ""])[:3]
        name, label, owner_pid = parts
        if not is_sandbox_name(name) or label != "1":
            continue
        run_dir = Path(temp_root) / name
        if not (run_dir / "owner.json").exists():
            out.append(name)
            continue
        rec = _read_json(run_dir / "owner.json") or {}
        if owner_pid and str(rec.get("pid")) != owner_pid:  # label and owner file disagree: trust neither as alive
            out.append(name)
            continue
        if not owner_alive(run_dir, info_fn):
            out.append(name)
    return out


DOCKER_PS_FORMAT = "{{.Names}}\t{{.Label \"%s\"}}\t{{.Label \"%s\"}}" % (CONTAINER_LABEL, OWNER_LABEL)


# ── Windows Job Object (best effort) ──
class JobObject:
    """KILL_ON_JOB_CLOSE job for our children: closes (and kills them) when the harness process dies."""

    def __init__(self):
        self.handle = None
        if not _WIN:
            return
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32.CreateJobObjectW.restype = wintypes.HANDLE
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(wintypes.HANDLE(h), 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(wintypes.HANDLE(h))
                return
            self._k32, self.handle = k32, h
        except Exception:
            self.handle = None

    def assign(self, popen) -> bool:
        if not self.handle:
            return False
        try:
            from ctypes import wintypes
            return bool(self._k32.AssignProcessToJobObject(wintypes.HANDLE(self.handle),
                                                           wintypes.HANDLE(int(popen._handle))))
        except Exception:
            return False
