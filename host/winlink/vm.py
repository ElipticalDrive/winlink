"""QEMU/KVM process management for the winlink Windows VM (unprivileged, no libvirt)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import config, identity

STATE = config.STATE_DIR
RUN = config.RUNTIME_DIR
DISK_DIR = STATE / "disk"
DISK_PATH = DISK_DIR / "windows.img"
VARS_PATH = STATE / "OVMF_VARS.fd"
VARS_MODE_PATH = STATE / "OVMF_VARS.mode"
SMBIOS_DIR = STATE / "smbios"
SSDT_PATH = STATE / "ssdt-sensors.aml"
SENSORS_PIDFILE = RUN / "sensors.pid"
SENSORS_LOG = STATE / "sensors.log"
LOG_PATH = STATE / "qemu.log"
CMDLINE_PATH = STATE / "qemu.cmdline"
PIDFILE = RUN / "qemu.pid"
QMP_SOCK = RUN / "qmp.sock"
SWTPM_SOCK = RUN / "swtpm.sock"
SWTPM_PIDFILE = RUN / "swtpm.pid"
TPM_DIR = STATE / "tpm"

OVMF_DIR = Path("/usr/share/edk2/ovmf")
OVMF = {
    True: (OVMF_DIR / "OVMF_CODE.secboot.fd", OVMF_DIR / "OVMF_VARS.secboot.fd"),
    False: (OVMF_DIR / "OVMF_CODE.fd", OVMF_DIR / "OVMF_VARS.fd"),
}

GUEST_RDP_PORT = 3389
GUEST_AGENT_PORT = 47700


class VMError(RuntimeError):
    pass


class QMPError(VMError):
    pass


@dataclass
class LaunchOptions:
    """Extra knobs used by the installer / console; defaults = the final stealth config."""
    cdrom: Path | None = None        # installer ISO (ide-cd)
    stick: Path | None = None        # FAT image attached as a read-only removable USB stick
    display: str | None = None       # override cfg.display: "none" | "vga" | "gtk"
    no_reboot: bool = False          # QEMU exits when the guest reboots (install phase detection)
    daemonize: bool = True


# ----------------------------------------------------------------------------------------------
# process state
# ----------------------------------------------------------------------------------------------

def _pid() -> int | None:
    try:
        pid = int(PIDFILE.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    if b"qemu" not in cmd or str(QMP_SOCK).encode() not in cmd:
        return None
    return pid


def is_running() -> bool:
    return _pid() is not None


def _cleanup_runtime() -> None:
    for p in (PIDFILE, QMP_SOCK):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


# ----------------------------------------------------------------------------------------------
# QMP
# ----------------------------------------------------------------------------------------------

def _qmp_recv(f) -> dict:
    while True:
        line = f.readline()
        if not line:
            raise QMPError("QMP connection closed")
        msg = json.loads(line)
        if "event" in msg:
            continue
        return msg


def qmp_call(cmd: str, args: dict | None = None, timeout: float = 30) -> dict:
    """Execute one QMP command and return its result."""
    if not QMP_SOCK.exists():
        raise QMPError("VM is not running (no QMP socket)")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(QMP_SOCK))
        f = s.makefile("rwb", buffering=0)
        f.readline()  # greeting
        f.write(b'{"execute":"qmp_capabilities"}\n')
        _qmp_recv(f)
        msg = {"execute": cmd}
        if args:
            msg["arguments"] = args
        f.write(json.dumps(msg).encode() + b"\n")
        resp = _qmp_recv(f)
    except (OSError, ValueError) as e:
        raise QMPError(f"QMP {cmd} failed: {e}") from e
    finally:
        s.close()
    if "error" in resp:
        raise QMPError(f"QMP {cmd}: {resp['error'].get('desc', resp['error'])}")
    return resp.get("return", {})


def qmp(cmd: str, **args) -> dict:
    """qmp_call with keyword arguments ('_' in a name is translated to '-')."""
    return qmp_call(cmd, {k.replace("_", "-"): v for k, v in args.items()})


# ----------------------------------------------------------------------------------------------
# disk / firmware prep
# ----------------------------------------------------------------------------------------------

def idema_bytes(size_gb: int) -> int:
    """Exact byte size of a "<size_gb> GB" drive (IDEMA LBA1-03), e.g. 128 -> 128,035,676,160."""
    if size_gb <= 50:
        return size_gb * 1000 ** 3
    return (97696368 + 1953504 * (size_gb - 50)) * 512


def host_topology() -> tuple[int, int]:
    """(physical cores, threads per core) of the host."""
    try:
        sib = Path("/sys/devices/system/cpu/cpu0/topology/thread_siblings_list").read_text().strip()
        tpc = sum((int(b) - int(a) + 1) if "-" in part else 1
                  for part in sib.split(",") for a, _, b in [part.partition("-")])
    except (OSError, ValueError):
        tpc = 2
    n = os.cpu_count() or 2
    return max(1, n // max(1, tpc)), max(1, tpc)


def topology(cfg: config.Config) -> tuple[int, int, int]:
    """(vcpus, cores, threads per core) from cfg.cpus (int or "host")."""
    if str(cfg.cpus).strip().lower() == "host":
        cores, tpc = host_topology()
        return cores * tpc, cores, tpc
    cpus = max(1, int(cfg.cpus))
    tpc = 2 if cpus >= 2 and cpus % 2 == 0 else 1
    return cpus, cpus // tpc, tpc


def create_disk(size_gb: int, force: bool = False) -> Path:
    """Sparse raw disk inside a NOCOW (chattr +C) directory (must be set before the file exists).
    Sized like a real drive of that nominal capacity (IDEMA) so it matches the emulated SSD model."""
    DISK_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(["chattr", "+C", str(DISK_DIR)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if DISK_PATH.exists() and force:
        DISK_PATH.unlink()
    if not DISK_PATH.exists():
        fd = os.open(DISK_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.ftruncate(fd, idema_bytes(size_gb))
        finally:
            os.close(fd)
    elif DISK_PATH.stat().st_size < idema_bytes(size_gb):
        os.truncate(DISK_PATH, idema_bytes(size_gb))   # grow only (setup.ps1 extends C: at boot)
    return DISK_PATH


def disk_used_bytes() -> int:
    try:
        return DISK_PATH.stat().st_blocks * 512
    except OSError:
        return 0


def ensure_vars(secure_boot: bool, reset: bool = False) -> Path:
    mode = "secboot" if secure_boot else "plain"
    cur = VARS_MODE_PATH.read_text().strip() if VARS_MODE_PATH.exists() else None
    if reset or not VARS_PATH.exists() or cur != mode:
        shutil.copyfile(OVMF[secure_boot][1], VARS_PATH)
        os.chmod(VARS_PATH, 0o600)
        VARS_MODE_PATH.write_text(mode + "\n")
    return VARS_PATH


# ----------------------------------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------------------------------

def _blockdev(node: str, path: Path, read_only: bool = False, direct: bool = False, discard: bool = False) -> str:
    spec = {"driver": "raw", "node-name": node, "read-only": read_only,
            "file": {"driver": "file", "filename": str(path)}}
    if direct:
        spec["cache"] = {"direct": True, "no-flush": False}
        spec["file"]["aio"] = "io_uring"
    if discard:
        spec["discard"] = "unmap"
        spec["detect-zeroes"] = "unmap"
    return json.dumps(spec, separators=(",", ":"))


def build_cmdline(cfg: config.Config, ident: dict, opts: LaunchOptions | None = None) -> list[str]:
    opts = opts or LaunchOptions()
    display = opts.display or cfg.display or "none"
    cpus, cores, threads = topology(cfg)
    code, _ = OVMF[bool(cfg.secure_boot)]

    machine = ["q35", "vmport=off", "hpet=on", "usb=off", "smbios-entry-point-type=64",
               f"x-oem-id={ident['acpi_oem_id'][:6]}", f"x-oem-table-id={ident['acpi_oem_table_id'][:8]}"]
    if cfg.secure_boot:
        machine.append("smm=on")
    if cfg.stealth:
        cpu = "host,-hypervisor,kvm=off,migratable=off,+invtsc,+topoext"
        if not cfg.nested_virt:
            cpu += ",-svm"
    else:
        cpu = "host,migratable=off,+invtsc,+topoext,hv-relaxed,hv-vapic,hv-spinlocks=0x1fff,hv-time"
    cpu += cfg.cpu_extra or ""

    a = [cfg.qemu, "-name", "winlink,process=winlink-vm", "-nodefaults", "-no-user-config",
         "-machine", ",".join(machine), "-accel", "kvm",
         "-cpu", cpu,
         "-smp", f"{cpus},sockets=1,dies=1,cores={cores},threads={threads}",
         "-m", str(int(cfg.memory_mb)),
         "-overcommit", "mem-lock=off",
         "-uuid", ident["uuid"].lower(),
         *[x for p in sorted(SMBIOS_DIR.glob("smbios-*.bin")) for x in ("-smbios", f"file={p}")],
         "-rtc", "base=localtime,driftfix=slew",
         "-global", "kvm-pit.lost_tick_policy=delay",
         "-global", "ICH9-LPC.disable_s3=1",
         "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
         "-drive", f"if=pflash,format=raw,unit=1,file={VARS_PATH}",
         "-boot", "strict=off",
         ]
    if getattr(cfg, "sensors", False) and SSDT_PATH.exists() and not (opts.cdrom or opts.stick):
        a += ["-acpitable", f"file={SSDT_PATH}"]
    if cfg.secure_boot:
        a += ["-global", "driver=cfi.pflash01,property=secure,value=on"]

    # storage: built-in ICH9 AHCI (bus ide.0..ide.5)
    a += ["-blockdev", _blockdev("disk0", DISK_PATH, direct=True, discard=True),
          "-device", (f"ide-hd,bus=ide.0,drive=disk0,model={ident['disk_model']},serial={ident['disk_serial']},"
                      f"ver={ident['disk_fw']},rotation_rate=1,wwn={ident['disk_wwn']},bootindex=0")]
    if opts.cdrom:
        a += ["-blockdev", _blockdev("cd0", Path(opts.cdrom), read_only=True),
              "-device", (f"ide-cd,bus=ide.1,drive=cd0,model={ident['cdrom_model']},"
                          f"serial={ident['cdrom_serial']},ver={ident['cdrom_fw']},bootindex=1")]
    if opts.stick or getattr(cfg, "usb", False):
        a += ["-device", "nec-usb-xhci,id=xhci,bus=pcie.0,addr=0x3"]
    if opts.stick:
        a += ["-blockdev", _blockdev("stick0", Path(opts.stick), read_only=True),
              "-device", f"usb-storage,bus=xhci.0,drive=stick0,removable=on,serial={ident['usb_serial']}"]

    # network: user-mode NAT, only RDP + agent forwarded, bound to loopback
    net = ("user,id=net0,net=192.168.1.0/24,host=192.168.1.1,dns=192.168.1.254,dhcpstart=192.168.1.100,"
           f"hostname={ident['computer_name']},"
           f"hostfwd=tcp:127.0.0.1:{cfg.rdp_port}-:{GUEST_RDP_PORT},"
           f"hostfwd=tcp:127.0.0.1:{cfg.agent_port}-:{GUEST_AGENT_PORT}")
    a += ["-netdev", net, "-device", f"e1000e,netdev=net0,mac={ident['mac'].lower()},romfile=,subsys=0xa01f,bus=pcie.0,addr=0x2"]

    # TPM (optional; swtpm is an identifiable software TPM)
    if cfg.tpm:
        a += ["-chardev", f"socket,id=chrtpm,path={SWTPM_SOCK}",
              "-tpmdev", "emulator,id=tpm0,chardev=chrtpm", "-device", "tpm-crb,tpmdev=tpm0"]

    # display
    if display == "none":
        a += ["-vga", "none", "-display", "none"]
    elif display == "vga":
        a += ["-device", "VGA,bus=pcie.0,addr=0x1", "-display", "none"]
    else:  # gtk / sdl console (foreground only)
        a += ["-device", "VGA,bus=pcie.0,addr=0x1", "-display", display]

    a += ["-serial", "none", "-parallel", "none", "-monitor", "none",
          "-qmp", f"unix:{QMP_SOCK},server=on,wait=off",
          "-pidfile", str(PIDFILE), "-msg", "timestamp=on"]
    if opts.no_reboot:
        a.append("-no-reboot")
    if opts.daemonize:
        a.append("-daemonize")
    return a


def _start_swtpm() -> None:
    if SWTPM_SOCK.exists():
        try:
            pid = int(SWTPM_PIDFILE.read_text())
            os.kill(pid, 0)
            return
        except (OSError, ValueError):
            pass
    TPM_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(["swtpm", "socket", "--tpm2", "--tpmstate", f"dir={TPM_DIR}",
                    "--ctrl", f"type=unixio,path={SWTPM_SOCK}", "--pid", f"file={SWTPM_PIDFILE}",
                    "--log", f"file={STATE / 'swtpm.log'}", "--terminate", "--daemon"], check=True)


def launch(cfg: config.Config | None = None, opts: LaunchOptions | None = None) -> int:
    """Start QEMU with the given options; returns the QEMU pid (daemonized) or exit code (foreground)."""
    cfg = cfg or config.load()
    opts = opts or LaunchOptions()
    if is_running():
        raise VMError("VM already running")
    config.ensure_dirs()
    if not DISK_PATH.exists():
        raise VMError(f"no disk image at {DISK_PATH}; run `winlink setup` first")
    if cfg.installed and DISK_PATH.stat().st_size < idema_bytes(int(cfg.disk_gb)):
        create_disk(int(cfg.disk_gb))       # grow only; setup.ps1 extends C: at the next boot
    ident = identity.load(cfg)
    cpus, cores, threads = topology(cfg)
    install = bool(opts.cdrom or opts.stick)     # no sensor devices while Windows is being installed
    reading, parts = _sensor_setup(cfg, ident, install=install)
    extras = []
    if getattr(cfg, "smbios_laptop", False):
        extras = identity.laptop_structs(reading.battery if parts.battery else None, sensors=True)
    identity.write_smbios(ident, cpus, int(cfg.memory_mb), SMBIOS_DIR, cores=cores, threads=cores * threads,
                          extras=extras)
    ensure_vars(bool(cfg.secure_boot))
    _cleanup_runtime()
    if cfg.tpm:
        _start_swtpm()
    argv = build_cmdline(cfg, ident, opts)
    CMDLINE_PATH.write_text(" ".join(_shquote(x) for x in argv) + "\n")
    with open(LOG_PATH, "ab") as log:
        log.write(f"\n=== {time.strftime('%F %T')} launch: {' '.join(argv)}\n".encode())
        log.flush()
        if not opts.daemonize:
            return subprocess.call(argv, stdout=log, stderr=log)
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    if r.returncode != 0:
        tail = LOG_PATH.read_text(errors="replace").splitlines()[-15:]
        raise VMError("QEMU failed to start:\n" + "\n".join(tail))
    for _ in range(50):
        pid = _pid()
        if pid and QMP_SOCK.exists():
            if getattr(cfg, "sensors", False) and not install:
                start_forwarder(cfg)
            return pid
        time.sleep(0.1)
    raise VMError("QEMU started but pidfile/QMP socket did not appear")


# ----------------------------------------------------------------------------------------------
# sensor forwarding (see winlink.sensors)
# ----------------------------------------------------------------------------------------------

def _sensor_setup(cfg: config.Config, ident: dict, install: bool = False):
    """Read the host sensors once and (re)build the sensor SSDT with them as baked-in defaults."""
    from . import sensors
    parts = sensors.Parts(battery=bool(getattr(cfg, "sensors_battery", True)),
                          lid=bool(getattr(cfg, "sensors_lid", True)),
                          thermal=bool(getattr(cfg, "sensors_thermal", True)),
                          fans=bool(getattr(cfg, "sensors_fans", True)))
    try:
        reading = sensors.read_host(getattr(cfg, "sensors_root", "/") or "/")
    except OSError:
        reading = sensors.Reading()
    if not parts.thermal:
        reading.temp_dk = sensors.Reading.temp_dk
    if getattr(cfg, "sensors", False) and not install:
        SSDT_PATH.write_bytes(sensors.build_ssdt(reading, parts, ident["acpi_oem_id"], ident["acpi_oem_table_id"]))
    elif SSDT_PATH.exists():
        SSDT_PATH.unlink()
    return reading, parts


def forwarder_pid(qemu_pid: int | None = None) -> int | None:
    """Pid of the running forwarder (bound to qemu_pid, if given)."""
    try:
        pid = int(SENSORS_PIDFILE.read_text().strip())
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if b"winlink.sensors" in argv and (qemu_pid is None or str(qemu_pid).encode() in argv):
            return pid
    except (OSError, ValueError):
        pass
    return None


def start_forwarder(cfg: config.Config) -> int | None:
    """Detached `python3 -m winlink.sensors forward`: lives exactly as long as QEMU (it polls the
    QEMU pid), independent of the RDP session daemon, so `vm start` alone gets live sensors."""
    qpid = _pid()
    if qpid is None:
        return None
    if forwarder_pid(qpid):
        return forwarder_pid(qpid)
    stop_forwarder()         # one left over from a previous QEMU (it notices the exit only on its next poll)
    import sys
    env = dict(os.environ, PYTHONPATH=str(config.REPO_DIR / "host"))
    with open(SENSORS_LOG, "ab") as log:
        p = subprocess.Popen([sys.executable, "-m", "winlink.sensors", "forward", "--qemu-pid", str(qpid),
                              "--root", str(getattr(cfg, "sensors_root", "/") or "/"),
                              "--interval", str(getattr(cfg, "sensors_interval", 5.0)),
                              *([] if getattr(cfg, "sensors_thermal", True) else ["--no-thermal"])],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                             start_new_session=True, cwd="/")
    SENSORS_PIDFILE.write_text(f"{p.pid}\n")
    return p.pid


def stop_forwarder(timeout: float = 3.0) -> None:
    pid = forwarder_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and Path(f"/proc/{pid}").exists():
            time.sleep(0.05)
    try:
        SENSORS_PIDFILE.unlink()
    except FileNotFoundError:
        pass


def _shquote(s: str) -> str:
    import shlex
    return shlex.quote(s)


# ----------------------------------------------------------------------------------------------
# public API
# ----------------------------------------------------------------------------------------------

def start(wait: bool = True, timeout: float = 180) -> None:
    """Start the VM in its final configuration (idempotent). With wait, block until RDP answers."""
    cfg = config.load()
    if not is_running():
        launch(cfg)
    else:
        _resume_quietly()    # left paused by a daemon that died around a host sleep
    if wait and not wait_rdp(timeout):
        raise VMError(f"RDP did not come up within {timeout:.0f}s (see {LOG_PATH})")


def pause(timeout: float = 4.0) -> bool:
    """Freeze the vCPUs (QMP stop); the guest does not notice. True if this call paused it.

    The default timeout stays below logind's InhibitDelayMaxSec (5 s): this runs while the host
    is waiting to go to sleep.
    """
    if not is_running():
        return False
    if qmp_call("query-status", timeout=timeout).get("status") != "running":
        return False
    qmp_call("stop", timeout=timeout)
    return True


def resume(timeout: float = 10.0) -> bool:
    """Continue a paused guest (QMP cont). True if it was paused."""
    if not is_running():
        return False
    if qmp_call("query-status", timeout=timeout).get("status") != "paused":
        return False
    qmp_call("cont", timeout=timeout)
    return True


def _resume_quietly() -> None:
    try:
        resume()
    except QMPError:
        pass


def wait_exit(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_running():
            _cleanup_runtime()
            return True
        time.sleep(0.5)
    return not is_running()


def stop(timeout: float = 90, force: bool = False) -> None:
    """ACPI power button, re-pressed periodically; escalate to QMP quit, then SIGKILL."""
    stop_forwarder()         # clears the sensor page: the guest falls back to the SSDT defaults
    if not is_running():
        _cleanup_runtime()
        return
    if not force:
        _resume_quietly()    # a paused guest cannot react to the power button
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                qmp("system_powerdown")
            except QMPError:
                pass
            if wait_exit(min(20, max(0.0, deadline - time.monotonic()))):
                return
    try:
        qmp("quit")
    except QMPError:
        pass
    if wait_exit(10):
        return
    kill()


def kill() -> None:
    stop_forwarder()
    pid = _pid()
    if pid:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        wait_exit(5)
    _cleanup_runtime()


def status() -> dict:
    cfg = config.load()
    pid = _pid()
    st = {"running": pid is not None, "pid": pid, "installed": cfg.installed,
          "rdp_port": cfg.rdp_port, "agent_port": cfg.agent_port,
          "disk": str(DISK_PATH), "disk_used_gb": round(disk_used_bytes() / 1024 ** 3, 2),
          "display": cfg.display, "secure_boot": cfg.secure_boot, "tpm": cfg.tpm,
          "cpus": "{} ({} cores x {} threads)".format(*topology(cfg)),
          "sensors": bool(getattr(cfg, "sensors", False)), "sensors_forwarder": forwarder_pid()}
    if pid:
        try:
            st["qemu_status"] = qmp("query-status").get("status")
        except QMPError as e:
            st["qemu_status"] = f"unknown ({e})"
        try:
            start_ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
            boot_uptime = float(Path("/proc/uptime").read_text().split()[0])
            st["uptime_s"] = int(boot_uptime - start_ticks / os.sysconf("SC_CLK_TCK"))
        except (OSError, ValueError, IndexError):
            pass
        st["rdp_ready"] = rdp_probe(cfg.rdp_port)
    return st


# X.224 Connection Request carrying an RDP Negotiation Request (TLS|CredSSP)
_X224_CR = bytes.fromhex("030000130ee000000000000100080003000000")


def rdp_probe(port: int, host: str = "127.0.0.1", timeout: float = 5.0) -> bool:
    """True if a real RDP server answers (slirp accepts TCP even when the guest port is closed)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(_X224_CR)
            data = b""
            while len(data) < 11:
                chunk = s.recv(64)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return False
    return len(data) >= 11 and data[0] == 3 and (data[5] & 0xF0) == 0xD0


def wait_rdp(timeout: float) -> bool:
    cfg = config.load()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_running():
            return False
        if rdp_probe(cfg.rdp_port):
            return True
        time.sleep(2)
    return False


def freerdp_binary(cfg: config.Config | None = None) -> str | None:
    """The FreeRDP client for the one-off connections here and in install.py: the one the
    session uses (rdp_binary, or the build of `winlink build-freerdp`), else any on PATH."""
    from . import session
    exe = session.resolve_rdp_binary(cfg)
    if exe != "xfreerdp" and shutil.which(exe):
        return shutil.which(exe)
    for name in ("xfreerdp3", "xfreerdp", "sdl-freerdp3", "sdl-freerdp"):
        p = shutil.which(name)
        if p:
            return p
    return None


def rdp_auth_check(cfg: config.Config | None = None, timeout: float = 60) -> bool:
    """Real credential check via FreeRDP's +auth-only (NLA/CredSSP)."""
    cfg = cfg or config.load()
    exe = freerdp_binary(cfg)
    if not exe:
        raise VMError("xfreerdp not found")
    args = [f"/v:127.0.0.1:{cfg.rdp_port}", f"/u:{cfg.username}", f"/p:{cfg.password}",
            "/cert:ignore", "+auth-only", "/log-level:ERROR"]
    # Credentials go through a pipe (/args-from:fd:N), never argv (visible in ps).
    r_fd, w_fd = os.pipe()
    os.write(w_fd, ("\n".join(args) + "\n").encode())
    os.close(w_fd)
    try:
        r = subprocess.run([exe, f"/args-from:fd:{r_fd}"], pass_fds=(r_fd,), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    finally:
        os.close(r_fd)
    return r.returncode == 0


# ----------------------------------------------------------------------------------------------
# screenshots
# ----------------------------------------------------------------------------------------------

def _ppm_to_png(ppm: bytes) -> bytes:
    # P6 parser (QEMU writes "P6\n<w> <h>\n255\n")
    parts = []
    idx = 0
    while len(parts) < 4:
        while ppm[idx:idx + 1].isspace():
            idx += 1
        if ppm[idx:idx + 1] == b"#":
            idx = ppm.index(b"\n", idx) + 1
            continue
        end = idx
        while not ppm[end:end + 1].isspace():
            end += 1
        parts.append(ppm[idx:end])
        idx = end
    idx += 1
    w, h = int(parts[1]), int(parts[2])
    raw = ppm[idx:idx + w * h * 3]
    rows = b"".join(b"\0" + raw[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def screenshot(path) -> None:
    """Save the VM's screen as PNG (needs a video device; the final config has none)."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        qmp("screendump", filename=str(path), format="png")
        return
    except QMPError as e:
        if "format" not in str(e).lower() and "png" not in str(e).lower():
            raise
    tmp = path.with_suffix(".ppm")
    qmp("screendump", filename=str(tmp))
    path.write_bytes(_ppm_to_png(tmp.read_bytes()))
    tmp.unlink()
