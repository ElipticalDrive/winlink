"""Minimal ACPI Machine Language (AML) emitter - just enough to build winlink's sensor SSDT
without depending on iasl. Each helper returns encoded bytes; compose them like ASL.

Reference: ACPI 6.5 spec, chapter 20 (AML grammar).
"""

from __future__ import annotations

import struct

# ---------------------------------------------------------------------------------------------
# primitives
# ---------------------------------------------------------------------------------------------

ZERO, ONE, ONES = b"\x00", b"\x01", b"\xff"
NULL_NAME = b"\x00"


def pkglength(body_len: int) -> bytes:
    """PkgLength for a package whose body (after the PkgLength bytes) is body_len bytes long."""
    for n in range(1, 5):
        total = body_len + n
        if n == 1:
            if total < 0x40:
                return bytes([total])
            continue
        if total < (1 << (4 + 8 * (n - 1))):
            out = [((n - 1) << 6) | (total & 0x0F)]
            rest = total >> 4
            for _ in range(n - 1):
                out.append(rest & 0xFF)
                rest >>= 8
            return bytes(out)
    raise ValueError("package too large")


def field_length(bits: int) -> bytes:
    """PkgLength-style encoding of a raw value (used for field widths; does not count itself)."""
    if bits < 0x40:
        return bytes([bits])
    for n in range(2, 5):
        if bits < (1 << (4 + 8 * (n - 1))):
            out = [((n - 1) << 6) | (bits & 0x0F)]
            rest = bits >> 4
            for _ in range(n - 1):
                out.append(rest & 0xFF)
                rest >>= 8
            return bytes(out)
    raise ValueError("field too large")


def nameseg(seg: str) -> bytes:
    seg = seg.upper()
    if not 1 <= len(seg) <= 4 or not (seg[0].isalpha() or seg[0] == "_"):
        raise ValueError(f"bad NameSeg {seg!r}")
    if not all(c.isalnum() or c == "_" for c in seg):
        raise ValueError(f"bad NameSeg {seg!r}")
    return seg.ljust(4, "_").encode()


def name(path: str) -> bytes:
    """NameString: '\\_SB.BAT0', '^PARN', 'X', '\\' ..."""
    prefix = b""
    if path.startswith("\\"):
        prefix, path = b"\\", path[1:]
    else:
        while path.startswith("^"):
            prefix += b"^"
            path = path[1:]
    segs = [s for s in path.split(".") if s] if path else []
    if not segs:
        return prefix + NULL_NAME
    if len(segs) == 1:
        return prefix + nameseg(segs[0])
    if len(segs) == 2:
        return prefix + b"\x2e" + nameseg(segs[0]) + nameseg(segs[1])
    return prefix + b"\x2f" + bytes([len(segs)]) + b"".join(nameseg(s) for s in segs)


def integer(v: int) -> bytes:
    if v < 0:
        raise ValueError("negative integer")
    if v == 0:
        return ZERO
    if v == 1:
        return ONE
    if v == 0xFFFFFFFFFFFFFFFF:
        return ONES
    if v <= 0xFF:
        return b"\x0a" + struct.pack("<B", v)
    if v <= 0xFFFF:
        return b"\x0b" + struct.pack("<H", v)
    if v <= 0xFFFFFFFF:
        return b"\x0c" + struct.pack("<I", v)
    return b"\x0e" + struct.pack("<Q", v)


def string(s: str) -> bytes:
    data = s.encode("ascii", "replace")
    if b"\0" in data:
        raise ValueError("NUL in AML string")
    return b"\x0d" + data + b"\x00"


def eisaid(s: str) -> bytes:
    """EisaId("PNP0C0A") -> compressed 32-bit id as an integer."""
    if len(s) != 7:
        raise ValueError(s)
    c = [ord(x) - 0x40 for x in s[:3]]
    v = (c[0] << 26) | (c[1] << 21) | (c[2] << 16) | int(s[3:], 16)
    # stored byte-swapped (big-endian in memory)
    return integer(struct.unpack("<I", struct.pack(">I", v))[0])


def package(*elements: bytes) -> bytes:
    if len(elements) > 255:
        raise ValueError("use VarPackage")
    body = bytes([len(elements)]) + b"".join(elements)
    return b"\x12" + pkglength(len(body)) + body


def local(n: int) -> bytes:
    return bytes([0x60 + n])


def arg(n: int) -> bytes:
    return bytes([0x68 + n])


# ---------------------------------------------------------------------------------------------
# named objects / blocks
# ---------------------------------------------------------------------------------------------

def _pkg(op: bytes, body: bytes) -> bytes:
    return op + pkglength(len(body)) + body


def scope(path: str, *terms: bytes) -> bytes:
    return _pkg(b"\x10", name(path) + b"".join(terms))


def device(path: str, *terms: bytes) -> bytes:
    return b"\x5b" + _pkg(b"\x82", name(path) + b"".join(terms))


def thermal_zone(path: str, *terms: bytes) -> bytes:
    return b"\x5b" + _pkg(b"\x85", name(path) + b"".join(terms))


def name_obj(path: str, value: bytes) -> bytes:
    return b"\x08" + name(path) + value


def method(path: str, nargs: int, *terms: bytes, serialized: bool = False, sync_level: int = 0) -> bytes:
    flags = (nargs & 7) | (0x08 if serialized else 0) | ((sync_level & 0xF) << 4)
    return _pkg(b"\x14", name(path) + bytes([flags]) + b"".join(terms))


SYSTEM_MEMORY = 0x00
SYSTEM_IO = 0x01


def op_region(path: str, space: int, offset: int, length: int) -> bytes:
    return b"\x5b\x80" + name(path) + bytes([space]) + integer(offset) + integer(length)


ACC_BYTE = 0x01
ACC_DWORD = 0x03


def field(region: str, flags: int, fields: list[tuple[str, int]]) -> bytes:
    """Field(region, flags) { NAME, bits, ... }; a name of '' means reserved (Offset gap)."""
    body = name(region) + bytes([flags])
    for fname, bits in fields:
        if fname:
            body += nameseg(fname) + field_length(bits)
        else:
            body += b"\x00" + field_length(bits)
    return b"\x5b" + _pkg(b"\x81", body)


# ---------------------------------------------------------------------------------------------
# statements / expressions
# ---------------------------------------------------------------------------------------------

def if_(pred: bytes, *terms: bytes) -> bytes:
    return _pkg(b"\xa0", pred + b"".join(terms))


def else_(*terms: bytes) -> bytes:
    return _pkg(b"\xa1", b"".join(terms))


def return_(v: bytes) -> bytes:
    return b"\xa4" + v


def store(src: bytes, dst: bytes) -> bytes:
    return b"\x70" + src + dst


def notify(obj: bytes, value: bytes) -> bytes:
    return b"\x86" + obj + value


def lequal(a: bytes, b: bytes) -> bytes:
    return b"\x93" + a + b


def lnot(a: bytes) -> bytes:
    return b"\x92" + a


def lnotequal(a: bytes, b: bytes) -> bytes:
    return lnot(lequal(a, b))


def land(a: bytes, b: bytes) -> bytes:
    return b"\x90" + a + b


def lor(a: bytes, b: bytes) -> bytes:
    return b"\x91" + a + b


def lgreater(a: bytes, b: bytes) -> bytes:
    return b"\x94" + a + b


def lless(a: bytes, b: bytes) -> bytes:
    return b"\x95" + a + b


def and_(a: bytes, b: bytes, target: bytes = NULL_NAME) -> bytes:
    return b"\x7b" + a + b + target


def add(a: bytes, b: bytes, target: bytes = NULL_NAME) -> bytes:
    return b"\x72" + a + b + target


def multiply(a: bytes, b: bytes, target: bytes = NULL_NAME) -> bytes:
    return b"\x77" + a + b + target


def divide(a: bytes, b: bytes, remainder: bytes = NULL_NAME, quotient: bytes = NULL_NAME) -> bytes:
    return b"\x78" + a + b + remainder + quotient


def index(obj: bytes, idx: bytes, target: bytes = NULL_NAME) -> bytes:
    return b"\x88" + obj + idx + target


# ---------------------------------------------------------------------------------------------
# table
# ---------------------------------------------------------------------------------------------

def definition_block(signature: str, revision: int, oem_id: str, table_id: str, oem_revision: int,
                     body: bytes, creator_id: str = "INTL", creator_revision: int = 0x20250404) -> bytes:
    hdr = struct.pack("<4sIBB6s8sI4sI", signature.encode(), 36 + len(body), revision, 0,
                      oem_id.encode()[:6].ljust(6, b" "), table_id.encode()[:8].ljust(8, b" "),
                      oem_revision, creator_id.encode()[:4].ljust(4, b" "), creator_revision)
    table = bytearray(hdr + body)
    table[9] = (-sum(table)) & 0xFF
    return bytes(table)


def checksum_ok(table: bytes) -> bool:
    return sum(table) & 0xFF == 0 and struct.unpack_from("<I", table, 4)[0] == len(table)
