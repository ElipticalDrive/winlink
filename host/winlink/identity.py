"""Persistent hardware identity for the VM.

Generated once (cloned from the host's DMI where readable, plausible random serials otherwise)
and stored in STATE_DIR/identity.json.  Also builds a raw SMBIOS table blob that QEMU loads
with `-smbios file=...`; binary tables replace QEMU's own type 0/1/2/3/4/17 structures, which
lets us control fields QEMU's `-smbios type=N,...` options cannot (chassis type, the SMBIOS
"is a virtual machine" BIOS characteristic bit, processor ID/family, cache tables, DIMM details).
"""

from __future__ import annotations

import json
import random
import re
import secrets
import string
import struct
import uuid as uuidlib
from pathlib import Path

from . import config

IDENTITY_PATH = config.STATE_DIR / "identity.json"

_DMI_DEFAULTS = {
    "sys_vendor": "LENOVO",
    "product_name": "83F2",
    "product_version": "Legion Pro 5 16AFR10",
    "product_family": "Legion Pro 5 16AFR10",
    "product_sku": "LENOVO_MT_83F2_BU_idea_FM_Legion Pro 5 16AFR10",
    "board_vendor": "LENOVO",
    "board_name": "LNVNB161216",
    "board_version": "SDK0T76461 WIN",
    "board_asset_tag": "NO Asset Tag",
    "bios_vendor": "LENOVO",
    "bios_version": "RECN20WW",
    "bios_date": "11/25/2025",
    "bios_release": "1.20",
    "ec_firmware_release": "1.19",
    "chassis_vendor": "LENOVO",
    "chassis_type": "10",
    "chassis_version": "Legion Pro 5 16AFR10",
    "chassis_asset_tag": "NO Asset Tag",
}

# Real Intel NIC OUIs (82574L / i21x era)
_INTEL_OUIS = ["68:05:CA", "00:1B:21", "A0:36:9F", "3C:FD:FE", "00:15:17", "90:E2:BA", "B4:96:91"]

_UPPER_ALNUM = string.ascii_uppercase + string.digits


def _rand(alphabet: str, n: int) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _read_dmi() -> dict:
    out = dict(_DMI_DEFAULTS)
    base = Path("/sys/class/dmi/id")
    for key in list(out):
        try:
            v = (base / key).read_text().strip()
            if v:
                out[key] = v
        except OSError:
            pass
    return out


def _read_cpu() -> dict:
    info = {"model_name": "AMD Ryzen 9 9955HX 16-Core Processor", "vendor": "AuthenticAMD",
            "family": 26, "model": 68, "stepping": 0, "max_mhz": 5400}
    try:
        txt = Path("/proc/cpuinfo").read_text()
        block = txt.split("\n\n", 1)[0]
        kv = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        info["model_name"] = kv.get("model name", info["model_name"])
        info["vendor"] = kv.get("vendor_id", info["vendor"])
        info["family"] = int(kv.get("cpu family", info["family"]))
        info["model"] = int(kv.get("model", info["model"]))
        info["stepping"] = int(kv.get("stepping", info["stepping"]))
    except (OSError, ValueError):
        pass
    try:
        mhz = int(Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq").read_text()) // 1000
        info["max_mhz"] = int(round(mhz / 100.0) * 100)
    except (OSError, ValueError):
        pass
    return info


def _disk_model(disk_gb: int) -> tuple[str, str]:
    # SATA M.2 SSDs (the VM disk is on an AHCI controller, so an NVMe model would be odd)
    table = [(128, "SAMSUNG MZNLN128HAHQ-000L2"), (256, "SAMSUNG MZNLN256HAJQ-000L2"),
             (512, "SAMSUNG MZNLN512HCJH-000L2"), (1 << 30, "SAMSUNG MZNLN1T0HALR-000L2")]
    for cap, model in table:
        if disk_gb <= cap:
            return model, "MAV22L2Q"
    return table[-1][1], "MAV22L2Q"


def generate(cfg: config.Config | None = None) -> dict:
    cfg = cfg or config.load()
    dmi = _read_dmi()
    cpu = _read_cpu()
    serial = "PF" + _rand(_UPPER_ALNUM, 6)
    model, fw = _disk_model(cfg.disk_gb)
    mac_tail = ":".join(f"{random.SystemRandom().randrange(256):02X}" for _ in range(3))
    ident = {
        "version": 1,
        "dmi": dmi,
        "cpu": cpu,
        "system_serial": serial,
        "chassis_serial": serial,
        "board_serial": "L1HF" + _rand(_UPPER_ALNUM, 7),
        "uuid": str(uuidlib.uuid4()).upper(),
        "computer_name": "LAPTOP-" + _rand(_UPPER_ALNUM, 8),
        "mac": f"{secrets.choice(_INTEL_OUIS)}:{mac_tail}",
        "disk_model": model,
        "disk_fw": fw,
        "disk_serial": "S" + _rand(_UPPER_ALNUM, 3) + "NX0" + _rand("ABCDEFGHJKLMNPRSTW", 1) + _rand(string.digits, 6),
        "disk_wwn": "0x5002538" + "".join(secrets.choice("0123456789abcdef") for _ in range(9)),
        "cdrom_model": "HL-DT-ST DVDRAM GUD1N",
        "cdrom_fw": "LD02",
        "cdrom_serial": "KZ" + _rand(_UPPER_ALNUM, 10),
        "dimm_vendor": "Samsung",
        "dimm_serial_base": secrets.token_hex(4).upper(),
        "acpi_oem_id": "LENOVO",
        "acpi_oem_table_id": "CB-01   ",
        "usb_serial": _rand(string.hexdigits.upper()[:16], 16),
    }
    return ident


def load(cfg: config.Config | None = None, create: bool = True) -> dict:
    if IDENTITY_PATH.exists():
        return json.loads(IDENTITY_PATH.read_text())
    if not create:
        raise FileNotFoundError(IDENTITY_PATH)
    config.ensure_dirs()
    ident = generate(cfg)
    IDENTITY_PATH.write_text(json.dumps(ident, indent=2) + "\n")
    return ident


# ----------------------------------------------------------------------------------------------
# SMBIOS binary tables
# ----------------------------------------------------------------------------------------------

class _Strings:
    def __init__(self):
        self.items: list[str] = []

    def add(self, s: str | None) -> int:
        if not s:
            return 0
        s = s.encode("ascii", "replace").decode()
        if s in self.items:
            return self.items.index(s) + 1
        self.items.append(s)
        return len(self.items)

    def blob(self) -> bytes:
        if not self.items:
            return b"\0\0"
        return b"".join(s.encode("ascii", "replace") + b"\0" for s in self.items) + b"\0"


def _struct(stype: int, handle: int, body: bytes, strings: _Strings) -> bytes:
    hdr = struct.pack("<BBH", stype, 4 + len(body), handle)
    return hdr + body + strings.blob()


def _type0(dmi: dict) -> bytes:
    s = _Strings()
    vendor, version, date = s.add(dmi["bios_vendor"]), s.add(dmi["bios_version"]), s.add(dmi["bios_date"])
    try:
        major, minor = (int(x) for x in dmi["bios_release"].split(".")[:2])
    except ValueError:
        major, minor = 1, 0
    try:
        ec_major, ec_minor = (int(x) for x in dmi["ec_firmware_release"].split(".")[:2])
    except ValueError:
        ec_major, ec_minor = 0xFF, 0xFF
    chars = 0
    for bit in (7, 11, 12, 15, 16, 19, 26, 27, 28, 30):   # PCI, flashable, shadowing, CD/selectable boot,
        chars |= 1 << bit                                  # EDD, print-screen, 8042, serial, CGA/mono
    body = struct.pack("<BBHBBQBBBBBBH",
                       vendor, version, 0xE800, date, 0xFF, chars,
                       0x03,        # ext1: ACPI, USB legacy
                       0x0D,        # ext2: BIOS boot spec, targeted content distribution, UEFI (NOT bit 4 = VM)
                       major, minor, ec_major, ec_minor,
                       0x0020)      # extended ROM size: 32 MiB
    return _struct(0, 0x0000, body, s)


def _type1(ident: dict) -> bytes:
    dmi = ident["dmi"]
    s = _Strings()
    m, p, v, ser = s.add(dmi["sys_vendor"]), s.add(dmi["product_name"]), s.add(dmi["product_version"]), s.add(ident["system_serial"])
    uuid_le = uuidlib.UUID(ident["uuid"]).bytes_le
    sku, fam = s.add(dmi["product_sku"]), s.add(dmi["product_family"])
    body = struct.pack("<BBBB", m, p, v, ser) + uuid_le + struct.pack("<BBB", 0x06, sku, fam)
    return _struct(1, 0x0100, body, s)


def _type2(ident: dict) -> bytes:
    dmi = ident["dmi"]
    s = _Strings()
    body = struct.pack("<BBBBBBBHBB",
                       s.add(dmi["board_vendor"]), s.add(dmi["board_name"]), s.add(dmi["board_version"]),
                       s.add(ident["board_serial"]), s.add(dmi["board_asset_tag"]),
                       0x09,                # hosting board, replaceable
                       s.add("Not Available"),
                       0x0300,              # chassis handle
                       0x0A, 0)             # motherboard, no contained objects
    return _struct(2, 0x0200, body, s)


def _type3(ident: dict) -> bytes:
    dmi = ident["dmi"]
    s = _Strings()
    try:
        ctype = int(dmi["chassis_type"])
    except ValueError:
        ctype = 10
    body = struct.pack("<BBBBBBBBBIBBBBB",
                       s.add(dmi["chassis_vendor"]), ctype, s.add(dmi["chassis_version"]),
                       s.add(ident["chassis_serial"]), s.add(dmi["chassis_asset_tag"]),
                       0x03, 0x03, 0x03, 0x03,   # boot-up, PSU, thermal: safe; security: none
                       0, 0, 1, 0, 3,            # OEM, height, power cords, 0 elements, elem len 3
                       s.add("Notebook"))        # SKU
    return _struct(3, 0x0300, body, s)


def _cpu_signature(cpu: dict) -> int:
    fam, model, step = cpu["family"], cpu["model"], cpu["stepping"]
    base_fam, ext_fam = (fam, 0) if fam < 0xF else (0xF, fam - 0xF)
    return (step & 0xF) | ((model & 0xF) << 4) | ((base_fam & 0xF) << 8) | (((model >> 4) & 0xF) << 16) | ((ext_fam & 0xFF) << 20)


def _type4(ident: dict, cores: int, threads: int) -> bytes:
    cpu = ident["cpu"]
    s = _Strings()
    amd = "AMD" in cpu["vendor"].upper()
    socket = s.add("FL1" if amd else "U3E1")
    manu = s.add("Advanced Micro Devices, Inc." if amd else "Intel(R) Corporation")
    version = s.add(cpu["model_name"])
    edx = 0x178BFBFF
    proc_id = _cpu_signature(cpu) | (edx << 32)
    family2 = 0x6B if (amd and cpu["family"] >= 0x17) else (0xC6 if not amd else 0xFE)
    max_mhz = int(cpu.get("max_mhz") or 5400)
    unknown = s.add("Unknown")
    c8 = min(cores, 255)
    t8 = min(threads, 255)
    body = struct.pack("<BBBBQBBHHHBBHHHBBBBBBHHHHH",
                       socket, 0x03, 0xFE if family2 > 0xFD else family2, manu, proc_id, version,
                       0x8B,                 # 1.1 V
                       100, max_mhz, 2500,   # ext clock, max speed, current speed
                       0x41,                 # socket populated, CPU enabled
                       0x06,                 # upgrade: none (BGA)
                       0x0700, 0x0701, 0x0702,
                       unknown, unknown, unknown,
                       c8, c8, t8,
                       0x00FC,               # 64-bit, multi-core, HT, NX, VT/SVM, power/perf ctrl
                       family2, cores, cores, threads)
    return _struct(4, 0x0400, body, s)


def _type7(handle: int, name: str, level: int, size_kb: int, assoc: int) -> bytes:
    s = _Strings()
    cfg = (level - 1) | (1 << 7) | (1 << 8)   # enabled, write-back, internal, not socketed
    if size_kb >= 0x8000:
        size16 = 0x8000 | (size_kb // 64)
        size32 = 0x80000000 | (size_kb // 64)
    else:
        size16 = size_kb
        size32 = size_kb
    body = struct.pack("<BHHHHHBBBBII", s.add(name), cfg, size16, size16, 0x0002, 0x0002,
                       1, 0x06, 0x05, assoc, size32, size32)
    return _struct(7, handle, body, s)


def _type17(ident: dict, idx: int, size_mb: int, count: int) -> bytes:
    s = _Strings()
    per_gb = size_mb // 1024
    part = {4: "M425R5GB4BB0-CWM0D", 8: "M425R1GB4BB0-CWM0D", 16: "M425R2GA3BB0-CWM0D",
            32: "M425R4GA3BB0-CWM0D", 48: "M425R6GA3PB0-CWM0D"}.get(per_gb, "M425R2GA3BB0-CWM0D")
    serial = f"{(int(ident['dimm_serial_base'], 16) + idx * 0x1F3D) & 0xFFFFFFFF:08X}"
    loc = s.add(f"DIMM {idx}")
    bank = s.add(f"P0 CHANNEL {chr(ord('A') + idx)}")
    manu = s.add(ident.get("dimm_vendor", "Samsung"))
    ser = s.add(serial)
    asset = s.add("Not Specified")
    partn = s.add(part)
    if size_mb < 0x7FFF:
        size16, ext = size_mb, 0
    else:
        size16, ext = 0x7FFF, size_mb
    body = struct.pack("<HHHHHBBBBBHHBBBBBIHHHH",
                       0x1000, 0xFFFE, 64, 64, size16, 0x0D, 0, loc, bank,
                       0x22, 0x0080, 5600, manu, ser, asset, partn,
                       2 if per_gb >= 16 else 1, ext, 5600, 1100, 1100, 1100)
    return _struct(17, 0x1100 + idx, body, s)


def _type8(handle: int, ext_ref: str, ext_type: int, port_type: int) -> bytes:
    s = _Strings()
    body = struct.pack("<BBBBB", 0, 0x00, s.add(ext_ref), ext_type, port_type)
    return _struct(8, handle, body, s)


def _type13() -> bytes:
    s = _Strings()
    body = struct.pack("<BB15sB", 1, 0x00, b"\0" * 15, s.add("en|US|iso8859-1"))
    return _struct(13, 0x0D00, body, s)


def _type22(ident: dict, battery) -> bytes:
    s = _Strings()
    mwh = int(getattr(battery, "design_mwh", 80000))
    mult = max(1, -(-mwh // 0xFFFF))
    if mult > 1:
        mult = 10 if mwh // 10 <= 0xFFFF else mult
    chem = {"LiP": 0x08, "LION": 0x06, "NiMH": 0x05, "NiCd": 0x04}.get(getattr(battery, "technology", "LiP"), 0x02)
    body = struct.pack("<BBBBBBHHBBHHBBI",
                       s.add("Front"), s.add(getattr(battery, "manufacturer", "BYD")),
                       s.add(ident.get("battery_date", "03/12/2025")),
                       s.add(getattr(battery, "serial", "") or ident.get("battery_serial", "1234")),
                       s.add(getattr(battery, "model", "L24B4PC0")),
                       chem, mwh // mult, int(getattr(battery, "design_mv", 15480)),
                       0,          # SBDS version: none
                       0xFF,       # max error unknown
                       0, 0, 0,    # SBDS serial/date/chemistry: not used
                       mult, 0)
    return _struct(22, 0x1600, body, s)


def _probe(stype: int, handle: int, desc: str, loc_status: int, maximum: int, minimum: int) -> bytes:
    """Types 26 (voltage, mV), 28 (temperature, 0.1 C), 29 (current, mA) share one layout."""
    s = _Strings()
    unk = 0x8000
    body = struct.pack("<BBHHHHHIH", s.add(desc), loc_status, maximum, minimum, unk, unk, unk, 0, unk)
    return _struct(stype, handle, body, s)


def _type27(handle: int, temp_handle: int, desc: str) -> bytes:
    s = _Strings()
    body = struct.pack("<HBBIHB", temp_handle, 0x63, 1, 0, 0x8000, s.add(desc))   # fan, status OK
    return _struct(27, handle, body, s)


def _type41(handle: int, ref: str, dev_type: int, instance: int, devfn: int) -> bytes:
    s = _Strings()
    body = struct.pack("<BBBHBB", s.add(ref), 0x80 | dev_type, instance, 0, 0, devfn)
    return _struct(41, handle, body, s)


def laptop_structs(battery=None, sensors: bool = True) -> list[bytes]:
    """Laptop-typical extras: BIOS language, port connectors, onboard devices, battery, probes, fans."""
    out = [_type13(),
           _type8(0x0800, "USB 3.2 Gen 1 Type-A", 0x12, 0x10),
           _type8(0x0801, "USB 3.2 Gen 2 Type-A", 0x12, 0x10),
           _type8(0x0802, "USB Type-C", 0x23, 0x10),
           _type8(0x0803, "HDMI", 0xFF, 0x1C),
           _type8(0x0804, "RJ-45", 0x0B, 0x1F),
           _type8(0x0805, "Headphone/Mic Combo Jack", 0x1F, 0x1D),
           _type41(0x2900, "Onboard LAN", 0x05, 1, 0x02 << 3),
           _type41(0x2901, "Onboard SATA", 0x09, 1, (0x1F << 3) | 2)]
    if battery is not None:
        out.append(_type22({}, battery))
    if sensors:
        out += [_probe(26, 0x1A00, "CPU Core Voltage", 0x63, 0x8000, 0x8000),
                _probe(28, 0x1C00, "CPU Thermal Probe", 0x63, 1050, 0),
                _probe(29, 0x1D00, "CPU Current Probe", 0x63, 0x8000, 0x8000),
                _type27(0x1B00, 0x1C00, "CPU Fan"),
                _type27(0x1B01, 0x1C00, "GPU Fan")]
    return out


def smbios_structs(ident: dict, cpus: int, memory_mb: int, cores: int | None = None,
                   threads: int | None = None, extras: list[bytes] | None = None) -> list[bytes]:
    threads = max(1, threads or cpus)
    if cores is None:
        cores = max(1, threads // 2) if threads >= 2 else 1
    l3_mb = 32 * max(1, -(-cores // 8))          # Zen: 32 MiB L3 per 8-core CCD
    out = [_type0(ident["dmi"]), _type1(ident), _type2(ident), _type3(ident), _type4(ident, cores, threads),
           _type7(0x0700, "L1 - Cache", 1, 80 * cores, 0x07),
           _type7(0x0701, "L2 - Cache", 2, 1024 * cores, 0x07),
           _type7(0x0702, "L3 - Cache", 3, l3_mb * 1024, 0x08)]
    out += list(extras or [])
    # QEMU builds one type 16 (handle 0x1000) and counts DIMMs in 16 GiB chunks; mirror that count.
    max_dimm = 16 * 1024
    count = max(1, -(-memory_mb // max_dimm))
    left = memory_mb
    for i in range(count):
        sz = min(max_dimm, left)
        left -= sz
        out.append(_type17(ident, i, sz, count))
    return out


def write_smbios(ident: dict, cpus: int, memory_mb: int, directory: Path, **kw) -> list[Path]:
    """Write one file per structure: QEMU only registers the *first* structure's type of each
    `-smbios file=` blob as overridden, so a combined blob would collide with QEMU's own tables."""
    directory.mkdir(parents=True, exist_ok=True)
    for old in directory.glob("smbios-*.bin"):
        old.unlink()
    paths = []
    for i, st in enumerate(smbios_structs(ident, cpus, memory_mb, **kw)):
        p = directory / f"smbios-{i:02d}-type{st[0]}.bin"
        p.write_bytes(st)
        paths.append(p)
    return paths
