"""Host sensor forwarding: battery, AC adapter, lid, CPU temperature and fan speeds.

How it works
------------
* At VM start, `build_ssdt()` emits an ACPI SSDT (via winlink.aml, no iasl needed) that defines a
  control-method battery (PNP0C0A), an AC adapter (ACPI0003), a lid (PNP0C0D), a thermal zone
  (\\_TZ.THM0) and ACPI 4.0 fans (PNP0C0B). Their methods read live values from a SystemMemory
  OperationRegion at guest-physical PAGE_GPA (0xDF000).
* 0xC0000-0xDFFFF on q35 is QEMU's "pc.rom" region: guest-visible as read-only ROM, outside the
  OS memory map (Windows never allocates it, firmware cannot write it), but ordinary memory of the
  QEMU process. The forwarder (`python3 -m winlink.sensors forward`, started by vm.launch) writes
  the page through /proc/<qemu-pid>/mem at the host virtual address QEMU reports (HMP gpa2hva).
  Nothing about guest RAM or the machine model changes.
* The page carries a magic and a seqlock-style sequence number (odd = update in progress). The AML
  copies the fields into cached Names only when the magic is present and the sequence was even and
  unchanged across the copy; without the magic it uses default values baked into the SSDT from the
  host readings at VM start (so the tables work even when the forwarder is not running).
* No host-triggerable GPE exists, so the AML delivers change notifications itself (WLNT: compare
  the cached values with what was last reported, Notify(BAT0, 0x80/0x81), Notify(ADP0, 0x80),
  Notify(LID0, 0x80)). WLNT runs from every _BST/_PSR/_LID and from the thermal zone's _TMP.
  Measured with AML debug-port markers: Windows ignores _TZP and only polls _BST/_PSR every 30 s
  after the first AC->DC change, but a zone in passive mode is sampled every _TSP. So THM0 has
  _PSV = 0 C (always exceeded), an empty _PSL and _TC1 = _TC2 = 0: Windows runs _TMP every
  _TSP = 2 s and throttles nothing.
"""

from __future__ import annotations

import argparse
import dataclasses
import glob
import json
import os
import re
import signal
import struct
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import aml

PAGE_GPA = 0xDF000            # last 4 KiB page of QEMU's pc.rom (0xC0000-0xDFFFF)
PAGE_LEN = 0x100
MAGIC = 0x4E534C57            # "WLSN"
VERSION = 1

# (code, ACPI meaning) - order defines the page layout after the 16-byte header
FIELDS = [
    ("BST", "battery state bits (1 discharging, 2 charging, 4 critical)"),
    ("BRT", "battery present rate, mW"),
    ("BRC", "battery remaining capacity, mWh"),
    ("BVO", "battery present voltage, mV"),
    ("BDC", "battery design capacity, mWh"),
    ("BFC", "battery last full charge capacity, mWh"),
    ("BDV", "battery design voltage, mV"),
    ("BCY", "battery cycle count"),
    ("BPR", "battery present (0/1)"),
    ("ACP", "AC adapter online (0/1)"),
    ("LID", "lid open (0/1)"),
    ("TMP", "CPU temperature, 0.1 K"),
    ("FN1", "fan 1 speed, rpm"),
    ("FN2", "fan 2 speed, rpm"),
    ("STC", "static battery info change counter"),
]
HEADER = ("MAG", "VER", "SEQ", "FLG")
OFFSETS = {code: 16 + 4 * i for i, (code, _) in enumerate(FIELDS)}

CRT_DK = 3832                 # _CRT 110.0 C - never reached: forwarded temperature is capped below
TEMP_CAP_DK = 3712            # 98.0 C
TZP_DS = 50                   # _TZP (Windows ignores it; kept for other OSes), tenths of a second
TSP_DS = 20                   # _TSP: passive-cooling sampling period = how often Windows runs _TMP
PSV_DK = 2732                 # _PSV 0 C: always below the reported temperature (floor 20 C), so the
                              # zone is permanently in passive mode and Windows samples _TMP every
                              # _TSP; with an empty _PSL and _TC1 = _TC2 = 0 nothing is throttled
FAN_MAX_RPM = 5400


# ---------------------------------------------------------------------------------------------
# host readings
# ---------------------------------------------------------------------------------------------

@dataclass
class BatteryInfo:
    present: bool = True
    state: int = 0
    rate_mw: int = 0
    remaining_mwh: int = 60000
    voltage_mv: int = 16200
    design_mwh: int = 80000
    full_mwh: int = 77000
    design_mv: int = 15480
    cycles: int = 12
    model: str = "L24B4PC0"
    serial: str = "1234"
    technology: str = "LiP"
    manufacturer: str = "BYD"
    from_host: bool = False


@dataclass
class Reading:
    battery: BatteryInfo = field(default_factory=BatteryInfo)
    ac_online: bool = True
    lid_open: bool = True
    temp_dk: int = 3182       # 45.0 C
    fans: list = field(default_factory=lambda: [0, 0])
    sources: dict = field(default_factory=dict)

    def values(self) -> dict:
        b = self.battery
        return {
            "BST": b.state, "BRT": b.rate_mw, "BRC": b.remaining_mwh, "BVO": b.voltage_mv,
            "BDC": b.design_mwh, "BFC": b.full_mwh, "BDV": b.design_mv, "BCY": b.cycles,
            "BPR": 1 if b.present else 0, "ACP": 1 if self.ac_online else 0,
            "LID": 1 if self.lid_open else 0, "TMP": self.temp_dk,
            "FN1": int(self.fans[0]) if self.fans else 0,
            "FN2": int(self.fans[1]) if len(self.fans) > 1 else 0,
            "STC": 0,
        }


def _read(p: Path) -> str | None:
    try:
        return p.read_text(errors="replace").strip()
    except OSError:
        return None


def _int(s: str | None) -> int | None:
    try:
        return int(s) if s is not None else None
    except ValueError:
        return None


def _u32(v: int) -> int:
    return max(0, min(int(v), 0xFFFFFFFE))


def read_battery(ps: Path, sources: dict) -> BatteryInfo | None:
    """First power_supply of type Battery (sysfs units: uWh, uAh, uW, uV)."""
    for d in sorted(ps.glob("*")):
        if _read(d / "type") != "Battery" or _read(d / "scope") == "Device":
            continue
        g = lambda k: _read(d / k)
        gi = lambda k: _int(g(k))
        b = BatteryInfo(from_host=True)
        b.present = (gi("present") if gi("present") is not None else 1) == 1
        status = (g("status") or "").lower()
        b.state = 1 if status == "discharging" else 2 if status == "charging" else 0
        v_now = gi("voltage_now")
        v_design = gi("voltage_min_design") or gi("voltage_max_design") or v_now or 15480000
        b.design_mv = v_design // 1000
        b.voltage_mv = (v_now or v_design) // 1000

        def energy(kind: str) -> int | None:        # -> mWh
            e = gi(f"energy_{kind}")
            if e is not None:
                return e // 1000
            c = gi(f"charge_{kind}")
            if c is not None:
                return c * (v_design // 1000) // 1000000
            return None
        b.remaining_mwh = energy("now") if energy("now") is not None else b.remaining_mwh
        b.full_mwh = energy("full") or b.full_mwh
        b.design_mwh = energy("full_design") or b.full_mwh
        p_now = gi("power_now")
        if p_now is None and gi("current_now") is not None and v_now:
            p_now = gi("current_now") * v_now // 1000000
        # idle/full batteries report garbage on some firmware (e.g. 1.1 kW at "Full"): only a
        # charging/discharging battery has a rate, and nothing plausible exceeds 250 W
        b.rate_mw = 0 if b.state == 0 else min(abs(p_now or 0) // 1000, 250000)
        cap = gi("capacity")
        if b.state == 1 and cap is not None and cap <= 5:
            b.state |= 4
        b.cycles = gi("cycle_count") or 0
        b.model = g("model_name") or b.model
        b.serial = g("serial_number") or b.serial
        b.manufacturer = g("manufacturer") or b.manufacturer
        tech = (g("technology") or "").lower()
        b.technology = {"li-poly": "LiP", "li-ion": "LION", "nimh": "NiMH", "nicd": "NiCd"}.get(tech, "LiP")
        sources["battery"] = str(d)
        return b
    return None


def read_host(root: str | os.PathLike = "/") -> Reading:
    """Read host sensors under `root` (a fake sysfs tree in tests). Missing parts keep defaults."""
    root = Path(root)
    r = Reading()
    ps = root / "sys/class/power_supply"
    bat = read_battery(ps, r.sources)
    if bat:
        r.battery = bat
    for d in sorted(ps.glob("*")):
        if _read(d / "type") == "Mains":
            r.ac_online = _int(_read(d / "online")) == 1
            r.sources["ac"] = str(d)
            break
    else:
        if bat:   # no adapter node: infer from battery state
            r.ac_online = bat.state != 1
    for lid in sorted((root / "proc/acpi/button/lid").glob("*/state")):
        r.lid_open = "closed" not in (_read(lid) or "open")
        r.sources["lid"] = str(lid)
        break
    hw = sorted((root / "sys/class/hwmon").glob("hwmon*"))
    # CPU temperature: k10temp Tctl / coretemp package / any temp1
    best = None
    for pref in ("k10temp", "coretemp", "zenpower", "cpu_thermal", "acpitz"):
        for d in hw:
            if _read(d / "name") == pref and _int(_read(d / "temp1_input")) is not None:
                best = d
                break
        if best:
            break
    if best:
        mc = _int(_read(best / "temp1_input"))
        r.temp_dk = min(TEMP_CAP_DK, max(2932, mc // 100 + 2732))
        r.sources["temp"] = str(best / "temp1_input")
    # fans: the hwmon device exposing the most fanN_input files
    fan_dev, fans = None, []
    for d in hw:
        vals = [_int(_read(f)) for f in sorted(d.glob("fan[0-9]*_input"))]
        vals = [v for v in vals if v is not None]
        if len(vals) > len(fans):
            fan_dev, fans = d, vals
    if fans:
        r.fans = [_u32(v) for v in fans[:2]] + [0] * (2 - len(fans[:2]))
        r.sources["fans"] = f"{fan_dev} ({_read(fan_dev / 'name')})"
    return r


# ---------------------------------------------------------------------------------------------
# shared page
# ---------------------------------------------------------------------------------------------

def encode_body(values: dict) -> bytes:
    return b"".join(struct.pack("<I", _u32(values.get(code, 0))) for code, _ in FIELDS)


def encode_page(values: dict, seq: int) -> bytes:
    return struct.pack("<IIII", MAGIC, VERSION, seq & 0xFFFFFFFF, 0) + encode_body(values)


def decode_page(data: bytes) -> dict | None:
    mag, ver, seq, _ = struct.unpack_from("<IIII", data, 0)
    if mag != MAGIC:
        return None
    out = {"SEQ": seq, "VER": ver}
    for code, off in OFFSETS.items():
        out[code] = struct.unpack_from("<I", data, off)[0]
    return out


# ---------------------------------------------------------------------------------------------
# SSDT
# ---------------------------------------------------------------------------------------------

@dataclass
class Parts:
    battery: bool = True     # battery + AC adapter
    lid: bool = True
    thermal: bool = True
    fans: bool = True

    def any(self) -> bool:
        return self.battery or self.lid or self.thermal or self.fans


def build_ssdt(defaults: Reading, parts: Parts, oem_id: str = "LENOVO", table_id: str = "CB-01   ",
               gpa: int = PAGE_GPA, debug_port: int | None = None, extra: bytes = b"") -> bytes:
    """debug_port (tests only): AML writes a marker byte to this I/O port whenever Windows evaluates
    _TMP 'T', _BST 'B', _PSR 'R', _BIX 'X' or WLNT notifies (a ADP0, b BAT0 0x80, i BAT0 0x81, l LID0);
    with QEMU's isa-debugcon on that port this shows which methods Windows really calls, and when."""
    A = aml
    vals = defaults.values()
    b = defaults.battery
    # "^X" = object X in \_SB (absolute: inside a method body '^' would be relative to the method)
    S = lambda p: A.name("\\_SB." + p[1:] if p.startswith("^") else p)
    used = [c for c, _ in FIELDS]

    body = b""
    sb = []
    if debug_port is not None:
        sb.append(A.op_region("WLDP", A.SYSTEM_IO, debug_port, 1))
        sb.append(A.field("WLDP", A.ACC_BYTE, [("WLDB", 8)]))
    D = (lambda ch: A.store(A.integer(ord(ch)), S("\\_SB.WLDB"))) if debug_port is not None else (lambda ch: b"")
    sb.append(A.op_region("WLSR", A.SYSTEM_MEMORY, gpa, PAGE_LEN))
    sb.append(A.field("WLSR", A.ACC_DWORD, [("S" + h, 32) for h in HEADER] + [("S" + c, 32) for c in used]))
    for c in used:
        sb.append(A.name_obj("C" + c, A.integer(_u32(vals[c]))))
        sb.append(A.name_obj("T" + c, A.integer(0)))
    defaults_store = [A.store(A.integer(_u32(vals[c])), S("C" + c)) for c in used]
    sb.append(A.method(
        "WLUP", 0,
        A.if_(A.lnotequal(S("SMAG"), A.integer(MAGIC)), *defaults_store, A.return_(A.ZERO)),
        A.store(S("SSEQ"), A.local(0)),
        A.if_(A.and_(A.local(0), A.ONE), A.return_(A.ZERO)),
        *[A.store(S("S" + c), S("T" + c)) for c in used],
        A.if_(A.lequal(S("SSEQ"), A.local(0)), *[A.store(S("T" + c), S("C" + c)) for c in used]),
        A.return_(A.ONE),
        serialized=True))

    # notification bookkeeping (last values reported to the OS)
    notes = []
    if parts.battery:
        for c in ("BST", "BRC", "ACP", "STC", "BPR"):
            sb.append(A.name_obj("L" + c, A.integer(_u32(vals[c]))))
        notes += [
            A.if_(A.lnotequal(S("CACP"), S("LACP")), A.store(S("CACP"), S("LACP")),
                  A.notify(S("ADP0"), A.integer(0x80)), A.notify(S("BAT0"), A.integer(0x80)), D("a")),
            A.if_(A.lor(A.lnotequal(S("CSTC"), S("LSTC")), A.lnotequal(S("CBPR"), S("LBPR"))),
                  A.store(S("CSTC"), S("LSTC")), A.store(S("CBPR"), S("LBPR")),
                  A.notify(S("BAT0"), A.integer(0x81)), D("i")),
            A.if_(A.lor(A.lnotequal(S("CBST"), S("LBST")), A.lnotequal(S("CBRC"), S("LBRC"))),
                  A.store(S("CBST"), S("LBST")), A.store(S("CBRC"), S("LBRC")),
                  A.notify(S("BAT0"), A.integer(0x80)), D("b")),
        ]
    if parts.lid:
        sb.append(A.name_obj("LLID", A.integer(_u32(vals["LID"]))))
        notes.append(A.if_(A.lnotequal(S("CLID"), S("LLID")), A.store(S("CLID"), S("LLID")),
                           A.notify(S("LID0"), A.integer(0x80)), D("l")))
    sb.append(A.method("WLNT", 0, A.store(S("WLUP"), A.local(0)), *notes, A.return_(A.ONE), serialized=True))

    pcl = A.name_obj("_PCL", A.package(A.name("\\_SB")))
    if parts.battery:
        warn, low = b.design_mwh * 10 // 100, b.design_mwh * 4 // 100
        u = 0xFFFFFFFF
        bix = A.package(A.ZERO, A.ZERO, A.integer(b.design_mwh), A.integer(b.full_mwh), A.ONE,
                        A.integer(b.design_mv), A.integer(warn), A.integer(low), A.integer(b.cycles),
                        A.integer(95000), A.integer(u), A.integer(u), A.integer(u), A.integer(u),
                        A.integer(100), A.integer(100), A.string(b.model), A.string(b.serial),
                        A.string(b.technology), A.string(b.manufacturer))
        bif = A.package(A.ZERO, A.integer(b.design_mwh), A.integer(b.full_mwh), A.ONE, A.integer(b.design_mv),
                        A.integer(warn), A.integer(low), A.integer(100), A.integer(100), A.string(b.model),
                        A.string(b.serial), A.string(b.technology), A.string(b.manufacturer))
        sb.append(A.device(
            "BAT0",
            A.name_obj("_HID", A.eisaid("PNP0C0A")),
            A.name_obj("_UID", A.ONE),
            pcl,
            A.method("_STA", 0, A.store(S("^WLUP"), A.local(0)),
                     A.if_(S("^CBPR"), A.return_(A.integer(0x1F))), A.return_(A.integer(0x0F)),
                     serialized=True),
            A.name_obj("PBIX", bix),
            A.method("_BIX", 0, D("X"), A.store(S("^WLUP"), A.local(0)),
                     A.store(S("^CBDC"), A.index(S("PBIX"), A.integer(2))),
                     A.store(S("^CBFC"), A.index(S("PBIX"), A.integer(3))),
                     A.store(S("^CBDV"), A.index(S("PBIX"), A.integer(5))),
                     A.store(S("^CBCY"), A.index(S("PBIX"), A.integer(8))),
                     A.return_(S("PBIX")), serialized=True),
            A.name_obj("PBIF", bif),
            A.method("_BIF", 0, A.store(S("^WLUP"), A.local(0)),
                     A.store(S("^CBDC"), A.index(S("PBIF"), A.ONE)),
                     A.store(S("^CBFC"), A.index(S("PBIF"), A.integer(2))),
                     A.store(S("^CBDV"), A.index(S("PBIF"), A.integer(4))),
                     A.return_(S("PBIF")), serialized=True),
            A.name_obj("PBST", A.package(A.ZERO, A.ZERO, A.ZERO, A.ZERO)),
            A.method("_BST", 0, D("B"), A.store(S("^WLNT"), A.local(0)),
                     A.store(S("^CBST"), A.index(S("PBST"), A.ZERO)),
                     A.store(S("^CBRT"), A.index(S("PBST"), A.ONE)),
                     A.store(S("^CBRC"), A.index(S("PBST"), A.integer(2))),
                     A.store(S("^CBVO"), A.index(S("PBST"), A.integer(3))),
                     A.return_(S("PBST")), serialized=True),
        ))
        sb.append(A.device(
            "ADP0",
            A.name_obj("_HID", A.string("ACPI0003")),
            pcl,
            A.method("_PSR", 0, D("R"), A.store(S("^WLNT"), A.local(0)), A.return_(S("^CACP")), serialized=True),
            A.method("_STA", 0, A.return_(A.integer(0x0F))),
        ))
    if parts.lid:
        sb.append(A.device(
            "LID0",
            A.name_obj("_HID", A.eisaid("PNP0C0D")),
            A.method("_LID", 0, A.store(S("^WLNT"), A.local(0)), A.return_(S("^CLID")), serialized=True),
        ))
    if parts.fans:
        for i, code in enumerate(("FN1", "FN2")):
            fps = A.package(A.ZERO,
                            A.package(A.ZERO, A.integer(0xFFFFFFFF), A.ZERO, A.integer(0xFFFFFFFF), A.integer(0xFFFFFFFF)),
                            A.package(A.integer(50), A.integer(0xFFFFFFFF), A.integer(FAN_MAX_RPM // 2),
                                      A.integer(0xFFFFFFFF), A.integer(0xFFFFFFFF)),
                            A.package(A.integer(100), A.integer(0xFFFFFFFF), A.integer(FAN_MAX_RPM),
                                      A.integer(0xFFFFFFFF), A.integer(0xFFFFFFFF)))
            sb.append(A.device(
                f"FAN{i}",
                A.name_obj("_HID", A.eisaid("PNP0C0B")),
                A.name_obj("_UID", A.integer(i)),
                A.name_obj("_FIF", A.package(A.ZERO, A.ONE, A.integer(5), A.ZERO)),
                A.name_obj("_FPS", fps),
                A.name_obj("FLVL", A.integer(0)),
                A.method("_FSL", 1, A.store(A.arg(0), S("FLVL"))),
                A.name_obj("PFST", A.package(A.ZERO, A.ZERO, A.ZERO)),
                A.method("_FST", 0, A.store(S("^WLUP"), A.local(0)),
                         A.store(S("^C" + code), A.index(S("PFST"), A.integer(2))),
                         A.store(A.divide(A.multiply(S("^C" + code), A.integer(100)), A.integer(FAN_MAX_RPM)),
                                 A.local(1)),
                         A.if_(A.lgreater(A.local(1), A.integer(100)), A.store(A.integer(100), A.local(1))),
                         A.store(A.local(1), A.index(S("PFST"), A.ONE)),
                         A.return_(S("PFST")), serialized=True),
            ))
    body += A.scope("\\_SB", *sb)

    # thermal zone: reports the CPU temperature and doubles as the notification timer
    tz = [A.method("_TMP", 0, D("T"), A.store(S("\\_SB.WLNT"), A.local(0)),
                   A.return_(S("\\_SB.CTMP")), serialized=True),
          A.name_obj("_PSV", A.integer(PSV_DK)),
          A.name_obj("_PSL", A.package()),
          A.name_obj("_TC1", A.ZERO),
          A.name_obj("_TC2", A.ZERO),
          A.name_obj("_TSP", A.integer(TSP_DS)),
          A.name_obj("_CRT", A.integer(CRT_DK)),
          A.name_obj("_TZP", A.integer(TZP_DS))]
    body += A.scope("\\_TZ", A.thermal_zone("THM0", *tz))
    body += extra
    return A.definition_block("SSDT", 2, oem_id, table_id, 0x00001000, body)


# ---------------------------------------------------------------------------------------------
# forwarder
# ---------------------------------------------------------------------------------------------

class PageWriter:
    """Writes the sensor page into the running QEMU's pc.rom through /proc/<pid>/mem."""

    def __init__(self, pid: int, hva: int):
        self.pid, self.hva = pid, hva
        self.fd = os.open(f"/proc/{pid}/mem", os.O_RDWR)
        self.seq = 0

    def read(self, n: int = PAGE_LEN) -> bytes:
        return os.pread(self.fd, n, self.hva)

    def publish(self, values: dict) -> None:
        # seqlock: odd sequence while the body is being rewritten
        self.seq = (self.seq + 1) | 1
        os.pwrite(self.fd, struct.pack("<IIII", MAGIC, VERSION, self.seq, 0), self.hva)
        os.pwrite(self.fd, encode_body(values), self.hva + 16)
        self.seq += 1
        os.pwrite(self.fd, struct.pack("<I", self.seq), self.hva + 8)

    def clear(self) -> None:
        os.pwrite(self.fd, b"\0" * 16, self.hva)

    def close(self) -> None:
        os.close(self.fd)


def page_hva(qmp) -> int:
    """Host virtual address of PAGE_GPA; refuses anything but QEMU's pc.rom."""
    out = qmp("human-monitor-command", command_line=f"gpa2hva {PAGE_GPA:#x}")
    m = re.search(r"\((\S+)\) is (0x[0-9a-fA-F]+)", out or "")
    if not m or m.group(1) != "pc.rom":
        raise RuntimeError(f"sensor page is not in pc.rom: {out!r}")
    return int(m.group(2), 16)


def _log(msg: str) -> None:
    print(f"{time.strftime('%F %T')} {msg}", flush=True)


def forward(pid: int, qmp, root: str = "/", interval: float = 5.0, once: bool = False,
            thermal: bool = True) -> int:
    """Publish host readings into the page until QEMU exits or SIGTERM; thermal=False keeps the
    zone at the fixed default temperature."""
    hva = page_hva(qmp)
    w = PageWriter(pid, hva)
    stop = {"flag": False}

    def _sig(*_):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    _log(f"forwarding {root} -> qemu pid {pid} gpa {PAGE_GPA:#x} hva {hva:#x}")
    last, static_key, stc = None, None, 0
    try:
        while not stop["flag"]:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            r = read_host(root)
            if not thermal:
                r.temp_dk = Reading.temp_dk
            v = r.values()
            b = r.battery
            key = (b.design_mwh, b.full_mwh, b.design_mv, b.cycles, b.present)
            if static_key is not None and key != static_key:
                stc += 1
            static_key = key
            v["STC"] = stc
            if v != last:
                w.publish(v)
                last = v
            if once:
                break
            t_end = time.monotonic() + interval
            while not stop["flag"] and time.monotonic() < t_end:
                time.sleep(0.2)
    except OSError as e:          # QEMU exited under us
        _log(f"stopped: {e}")
    finally:
        try:
            if not once:
                w.clear()
        except OSError:
            pass
        w.close()
    _log("forwarder exit")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="winlink-sensors")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="print what would be forwarded")
    s.add_argument("--root", default="/")
    s = sub.add_parser("forward", help="forward host sensors into the running VM")
    s.add_argument("--root", default="/")
    s.add_argument("--interval", type=float, default=5.0)
    s.add_argument("--once", action="store_true")
    s.add_argument("--no-thermal", action="store_true", help="report a fixed 45 C instead of the host CPU")
    s.add_argument("--qemu-pid", type=int, help="QEMU to attach to (default: the winlink VM's)")
    s = sub.add_parser("peek", help="decode the page as the guest sees it")
    s = sub.add_parser("ssdt", help="write the SSDT for the current host readings")
    s.add_argument("path")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        r = read_host(a.root)
        print(json.dumps({"values": r.values(), "battery": dataclasses.asdict(r.battery), "sources": r.sources},
                         indent=2))
        return 0
    if a.cmd == "ssdt":
        Path(a.path).write_bytes(build_ssdt(read_host(), Parts()))
        return 0
    from . import vm
    pid = getattr(a, "qemu_pid", None) or vm._pid()
    if not pid:
        print("VM not running", file=sys.stderr)
        return 1
    if a.cmd == "peek":
        w = PageWriter(pid, page_hva(vm.qmp))
        print(json.dumps(decode_page(w.read()), indent=2))
        return 0
    return forward(pid, vm.qmp, a.root, a.interval, a.once, thermal=not a.no_thermal)


if __name__ == "__main__":
    sys.exit(main())
