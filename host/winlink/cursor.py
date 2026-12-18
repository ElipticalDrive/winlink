"""Pointer size: make the Windows cursor over app windows match the host's.

xfreerdp draws the pointer bitmaps Windows sends 1:1 and has no option to scale them, so
the size is set where the bitmap is made: in the guest.  Windows draws its cursors at
CursorBaseSize (HKCU\\Control Panel\\Cursors, in 96-DPI units, default 32) times the
session DPI (/scale-desktop), picking the nearest frame from the .cur files (32, 48, 64,
96, 128, 256), so a larger cursor stays crisp instead of being an upscaled bitmap.

Calibration point: the platform defaults look alike, Windows 32 at 96 DPI and Xcursor 24
at 96 DPI, so host Xcursor.size (physical pixels under KDE's "apply scaling themselves")
maps to base = size * 32/24 / (scale/100).  Host 30 at 125 % -> 32.
"""
from __future__ import annotations

import base64
import os

MIN_BASE, MAX_BASE = 32, 256


def host_cursor_px(scale_pct: int, x=None) -> int:
    """Host pointer size in X pixels: Xcursor.size, then $XCURSOR_SIZE, then 24 at scale."""
    v = None
    try:
        from .x11 import X11, X11Error
        try:
            own = x is None
            x = x or X11()
            try:
                v = x.xresource("Xcursor.size")
            finally:
                if own:
                    x.close()
        except (X11Error, OSError):
            v = None
    except ImportError:
        v = None
    for s in (v, os.environ.get("XCURSOR_SIZE")):
        try:
            n = int(float(s))
            if n > 0:
                return n
        except (TypeError, ValueError):
            pass
    return int(round(24 * scale_pct / 100))


def windows_base_size(host_px: int, scale_pct: int) -> int:
    """CursorBaseSize that makes Windows (at scale_pct) draw a host_px-equivalent pointer."""
    base = host_px * 32 / 24 * 100 / max(100, int(scale_pct))
    base = int(round(base / 8) * 8)
    return max(MIN_BASE, min(MAX_BASE, base))


def target_base_size(setting, scale_pct: int) -> int | None:
    """From config `cursor_size`: "auto" (default) follows the host, "off"/false leaves the
    guest alone, a number is the CursorBaseSize itself."""
    v = str(setting).strip().lower()
    if v in ("off", "false", "no", "none", "0", ""):
        return None
    if v == "auto":
        return windows_base_size(host_cursor_px(scale_pct), scale_pct)
    try:
        return max(MIN_BASE, min(MAX_BASE, int(float(v))))
    except ValueError:
        return None


_PS = r"""
$ProgressPreference = 'SilentlyContinue'
$k ='HKCU:\Control Panel\Cursors'
$cur = (Get-ItemProperty -Path $k -Name CursorBaseSize -ErrorAction SilentlyContinue).CursorBaseSize
if ($cur -eq %(size)d) { "unchanged %(size)d"; exit 0 }
Set-ItemProperty -Path $k -Name CursorBaseSize -Type DWord -Value %(size)d
$t = Add-Type -PassThru -Name WinlinkCursor -Namespace Winlink -MemberDefinition @"
[DllImport("user32.dll")] public static extern bool SystemParametersInfoW(uint a, uint u, IntPtr p, uint f);
"@
# 0x2029 = SPI_SETCURSORSIZE (what Settings > Mouse pointer size calls); 0x57 = SPI_SETCURSORS
# reloads the scheme at the new size.  3 = SPIF_UPDATEINIFILE | SPIF_SENDCHANGE.
[void]$t[0]::SystemParametersInfoW(0x2029, 0, [IntPtr]%(size)d, 3)
[void]$t[0]::SystemParametersInfoW(0x57, 0, [IntPtr]::Zero, 3)
"set %(size)d (was $cur)"
"""


def apply_command(size: int) -> str:
    """Guest command line (for AgentClient.exec) that sets the cursor base size if it differs."""
    script = _PS % {"size": int(size)}
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {enc}"
