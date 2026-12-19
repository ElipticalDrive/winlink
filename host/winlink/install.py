"""Unattended Windows installation: answer-file stick + phased, resumable install driver.

Phases (recorded in STATE_DIR/install/state.json so `setup` can resume):
  winpe  - boot ISO (+ stick) with -no-reboot; Windows Setup applies the image, then reboots,
           which makes QEMU exit -> phase done.
  oobe   - boot from disk (+ stick, no CD); specialize runs setup.cmd from the stick, OOBE
           creates the account; done when a real RDP login (NLA) succeeds.
  final  - graceful shutdown, drop install media, boot the final stealth config (no video
           device, no USB), verify RDP login again.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape

from . import config, identity, vm

INSTALL_DIR = config.STATE_DIR / "install"
STICK_PATH = INSTALL_DIR / "stick.img"
PROGRESS_PATH = INSTALL_DIR / "state.json"
SHOT_PATH = INSTALL_DIR / "screen.png"
UNATTEND_DIR = config.REPO_DIR / "guest" / "unattend"
GUEST_BUILD = config.REPO_DIR / "guest" / "build"

SLIRP_HOST_IP = "192.168.1.1"   # slirp gateway; guest connections to it reach the host's loopback
PRO_GENERIC_KEY = "VK7JG-NPHTM-C97JM-9MPGT-3V66T"   # generic Pro key: edition selection only, no activation

# IANA -> Windows time zone names (common zones; default UTC)
TZ_MAP = {
    "UTC": "UTC", "Etc/UTC": "UTC", "GMT": "GMT Standard Time",
    "America/Los_Angeles": "Pacific Standard Time", "America/Vancouver": "Pacific Standard Time",
    "America/Tijuana": "Pacific Standard Time (Mexico)",
    "America/Denver": "Mountain Standard Time", "America/Edmonton": "Mountain Standard Time",
    "America/Phoenix": "US Mountain Standard Time", "America/Boise": "Mountain Standard Time",
    "America/Chicago": "Central Standard Time", "America/Winnipeg": "Central Standard Time",
    "America/Mexico_City": "Central Standard Time (Mexico)",
    "America/New_York": "Eastern Standard Time", "America/Toronto": "Eastern Standard Time",
    "America/Detroit": "Eastern Standard Time", "America/Indiana/Indianapolis": "US Eastern Standard Time",
    "America/Halifax": "Atlantic Standard Time", "America/St_Johns": "Newfoundland Standard Time",
    "America/Anchorage": "Alaskan Standard Time", "Pacific/Honolulu": "Hawaiian Standard Time",
    "America/Sao_Paulo": "E. South America Standard Time", "America/Argentina/Buenos_Aires": "Argentina Standard Time",
    "America/Bogota": "SA Pacific Standard Time", "America/Lima": "SA Pacific Standard Time",
    "America/Santiago": "Pacific SA Standard Time",
    "Europe/London": "GMT Standard Time", "Europe/Dublin": "GMT Standard Time", "Europe/Lisbon": "GMT Standard Time",
    "Europe/Berlin": "W. Europe Standard Time", "Europe/Amsterdam": "W. Europe Standard Time",
    "Europe/Zurich": "W. Europe Standard Time", "Europe/Vienna": "W. Europe Standard Time",
    "Europe/Rome": "W. Europe Standard Time", "Europe/Stockholm": "W. Europe Standard Time",
    "Europe/Oslo": "W. Europe Standard Time", "Europe/Paris": "Romance Standard Time",
    "Europe/Brussels": "Romance Standard Time", "Europe/Madrid": "Romance Standard Time",
    "Europe/Copenhagen": "Romance Standard Time", "Europe/Prague": "Central Europe Standard Time",
    "Europe/Budapest": "Central Europe Standard Time", "Europe/Warsaw": "Central European Standard Time",
    "Europe/Athens": "GTB Standard Time", "Europe/Bucharest": "GTB Standard Time",
    "Europe/Helsinki": "FLE Standard Time", "Europe/Kiev": "FLE Standard Time", "Europe/Kyiv": "FLE Standard Time",
    "Europe/Istanbul": "Turkey Standard Time", "Europe/Moscow": "Russian Standard Time",
    "Africa/Cairo": "Egypt Standard Time", "Africa/Johannesburg": "South Africa Standard Time",
    "Africa/Lagos": "W. Central Africa Standard Time", "Africa/Nairobi": "E. Africa Standard Time",
    "Asia/Dubai": "Arabian Standard Time", "Asia/Jerusalem": "Israel Standard Time",
    "Asia/Kolkata": "India Standard Time", "Asia/Calcutta": "India Standard Time",
    "Asia/Bangkok": "SE Asia Standard Time", "Asia/Jakarta": "SE Asia Standard Time",
    "Asia/Singapore": "Singapore Standard Time", "Asia/Kuala_Lumpur": "Singapore Standard Time",
    "Asia/Hong_Kong": "China Standard Time", "Asia/Shanghai": "China Standard Time",
    "Asia/Taipei": "Taipei Standard Time", "Asia/Seoul": "Korea Standard Time",
    "Asia/Tokyo": "Tokyo Standard Time", "Asia/Manila": "Singapore Standard Time",
    "Australia/Perth": "W. Australia Standard Time", "Australia/Adelaide": "Cen. Australia Standard Time",
    "Australia/Brisbane": "E. Australia Standard Time", "Australia/Sydney": "AUS Eastern Standard Time",
    "Australia/Melbourne": "AUS Eastern Standard Time", "Pacific/Auckland": "New Zealand Standard Time",
}


def host_iana_timezone() -> str:
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "Timezone", "--value"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if out:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def windows_timezone(cfg: config.Config) -> str:
    return cfg.timezone or TZ_MAP.get(host_iana_timezone(), "UTC")


# ----------------------------------------------------------------------------------------------
# answer-file media
# ----------------------------------------------------------------------------------------------

def render_unattend(cfg: config.Config, ident: dict) -> str:
    tpl = (UNATTEND_DIR / "autounattend.xml.in").read_text()
    values = {
        "IMAGE_INDEX": str(cfg.image_index),
        "PRODUCT_KEY": PRO_GENERIC_KEY,
        "COMPUTER_NAME": ident["computer_name"],
        "TIMEZONE": windows_timezone(cfg),
        "USERNAME": cfg.username,
        "PASSWORD": cfg.password,
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", escape(v))
    if "{{" in tpl:
        raise RuntimeError("unrendered placeholder in autounattend.xml.in")
    return tpl


def wait_guest_build(timeout: float = 900, log=print) -> None:
    need = [GUEST_BUILD / "winlink-agent.exe", GUEST_BUILD / "apps.ps1"]
    deadline = time.monotonic() + timeout
    announced = False
    while not all(p.exists() for p in need):
        if time.monotonic() > deadline:
            raise RuntimeError(f"guest build artifacts missing: {[str(p) for p in need if not p.exists()]}")
        if not announced:
            log("waiting for guest/build/winlink-agent.exe and apps.ps1 ...")
            announced = True
        time.sleep(10)


def build_stick(cfg: config.Config, ident: dict, log=print, notify_port: int | None = None) -> Path:
    """64 MiB FAT32 image (no root: mkfs.vfat -C + mtools) with the answer file and payload."""
    wait_guest_build(log=log)
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    stage = INSTALL_DIR / "stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    (stage / "autounattend.xml").write_text(render_unattend(cfg, ident), encoding="utf-8")
    (stage / "winlink.marker").write_text("winlink\r\n")
    (stage / "token").write_text(cfg.agent_token)
    (stage / "update.key").write_text(cfg.guest_key)
    if notify_port:
        (stage / "notify").write_text(f"{SLIRP_HOST_IP}:{notify_port}")
    # Windows-side scripts: CRLF line endings
    for name in ("setup.cmd", "setup.ps1"):
        txt = (UNATTEND_DIR / name).read_text().replace("\r\n", "\n").replace("\n", "\r\n")
        (stage / name).write_bytes(txt.encode("utf-8"))
    shutil.copyfile(GUEST_BUILD / "winlink-agent.exe", stage / "winlink-agent.exe")
    shutil.copyfile(GUEST_BUILD / "apps.ps1", stage / "apps.ps1")
    for p in stage.iterdir():
        os.chmod(p, 0o600)

    if STICK_PATH.exists():
        STICK_PATH.unlink()
    mkfs = shutil.which("mkfs.vfat") or "/usr/sbin/mkfs.vfat"
    subprocess.run([mkfs, "-C", "-F", "32", "-n", "WINLINK", str(STICK_PATH), str(64 * 1024)],
                   check=True, stdout=subprocess.DEVNULL)
    os.chmod(STICK_PATH, 0o600)
    files = sorted(str(p) for p in stage.iterdir())
    subprocess.run(["mcopy", "-i", str(STICK_PATH), "-o", *files, "::/"], check=True,
                   env={**os.environ, "MTOOLS_SKIP_CHECK": "1"})
    shutil.rmtree(stage, ignore_errors=True)
    return STICK_PATH


# ----------------------------------------------------------------------------------------------
# progress
# ----------------------------------------------------------------------------------------------

def _load_progress() -> dict:
    try:
        return json.loads(PROGRESS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save_progress(p: dict) -> None:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    PROGRESS_PATH.write_text(json.dumps(p, indent=2) + "\n")


def _shot(tag: str | None = None) -> None:
    try:
        vm.screenshot(SHOT_PATH)
        if tag:
            shutil.copyfile(SHOT_PATH, INSTALL_DIR / f"screen-{tag}.png")
    except Exception:
        pass


def _screen_stats() -> tuple[float, float, float] | None:
    """(blue, black, light-grey/white) fractions of the screen, sampled from a PPM screendump."""
    probe = INSTALL_DIR / "probe.ppm"
    try:
        vm.qmp("screendump", filename=str(probe))
        data = probe.read_bytes()
        parts = data.split(b"\n", 3)   # P6\n<w> <h>\n255\n<pixels>
        w, h = (int(x) for x in parts[1].split())
        px = parts[3]
    except (vm.QMPError, OSError, ValueError, IndexError):
        return None
    blue = black = light = total = 0
    for i in range(0, w * h * 3 - 2, 3 * 97):
        r, g, b = px[i], px[i + 1], px[i + 2]
        total += 1
        if b > 110 and b > r + 60:
            blue += 1
        elif r < 24 and g < 24 and b < 24:
            black += 1
        elif r > 215 and g > 215 and b > 215:
            light += 1
    if not total:
        return None
    return blue / total, black / total, light / total


def _setup_ui_visible() -> bool:
    st = _screen_stats()
    return bool(st and st[0] > 0.5)


def _wait_desktop_settled(timeout: float, log) -> bool:
    """After OOBE the screen is black ("Just a moment...") or light grey (logo) until the sign-in
    screen (a wallpaper: neither mostly black nor mostly light) shows; require two hits in a row."""
    t0 = time.monotonic()
    hits = 0
    while time.monotonic() - t0 < timeout:
        st = _screen_stats()
        if st is None:
            return False
        hits = hits + 1 if (st[1] < 0.6 and st[2] < 0.6) else 0
        if hits >= 2:
            log(f"[final] sign-in screen visible after {_fmt(time.monotonic() - t0)}")
            return True
        time.sleep(10)
    return False


def _fmt(sec: float) -> str:
    return f"{int(sec) // 60}m{int(sec) % 60:02d}s"


class ReadyListener:
    """One-shot TCP listener on host loopback; the guest's boot task connects (via the slirp gateway)
    and sends 'winlink-ready' once OOBE has completely finished."""

    def __init__(self, port: int = 0):
        self.event = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.bind(("127.0.0.1", port))
        except OSError:
            self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                c.settimeout(10)
                try:
                    if b"winlink-ready" in c.recv(256):
                        self.event.set()
                except OSError:
                    pass

    def wait(self, timeout: float) -> bool:
        return self.event.wait(timeout)


# ----------------------------------------------------------------------------------------------
# phases
# ----------------------------------------------------------------------------------------------

def _phase_winpe(cfg: config.Config, iso: Path, log) -> bool:
    """Returns True when Setup finished the WinPE stage; False when the firmware did not boot it."""
    vm.ensure_vars(cfg.secure_boot, reset=True)
    vm.create_disk(cfg.disk_gb, force=True)
    vm.launch(cfg, vm.LaunchOptions(cdrom=iso, stick=STICK_PATH, display="vga", no_reboot=True))
    t0 = time.monotonic()
    log(f"[winpe] VM started (secure_boot={cfg.secure_boot}); pressing keys for the CD boot prompt")
    # "Press any key to boot from CD or DVD" - only on this first boot. Stop as soon as the blue
    # Setup UI shows up: a stray space would hit Setup's focused "Cancel" button.
    while time.monotonic() - t0 < 90 and vm.is_running():
        if _setup_ui_visible():
            log(f"[winpe] Setup UI visible after {_fmt(time.monotonic() - t0)}")
            break
        try:
            vm.qmp("send-key", keys=[{"type": "qcode", "data": "spc"}])
        except vm.QMPError:
            pass
        time.sleep(0.7)
    last_report = 0.0
    n = 0
    while True:
        el = time.monotonic() - t0
        if not vm.is_running():
            used = vm.disk_used_bytes()
            log(f"[winpe] QEMU exited after {_fmt(el)} (guest reboot); disk used {used / 1024 ** 3:.1f} GiB")
            return used > 2 * 1024 ** 3
        used = vm.disk_used_bytes()
        if el > 360 and used < 64 * 1024 ** 2:
            _shot("winpe-noboot")
            log(f"[winpe] no disk activity after {_fmt(el)} -> installer did not start (see {INSTALL_DIR}/screen-winpe-noboot.png)")
            vm.kill()
            return False
        if el > 60 * 60:
            _shot("winpe-timeout")
            vm.kill()
            raise RuntimeError(f"WinPE stage timed out; see {INSTALL_DIR}/screen-winpe-timeout.png")
        if el - last_report >= 60:
            last_report = el
            n += 1
            _shot(f"winpe-{n:02d}")
            log(f"[winpe] {_fmt(el)} disk used {used / 1024 ** 3:.1f} GiB")
        time.sleep(5)


def _phase_oobe(cfg: config.Config, log) -> None:
    t0 = time.monotonic()
    if not vm.is_running():
        vm.launch(cfg, vm.LaunchOptions(stick=STICK_PATH, display="vga"))
    log("[oobe] booting installed system (specialize + OOBE); waiting for RDP login to succeed")
    last_report = 0.0
    n = 0
    restarts = 0
    while True:
        el = time.monotonic() - t0
        if not vm.is_running():
            restarts += 1
            if restarts > 3:
                raise RuntimeError("VM keeps exiting during OOBE; check qemu.log / screenshots")
            log("[oobe] VM exited unexpectedly; restarting it")
            vm.launch(cfg, vm.LaunchOptions(stick=STICK_PATH, display="vga"))
        if vm.rdp_probe(cfg.rdp_port) and vm.rdp_auth_check(cfg, timeout=90):
            log(f"[oobe] RDP login accepted after {_fmt(el)}")
            _shot("oobe-done")
            return
        if el > 90 * 60:
            _shot("oobe-timeout")
            raise RuntimeError(f"OOBE stage timed out; see {INSTALL_DIR}/screen-oobe-timeout.png")
        if el - last_report >= 60:
            last_report = el
            n += 1
            _shot(f"oobe-{n:02d}")
            log(f"[oobe] {_fmt(el)} rdp={'listening' if vm.rdp_probe(cfg.rdp_port) else 'down'}")
        time.sleep(10)


def _settle_boot(cfg: config.Config, log) -> None:
    """One more boot with a video device: Windows finishes post-OOBE work in a hidden 'defaultuser0'
    console session on the first boot after OOBE; while that session exists, RDP logons of the
    real user are kicked out (Windows client allows a single interactive session)."""
    vm.launch(cfg, vm.LaunchOptions(display="vga"))
    if not _wait_desktop_settled(15 * 60, log):
        log("[final] settle boot: sign-in screen not detected; continuing anyway")
    time.sleep(90)   # boot task (winlink\setup, 30 s delayed) + post-OOBE cleanup
    _shot("final-settled")
    vm.stop(timeout=300)


def verify_agent(cfg: config.Config | None = None, timeout: float = 150, log=print) -> bool:
    """Start a RemoteApp session whose program is the (windowless) agent and ping it.

    Needs an X display for xfreerdp; the session is left disconnected (it stays alive)."""
    import socket
    cfg = cfg or config.load()
    exe = vm.freerdp_binary(cfg)
    if not exe or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        log("[verify] no display / xfreerdp: skipping agent check")
        return False
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    argv = [exe, f"/v:127.0.0.1:{cfg.rdp_port}", f"/u:{cfg.username}", f"/p:{cfg.password}", "/cert:ignore",
            "/log-level:ERROR", r"/app:program:C:\ProgramData\winlink\winlink-agent.exe"]
    p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < timeout and p.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", cfg.agent_port), timeout=5) as s:
                    s.settimeout(10)
                    s.sendall(f"{cfg.agent_token}\tping\n".encode())
                    reply = s.recv(4096).decode(errors="replace").strip()
                if reply.startswith("{") and '"ok":true' in reply:
                    log(f"[verify] agent answered after {_fmt(time.monotonic() - t0)}: {reply}")
                    return True
            except OSError:
                pass
            time.sleep(3)
        log("[verify] agent did not answer")
        return False
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def _phase_final(cfg: config.Config, log, ready: ReadyListener | None = None) -> None:
    if vm.is_running():
        log("[final] waiting for the guest to report that OOBE has completely finished")
        if ready and ready.wait(30 * 60):
            log("[final] guest reports ready")
            _shot("final-ready")
            time.sleep(15)
            vm.stop(timeout=300)
        else:
            log("[final] no ready signal; falling back to screen heuristics + a settle boot")
            if not _wait_desktop_settled(20 * 60, log):
                log("[final] sign-in screen not detected; continuing anyway")
            _shot("final-signin")
            time.sleep(60)
            vm.stop(timeout=300)
            _settle_boot(cfg, log)
    cfg = config.update(installed=True)
    for p in (STICK_PATH, INSTALL_DIR / "probe.ppm"):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    log(f"[final] booting final configuration (display={cfg.display}, no install media)")
    vm.start(wait=True, timeout=600)
    deadline = time.monotonic() + 300
    while not vm.rdp_auth_check(cfg, timeout=90):
        if time.monotonic() > deadline:
            raise RuntimeError("final configuration boots but RDP login fails")
        time.sleep(10)
    log("[final] RDP login accepted in final configuration")
    verify_agent(cfg, log=log)


def run_setup(iso: str | None = None, force: bool = False, log=print) -> int:
    cfg = config.load()
    if iso:
        cfg = config.update(iso=str(Path(iso).expanduser().resolve()))
    config.ensure_dirs()
    prog = {} if force else _load_progress()
    if force:
        if vm.is_running():
            vm.kill()
        cfg = config.update(installed=False)
        for old in INSTALL_DIR.glob("screen*.png"):
            old.unlink()
    if cfg.installed and prog.get("phase") in (None, "done") and vm.DISK_PATH.exists() and not force:
        log("already installed (use --force to reinstall)")
        if not vm.is_running():
            vm.start(wait=True, timeout=600)
        return 0
    if not prog.get("phase"):
        prog = {"phase": "winpe", "started": time.time()}
    t_start = prog.get("started", time.time())
    ready = ReadyListener(int(prog.get("notify_port", 0)))
    prog["notify_port"] = ready.port
    ident = identity.load(cfg)

    if prog["phase"] == "winpe":
        isop = Path(cfg.iso).expanduser()
        if not isop.is_file():
            log(f"ISO not found: {cfg.iso!r} (use --iso)")
            return 2
        if vm.is_running():
            vm.kill()
        log("building answer-file stick ...")
        build_stick(cfg, ident, log=log, notify_port=ready.port)
        _save_progress(prog)
        ok = _phase_winpe(cfg, isop, log)
        if not ok and cfg.secure_boot:
            log("[winpe] retrying with non-Secure-Boot firmware (recorded in config: secure_boot=false)")
            cfg = config.update(secure_boot=False)
            ok = _phase_winpe(cfg, isop, log)
        if not ok:
            raise RuntimeError("Windows Setup did not run; inspect the screenshots in " + str(INSTALL_DIR))
        prog["phase"] = "oobe"
        prog["winpe_done"] = time.time()
        _save_progress(prog)

    if prog["phase"] == "oobe":
        if not STICK_PATH.exists():
            build_stick(cfg, ident, log=log, notify_port=ready.port)
        _phase_oobe(cfg, log)
        prog["phase"] = "final"
        prog["oobe_done"] = time.time()
        _save_progress(prog)

    if prog["phase"] == "final":
        _phase_final(cfg, log, ready)
        prog["phase"] = "done"
        prog["done"] = time.time()
        _save_progress(prog)
        log(f"setup complete in {_fmt(time.time() - t_start)}; VM is running "
            f"(RDP 127.0.0.1:{cfg.rdp_port}, agent 127.0.0.1:{cfg.agent_port})")
    return 0
