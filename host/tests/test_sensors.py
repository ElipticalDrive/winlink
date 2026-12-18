"""Tests for the AML emitter, sensor reading/forwarding codec, SMBIOS extras and VM sizing helpers."""

import struct
import tempfile
import unittest
from pathlib import Path

from winlink import aml, identity, sensors, vm, config


def _pkglen(data: bytes, i: int) -> tuple[int, int]:
    """Decode an AML PkgLength at data[i]; returns (length incl. its own bytes, bytes used)."""
    lead = data[i]
    n = lead >> 6
    if n == 0:
        return lead & 0x3F, 1
    v = lead & 0x0F
    for k in range(n):
        v |= data[i + 1 + k] << (4 + 8 * k)
    return v, n + 1


def _fake_root(tmp: Path, *, status="Discharging", energy_now=40000000, online="0", lid="open",
               temp=55000, fans=(3100, 2900)) -> Path:
    bat = tmp / "sys/class/power_supply/BAT0"
    bat.mkdir(parents=True)
    for k, v in {"type": "Battery", "present": "1", "status": status, "energy_now": energy_now,
                 "energy_full": 76000000, "energy_full_design": 80000000, "power_now": 12500000,
                 "voltage_now": 16100000, "voltage_min_design": 15520000, "cycle_count": 42,
                 "capacity": 52, "model_name": "TESTBAT", "manufacturer": "ACME", "serial_number": "77",
                 "technology": "Li-ion"}.items():
        (bat / k).write_text(f"{v}\n")
    ac = tmp / "sys/class/power_supply/AC"
    ac.mkdir(parents=True)
    (ac / "type").write_text("Mains\n")
    (ac / "online").write_text(online + "\n")
    lidd = tmp / "proc/acpi/button/lid/LID0"
    lidd.mkdir(parents=True)
    (lidd / "state").write_text(f"state:      {lid}\n")
    h0 = tmp / "sys/class/hwmon/hwmon0"
    h0.mkdir(parents=True)
    (h0 / "name").write_text("k10temp\n")
    (h0 / "temp1_input").write_text(f"{temp}\n")
    h1 = tmp / "sys/class/hwmon/hwmon1"
    h1.mkdir(parents=True)
    (h1 / "name").write_text("thinkpad\n")
    for i, f in enumerate(fans, 1):
        (h1 / f"fan{i}_input").write_text(f"{f}\n")
    return tmp


class AmlTest(unittest.TestCase):
    def test_pkglength_roundtrip(self):
        for body in (0, 1, 61, 62, 63, 64, 4000, 4094, 4095, 70000, 1 << 20):
            enc = aml.pkglength(body)
            total, used = _pkglen(enc, 0)
            self.assertEqual(used, len(enc))
            self.assertEqual(total, body + len(enc))

    def test_names(self):
        self.assertEqual(aml.name("_SB"), b"_SB_")
        self.assertEqual(aml.name("\\_SB.BAT0"), b"\\\x2e_SB_BAT0")
        self.assertEqual(aml.name("\\_SB.PCI0.LPCB"), b"\\\x2f\x03_SB_PCI0LPCB")
        self.assertEqual(aml.name("^CBPR"), b"^CBPR")

    def test_integers(self):
        self.assertEqual(aml.integer(0), b"\x00")
        self.assertEqual(aml.integer(1), b"\x01")
        self.assertEqual(aml.integer(0x80), b"\x0a\x80")
        self.assertEqual(aml.integer(0x1234), b"\x0b\x34\x12")
        self.assertEqual(aml.integer(0x12345678), b"\x0c\x78\x56\x34\x12")
        self.assertEqual(aml.eisaid("PNP0C0A"), b"\x0c\x41\xd0\x0c\x0a")


class SsdtTest(unittest.TestCase):
    def _check(self, tbl: bytes):
        self.assertEqual(tbl[:4], b"SSDT")
        self.assertEqual(struct.unpack_from("<I", tbl, 4)[0], len(tbl))
        self.assertTrue(aml.checksum_ok(tbl))
        self.assertEqual(tbl[10:16], b"LENOVO")
        # top-level term list: a sequence of Scope() ops whose PkgLengths tile the body exactly
        i = 36
        while i < len(tbl):
            self.assertEqual(tbl[i], 0x10)
            ln, _ = _pkglen(tbl, i + 1)
            i += 1 + ln
        self.assertEqual(i, len(tbl))
        # names used inside method bodies must not be parent-relative ('^' resolves from the method)
        self.assertNotIn(b"^WLUP", tbl)

    def test_full_and_partial(self):
        r = sensors.Reading()
        for parts in (sensors.Parts(), sensors.Parts(battery=False), sensors.Parts(lid=False, fans=False),
                      sensors.Parts(battery=False, lid=False, thermal=False, fans=False)):
            tbl = sensors.build_ssdt(r, parts)
            self._check(tbl)
            self.assertEqual(b"PNP0C0A" in tbl or aml.eisaid("PNP0C0A")[1:] in tbl, parts.battery)
            self.assertEqual(struct.pack("<I", sensors.PAGE_GPA) in tbl, True)

    def test_defaults_baked_in(self):
        with tempfile.TemporaryDirectory() as d:
            r = sensors.read_host(_fake_root(Path(d)))
        tbl = sensors.build_ssdt(r, sensors.Parts())
        self.assertIn(b"TESTBAT", tbl)
        self.assertIn(b"ACME", tbl)


class ReadHostTest(unittest.TestCase):
    def test_units(self):
        with tempfile.TemporaryDirectory() as d:
            r = sensors.read_host(_fake_root(Path(d)))
        b = r.battery
        self.assertEqual(b.remaining_mwh, 40000)       # uWh -> mWh
        self.assertEqual(b.full_mwh, 76000)
        self.assertEqual(b.design_mwh, 80000)
        self.assertEqual(b.rate_mw, 12500)             # uW -> mW
        self.assertEqual(b.voltage_mv, 16100)          # uV -> mV
        self.assertEqual(b.design_mv, 15520)
        self.assertEqual(b.state, 1)                   # discharging
        self.assertEqual(b.cycles, 42)
        self.assertEqual(b.technology, "LION")
        self.assertFalse(r.ac_online)
        self.assertTrue(r.lid_open)
        self.assertEqual(r.temp_dk, 550 + 2732)        # m°C -> 0.1 K
        self.assertEqual(r.fans, [3100, 2900])

    def test_charge_based_and_critical(self):
        with tempfile.TemporaryDirectory() as d:
            root = _fake_root(Path(d), lid="closed", temp=200000)
            bat = root / "sys/class/power_supply/BAT0"
            for k in ("energy_now", "energy_full", "energy_full_design", "power_now"):
                (bat / k).unlink()
            (bat / "charge_now").write_text("1000000\n")        # 1 Ah
            (bat / "charge_full").write_text("5000000\n")
            (bat / "charge_full_design").write_text("5200000\n")
            (bat / "current_now").write_text("1000000\n")
            (bat / "capacity").write_text("4\n")
            r = sensors.read_host(root)
        self.assertEqual(r.battery.remaining_mwh, 15520)       # Ah x design V
        self.assertEqual(r.battery.rate_mw, 16100)             # A x V
        self.assertEqual(r.battery.state, 1 | 4)
        self.assertFalse(r.lid_open)
        self.assertEqual(r.temp_dk, sensors.TEMP_CAP_DK)       # clamped below _CRT

    def test_idle_rate_ignored(self):
        """Firmware garbage (1.1 kW at "Full") must not reach _BST."""
        with tempfile.TemporaryDirectory() as d:
            root = _fake_root(Path(d))
            bat = root / "sys/class/power_supply/BAT0"
            (bat / "power_now").write_text("1129467000\n")
            (bat / "status").write_text("Full\n")
            self.assertEqual(sensors.read_host(root).battery.rate_mw, 0)
            (bat / "status").write_text("Discharging\n")
            self.assertEqual(sensors.read_host(root).battery.rate_mw, 250000)

    def test_empty_root_gives_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            r = sensors.read_host(d)
        self.assertTrue(r.ac_online)
        self.assertGreater(r.battery.design_mwh, 0)
        self.assertEqual(r.sources, {})


class PageTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            vals = sensors.read_host(_fake_root(Path(d))).values()
        page = sensors.encode_page(vals, 6)
        self.assertLessEqual(len(page), sensors.PAGE_LEN)
        out = sensors.decode_page(page + b"\0" * (sensors.PAGE_LEN - len(page)))
        self.assertEqual(out["SEQ"], 6)
        for code, _ in sensors.FIELDS:
            self.assertEqual(out[code], vals.get(code, 0) & 0xFFFFFFFF)
        self.assertIsNone(sensors.decode_page(b"\0" * sensors.PAGE_LEN))

    def test_writer_seqlock(self):
        """PageWriter against a plain file standing in for /proc/<pid>/mem."""
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"\xff" * 0x2000)
            f.flush()
            w = sensors.PageWriter.__new__(sensors.PageWriter)
            import os
            w.fd = os.open(f.name, os.O_RDWR)
            w.hva = 0x1000
            w.seq = 0
            try:
                w.publish({"BRC": 1234, "ACP": 1})
                d1 = sensors.decode_page(w.read())
                w.publish({"BRC": 1200, "ACP": 0})
                d2 = sensors.decode_page(w.read())
                self.assertEqual((d1["BRC"], d1["ACP"]), (1234, 1))
                self.assertEqual((d2["BRC"], d2["ACP"]), (1200, 0))
                self.assertEqual(d1["SEQ"] % 2, 0)
                self.assertGreater(d2["SEQ"], d1["SEQ"])
                w.clear()
                self.assertIsNone(sensors.decode_page(w.read()))
            finally:
                os.close(w.fd)


class SmbiosTest(unittest.TestCase):
    FORMATTED = {8: 9, 13: 22, 22: 26, 26: 22, 27: 15, 28: 22, 29: 22, 41: 11}

    def test_extras_structure(self):
        b = sensors.BatteryInfo()
        for st in identity.laptop_structs(b, True):
            t, ln = st[0], st[1]
            self.assertEqual(ln, self.FORMATTED[t], f"type {t}")
            self.assertTrue(st.endswith(b"\0\0"))
            nstr = len([s for s in st[ln:].split(b"\0") if s])
            self.assertGreater(nstr, 0)
        t22 = next(s for s in identity.laptop_structs(b, False) if s[0] == 22)
        cap, mult = struct.unpack_from("<H", t22, 10)[0], t22[21]
        self.assertEqual(cap * mult, b.design_mwh // mult * mult)
        self.assertFalse(any(s[0] in (26, 27, 28, 29) for s in identity.laptop_structs(None, False)))


class VmSizingTest(unittest.TestCase):
    def test_idema(self):
        self.assertEqual(vm.idema_bytes(128), 128035676160)
        self.assertEqual(vm.idema_bytes(256), 256060514304)
        self.assertEqual(vm.idema_bytes(512), 512110190592)

    def test_topology(self):
        cfg = config.Config()
        cfg.cpus = 8
        self.assertEqual(vm.topology(cfg), (8, 4, 2))
        cfg.cpus = 3
        self.assertEqual(vm.topology(cfg), (3, 3, 1))
        cfg.cpus = "host"
        n, c, t = vm.topology(cfg)
        self.assertEqual(n, c * t)


if __name__ == "__main__":
    unittest.main()
