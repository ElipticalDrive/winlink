"""Elevated guest maintenance through the (non-elevated) agent, without a UAC bypass.

C:\\ProgramData\\winlink is writable by Users (the agent lives and self-updates there), so files that
run as SYSTEM are either ACL-locked (setup.ps1, setup.cmd, update.key) or HMAC-SHA256-signed with
config `guest_key`, a copy of which (update.key) only SYSTEM/Administrators can read:

* push_setup(): stage setup.ps1.new + .sig; the SYSTEM boot task (or a job trigger) installs it.
* run_job(): stage job-<id>.ps1 + .sig, write Application event (source winlink, id 4711) which
  triggers the SYSTEM task \\winlink\\jobs; its output appears as job-<id>.out.

The very first deployment of the signing setup.ps1 onto an install made before it existed is a
plain put of setup.ps1 + update.key while the folder was still user-writable (bootstrap()).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from . import config
from .agentclient import AgentClient

DST = r"C:\ProgramData\winlink"
EVENT_ID = 4711


def sign(data: bytes, key: str) -> str:
    return hmac.new(key.strip().encode("ascii"), data, hashlib.sha256).hexdigest()


def _setup_ps1() -> bytes:
    return (config.REPO_DIR / "guest" / "unattend" / "setup.ps1").read_bytes()


def _trigger_cmd() -> str:
    return ("powershell.exe -NoProfile -NonInteractive -Command "
            f"\"Write-EventLog -LogName Application -Source winlink -EventId {EVENT_ID} -Message run\"")


def bootstrap(ag: AgentClient, cfg: config.Config) -> None:
    """One-time: plain put of the signing setup.ps1 and the key (works only while unlocked)."""
    ag.put("update.key", cfg.guest_key.encode())
    ag.put("setup.ps1", _setup_ps1())


def push_setup(ag: AgentClient, cfg: config.Config, trigger: bool = True) -> None:
    data = _setup_ps1()
    ag.put("setup.ps1.new", data)
    ag.put("setup.ps1.new.sig", sign(data, cfg.guest_key).encode())
    if trigger:
        ag.exec(_trigger_cmd(), timeout=30)


def run_job(ag: AgentClient, cfg: config.Config, script: str, timeout: float = 300) -> str:
    """Run a PowerShell script as SYSTEM in the guest and return its output."""
    jid = f"job-{int(time.time())}-{secrets.token_hex(3)}"
    data = script.encode("utf-8-sig")
    ag.put(f"{jid}.ps1", data)
    ag.put(f"{jid}.ps1.sig", sign(data, cfg.guest_key).encode())
    r = ag.exec(_trigger_cmd(), timeout=30)
    if r.get("code"):
        raise RuntimeError(f"could not trigger the job task: {r.get('output')}")
    deadline = time.monotonic() + timeout
    out = DST + "\\" + jid + ".out"
    while time.monotonic() < deadline:
        time.sleep(2)
        r = ag.exec(f'cmd.exe /c if exist "{out}" (type "{out}" & del "{out}") else (exit 3)', timeout=60)
        if r.get("code") != 3:
            return r.get("output") or ""
    raise TimeoutError(f"no output from {jid} after {timeout:.0f}s (is the \\winlink\\jobs task installed?)")
