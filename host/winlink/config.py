"""winlink configuration: ~/.config/winlink/config.toml (created with defaults on first load)."""

from __future__ import annotations

import dataclasses
import os
import secrets
import string
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

_HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or _HOME / ".config") / "winlink"
CONFIG_PATH = CONFIG_DIR / "config.toml"
STATE_DIR = Path(os.environ.get("XDG_DATA_HOME") or _HOME / ".local/share") / "winlink"
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/winlink-{os.getuid()}") / "winlink"
REPO_DIR = Path(__file__).resolve().parents[2]

DEFAULT_ISO = _HOME / "Downloads/Windows11_Client_x64_en-us_26300_9457.iso"


def _rand_password(n: int = 20) -> str:
    alpha = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alpha) for _ in range(n))
        # Windows complexity rules: need 3 of 4 classes; guarantee upper+lower+digit.
        if any(c.isupper() for c in pw) and any(c.islower() for c in pw) and any(c.isdigit() for c in pw):
            return pw


@dataclass
class Config:
    # account / secrets
    username: str = "user"
    password: str = field(default_factory=_rand_password)
    agent_token: str = field(default_factory=lambda: secrets.token_hex(16))
    # HMAC key for signed setup.ps1 updates / SYSTEM jobs (guest copy is readable by SYSTEM+Admins only)
    guest_key: str = field(default_factory=lambda: secrets.token_hex(32))
    # host-side forwarded ports (bound to 127.0.0.1)
    rdp_port: int = 33890
    agent_port: int = 47701
    # VM sizing
    memory_mb: int = 8192
    cpus: int | str = 8             # vCPUs, or "host" = mirror the host topology (cores x threads)
    disk_gb: int = 128              # matches the emulated "SAMSUNG ...128..." SSD model (sparse image)
    # install media
    iso: str = str(DEFAULT_ISO) if DEFAULT_ISO.exists() else ""
    image_index: int = 6            # "Windows 11 Pro" in the 26300 ISO (verified from install.wim XML)
    image_name: str = "Windows 11 Pro"
    # behaviour
    stealth: bool = True
    display: str = "none"           # "none" (no video device, RDP only) | "vga" (bochs VGA, headless) | "gtk"
    idle_minutes: int = 30          # host-side idle shutdown hint (used by the session layer)
    secure_boot: bool = True        # set to False automatically if the SB firmware fails to boot setup
    tpm: bool = False               # swtpm-backed TPM 2.0 (identifies as IBM software TPM -> VM tell)
    nested_virt: bool = True        # expose SVM (realistic for a Ryzen); VBS/Hyper-V is disabled in the guest
    cpu_extra: str = ""             # extra ",flag" suffix appended to -cpu
    qemu: str = "qemu-system-x86_64"
    installed: bool = False         # set by `setup` when the unattended install finished
    timezone: str = ""              # Windows timezone name; empty = derive from host at install time
    # --- host hardware metrics forwarded into the guest (all off = the plain VM of before) ---
    sensors: bool = True            # sensor SSDT (ACPI battery/AC/lid/thermal zone/fans) + live forwarder
    sensors_battery: bool = True    # control-method battery + AC adapter
    sensors_lid: bool = True        # lid switch (guest lid action is set to "do nothing")
    sensors_thermal: bool = True    # forward the CPU temperature (the thermal zone itself always exists)
    sensors_fans: bool = True       # ACPI 4.0 fan devices with live RPM
    sensors_interval: float = 2.0   # seconds between host sysfs reads (latency = this + _TSP 2 s)
    sensors_root: str = "/"         # sysfs root to read (a fake tree for testing)
    smbios_laptop: bool = True      # SMBIOS 8/13/22/26-29/41 (ports, battery, probes, fans, onboard devices)
    usb: bool = True                # NEC xHCI USB controller (a laptop without USB is a bigger tell than its 1AF4 subsystem id)
    # --- session / RDP (host side) ---
    scale: str = "auto"             # Windows DPI for app windows: "auto" (from Xft.dpi), percent (125) or factor (1.25)
    rdp_cert: str = "ignore"        # FreeRDP /cert: mode (loopback to our own VM; "tofu" to pin)
    rdp_gfx: bool = True            # RDP graphics pipeline (/gfx)
    rdp_sync_channels: bool = True  # graphics channel on FreeRDP's main thread (its own thread can deadlock the client)
    rdp_hang_seconds: int = 5       # kill + reconnect an xfreerdp that left server data unread this long (0 = never)
    rdp_hidef: bool = True          # HiDef RemoteApp (needed for UWP/packaged apps such as Calculator)
    rdp_share_root: bool = False    # also share / as \\tsclient\root (default: only $HOME as \\tsclient\home)
    rdp_kbd: str = ""               # FreeRDP /kbd: value, empty = auto-detect
    rdp_log_level: str = "WARN"     # xfreerdp log level (STATE_DIR/xfreerdp.log)
    rdp_extra_args: str = ""        # extra xfreerdp arguments (shell syntax)
    rdp_binary: str = ""            # xfreerdp to run; empty = STATE_DIR/freerdp/bin/xfreerdp (`winlink build-freerdp`) if built, else xfreerdp from PATH
    rdp_keep_position: bool = True  # new windows keep the position Windows chose (host/shim/railpos.c)
    rdp_keep_min_size: str = "auto"  # that shim leaves the minimum window size alone: "auto" = only for the build of `winlink build-freerdp`, or true/false
    rdp_sound: bool = True          # Windows audio playback on the host's default output
    rdp_microphone: bool = False    # the host's default microphone as a Windows recording device
    audio_per_app: bool = True      # one volume-control stream per Windows app and for the system sounds
    notifications: bool = True      # show Windows notification banners; right click blocks a sender
    idle_shutdown_vm: bool = False  # after idle_minutes without windows: also shut the VM down
    agent_timeout: int = 120        # seconds to wait for the agent after connecting
    vm_start_timeout: int = 300
    sleep_pause: bool = True        # pause the VM while the host sleeps (logind PrepareForSleep)
    clock_sync: bool = True         # set the guest clock from the host's when it is off (after a sleep)
    clock_tolerance: float = 5.0    # seconds of difference that are left alone
    # --- window linking (calibrated against FreeRDP 3.32 RAIL + XWayland) ---
    link_rect: str = "frame"        # Windows rect the X window covers: "frame" (DWM bounds) | "window"
    link_scale: float = 1.0         # Windows px per X px
    link_dx: int = 0
    link_dy: int = 0
    link_tolerance: int = 4
    state_correction: str = "apply"     # apply | log | off  (minimize/maximize/restore Windows to match Linux)
    geometry_correction: str = "apply"  # apply | log | off  (move/resize Windows to match Linux)
    desktop_file_property: str = "apply"  # set _KDE_NET_WM_DESKTOP_FILE so Plasma groups/icons windows
    # --- start menu ---
    apps_include: str = ""          # ';'-separated globs (name/aumid/slug); empty = everything
    apps_exclude: str = ""          # ';'-separated globs to leave out of the menu

    @property
    def state_dir(self) -> Path:
        return STATE_DIR

    @property
    def runtime_dir(self) -> Path:
        return RUNTIME_DIR


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    s = str(v)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{s}"'


def save(cfg: Config, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# winlink configuration (generated; edit freely)"]
    extra = getattr(cfg, "_extra", {})
    for f in fields(cfg):
        lines.append(f"{f.name} = {_toml_value(getattr(cfg, f.name))}")
    for k, v in extra.items():  # keys unknown to this version are preserved
        if isinstance(v, (str, int, float, bool)):
            lines.append(f"{k} = {_toml_value(v)}")
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load(path: Path = CONFIG_PATH) -> Config:
    """Load the config, creating it (with fresh secrets) on first use.

    Missing keys are filled with defaults and written back so generated secrets persist.
    """
    data = {}
    if path.exists():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    known = {f.name for f in fields(Config)}
    cfg = Config(**{k: v for k, v in data.items() if k in known})
    cfg._extra = {k: v for k, v in data.items() if k not in known}
    if not path.exists() or set(data) < known:
        save(cfg, path)
    return cfg


def update(**changes) -> Config:
    """Load, change some fields, save, return the new config."""
    cfg = load()
    for k, v in changes.items():
        if not hasattr(cfg, k):
            raise AttributeError(k)
        setattr(cfg, k, v)
    save(cfg)
    return cfg


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
