# winlink: enumerate Start menu apps (shell:AppsFolder) with icons. Windows PowerShell 5.1.
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;

public static class WlIcon {
    [StructLayout(LayoutKind.Sequential)] struct SIZE { public int cx, cy; }
    [StructLayout(LayoutKind.Sequential)] struct BITMAP {
        public int bmType, bmWidth, bmHeight, bmWidthBytes;
        public short bmPlanes, bmBitsPixel;
        public IntPtr bmBits;
    }
    [ComImport, Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellItemImageFactory {
        [PreserveSig] int GetImage(SIZE size, int flags, out IntPtr phbm);
    }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void SHCreateItemFromParsingName(string path, IntPtr pbc, ref Guid riid,
        [MarshalAs(UnmanagedType.Interface)] out object ppv);
    [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr h);
    [DllImport("gdi32.dll")] static extern int GetObject(IntPtr h, int cb, out BITMAP bm);

    const int RESIZETOFIT = 0x1, BIGGERSIZEOK = 0x2, ICONONLY = 0x4;

    static string TryGet(object item, int sz, int flags) {
        IShellItemImageFactory f = (IShellItemImageFactory)item;
        IntPtr hbm;
        SIZE s; s.cx = sz; s.cy = sz;
        if (f.GetImage(s, flags, out hbm) != 0 || hbm == IntPtr.Zero) return "";
        try {
            BITMAP bm;
            if (GetObject(hbm, Marshal.SizeOf(typeof(BITMAP)), out bm) == 0 || bm.bmBits == IntPtr.Zero || bm.bmBitsPixel != 32) return "";
            int w = bm.bmWidth, h = Math.Abs(bm.bmHeight);
            if (w <= 0 || h <= 0) return "";
            // GetImage returns a top-down or bottom-up 32bpp DIB section; bmBits points at the first stored row.
            // DIB sections from the shell are bottom-up when bmHeight > 0 in the DIBSECTION header; GetObject reports positive height
            // regardless, so we detect via first-row alpha heuristics is unreliable; shell thumbnails are bottom-up in practice.
            using (Bitmap bmp = new Bitmap(w, h, PixelFormat.Format32bppPArgb)) {
                BitmapData bd = bmp.LockBits(new Rectangle(0, 0, w, h), ImageLockMode.WriteOnly, PixelFormat.Format32bppPArgb);
                try {
                    int stride = bm.bmWidthBytes;
                    byte[] row = new byte[w * 4];
                    for (int y = 0; y < h; y++) {
                        IntPtr src = new IntPtr(bm.bmBits.ToInt64() + (long)(h - 1 - y) * stride); // bottom-up -> flip
                        Marshal.Copy(src, row, 0, row.Length);
                        Marshal.Copy(row, 0, new IntPtr(bd.Scan0.ToInt64() + (long)y * bd.Stride), row.Length);
                    }
                } finally { bmp.UnlockBits(bd); }
                using (MemoryStream ms = new MemoryStream()) {
                    bmp.Save(ms, ImageFormat.Png);
                    return Convert.ToBase64String(ms.ToArray());
                }
            }
        } finally { DeleteObject(hbm); }
    }

    public static string Get(string aumid) {
        try {
            Guid iid = new Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b");
            object item;
            SHCreateItemFromParsingName("shell:AppsFolder\\" + aumid, IntPtr.Zero, ref iid, out item);
            try {
                string r = TryGet(item, 256, RESIZETOFIT | BIGGERSIZEOK | ICONONLY);
                if (r.Length == 0) r = TryGet(item, 256, RESIZETOFIT | BIGGERSIZEOK);
                if (r.Length == 0) r = TryGet(item, 64, ICONONLY);
                return r;
            } finally { Marshal.ReleaseComObject(item); }
        } catch { return ""; }
    }
}
'@

$junk = 'uninstall|^readme|read me|release notes|\bhelp\b|documentation|\bmanual\b|^visit |website|^http'
$items = (New-Object -ComObject Shell.Application).NameSpace('shell:AppsFolder').Items()
$out = New-Object System.Collections.ArrayList
$seen = @{}
foreach ($it in $items) {
    try {
        $name = [string]$it.Name
        $aumid = [string]$it.Path
        if (-not $name -or -not $aumid) { continue }
        if ($aumid -match '^https?:' -or $aumid -match '(?i)\.url$') { continue }
        if ($name -match "(?i)$junk" -or $aumid -match '(?i)uninstall|unins\d*\.exe') { continue }
        if ($seen.ContainsKey($aumid)) { continue }
        $seen[$aumid] = $true
        $icon = ''
        try { $icon = [WlIcon]::Get($aumid) } catch { $icon = '' }
        [void]$out.Add([ordered]@{ name = $name; aumid = $aumid; icon = [string]$icon })
    } catch { }
}
$arr = $out.ToArray()
if ($arr.Count -eq 0) { [Console]::Out.Write('[]') }
elseif ($arr.Count -eq 1) { [Console]::Out.Write('[' + (ConvertTo-Json -InputObject $arr[0] -Compress -Depth 4) + ']') }
else { [Console]::Out.Write((ConvertTo-Json -InputObject $arr -Compress -Depth 4)) }
