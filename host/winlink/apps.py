"""Windows app catalogue -> Linux start-menu integration, plus path/target helpers.

* `sync()` turns the agent's `apps` list (shell:AppsFolder) into
  winlink-<slug>.desktop files, PNG icons, a "Windows Apps" submenu and a few
  fixed entries; a manifest (STATE_DIR/apps.json) remembers slugs, hidden apps
  and what we wrote so stale entries can be removed.  Only files named
  winlink-* (and our .menu/.directory) are ever touched.
* `AppIndex` maps a Windows window (aumid / exe) to its app slug, which is the
  desktop-file id the linker puts on the X window for Plasma's task manager.
* `to_windows_path()` / `classify_target()` / `win_quote()` translate Linux
  paths and arguments for `winlink run`.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

PREFIX = "winlink-"
CATEGORY = "X-WinLink"
FIXED_SLUGS = ("desktop", "shutdown")

# Built-in junk filter (fnmatch on lower-cased name / aumid).
JUNK_NAME_PATTERNS = [
    "uninstall*", "*uninstaller*", "*readme*", "*read me*", "*release notes*", "*license*",
    "*documentation*", "*help*", "*website*", "*web site*", "*manual*", "*changelog*",
    "*on the web", "*faq*", "*support*",
]
JUNK_AUMID_PATTERNS = [
    "http://*", "https://*", "*.url", "*.chm", "*.txt", "*.htm", "*.html", "*.pdf", "*.rtf",
    "*.ini", "*.log", "*.msc", "*uninst*.exe", "*unins0*.exe",
    # things that make no sense (or don't work) through a RemoteApp session
    "microsoft.windows.remotedesktop", "*!clicktodoapp", "microsoft.xboxgamingoverlay_*",
    "*\\livecaptions.exe", "*\\voiceaccess.exe", "*\\narrator.exe", "*\\magnify.exe",
    "*\\osk.exe", "*\\mdsched.exe", "*\\recoverydrive.exe", "microsoft.windowscamera_*",
    "*!webexperiencehost", "*!windowsbackup",
]

# Windows known-folder GUIDs used in shell:AppsFolder ids of classic Win32 apps.
KNOWN_FOLDERS = {
    "{6D809377-6AF0-444B-8957-A3773F02200E}": r"C:\Program Files",
    "{905E63B6-C1BF-494E-B29C-65B732D3D21A}": r"C:\Program Files",
    "{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}": r"C:\Program Files (x86)",
    "{6365D5A7-0F0D-45E5-87F6-0DA56B6A4F7D}": r"C:\Program Files\Common Files",
    "{DE974D24-D9C6-4D3E-BF91-F4455120B917}": r"C:\Program Files (x86)\Common Files",
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}": r"C:\Windows\System32",
    "{D65231B0-B2F1-4857-A4CE-A8E7C6EA7D27}": r"C:\Windows\SysWOW64",
    "{F38BF404-1D43-42F2-9305-67DE0B28FC23}": r"C:\Windows",
    "{62AB5D82-FDC1-4DC3-A9DD-070D1D495D97}": r"C:\ProgramData",
    "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}": r"C:\Users\{user}\AppData\Local",
    "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}": r"C:\Users\{user}\AppData\Roaming",
    "{5E6C858F-0E22-4760-9AFE-EA3317B67173}": r"C:\Users\{user}",
    "{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}": r"C:\Users\{user}\AppData\Roaming\Microsoft\Windows\Start Menu\Programs",
}


# ----------------------------------------------------------------------------
# paths
# ----------------------------------------------------------------------------
@dataclass
class MenuPaths:
    applications: Path
    icons: Path
    directories: Path
    menus: Path

    @classmethod
    def default(cls) -> "MenuPaths":
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        conf = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return cls.under(data, conf)

    @classmethod
    def under(cls, data_home: Path, config_home: Path | None = None) -> "MenuPaths":
        data_home = Path(data_home)
        config_home = Path(config_home) if config_home else data_home / "config"
        return cls(applications=data_home / "applications",
                   icons=data_home / "winlink/icons",  # referenced by absolute path (64x64 PNGs)
                   directories=data_home / "desktop-directories",
                   menus=config_home / "menus/applications-merged")


# ----------------------------------------------------------------------------
# slugs / filters
# ----------------------------------------------------------------------------
def slug_base(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:40].rstrip("-") or "app"


def make_slug(name: str, aumid: str) -> str:
    """Stable, readable slug: name part + 6 hex of sha1(aumid)."""
    return f"{slug_base(name)}-{hashlib.sha1(aumid.encode('utf-8')).hexdigest()[:6]}"


def is_junk(app: dict) -> bool:
    name = (app.get("name") or "").lower()
    aumid = (app.get("aumid") or "").lower()
    if not name or not aumid:
        return True
    return (any(fnmatch.fnmatchcase(name, p) for p in JUNK_NAME_PATTERNS)
            or any(fnmatch.fnmatchcase(aumid, p) for p in JUNK_AUMID_PATTERNS))


def split_patterns(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in re.split(r"[;,\n]", str(value)) if p.strip()]


def _matches(app: dict, patterns: list[str]) -> bool:
    keys = [(app.get("name") or "").lower(), (app.get("aumid") or "").lower(),
            (app.get("slug") or "").lower()]
    return any(fnmatch.fnmatchcase(k, p.lower()) for p in patterns for k in keys)


# ----------------------------------------------------------------------------
# aumid / exe helpers
# ----------------------------------------------------------------------------
def aumid_exe_path(aumid: str, user: str = "") -> str | None:
    """Win32 AppsFolder ids are "{KNOWNFOLDER}\\rel\\x.exe" or absolute paths."""
    a = aumid.strip()
    m = re.match(r"^(\{[0-9A-Fa-f-]{36}\})\\(.+)$", a)
    if m:
        base = KNOWN_FOLDERS.get(m.group(1).upper())
        if not base:
            return None
        a = base.replace("{user}", user or "user") + "\\" + m.group(2)
    if re.match(r"^[A-Za-z]:\\", a) and a.lower().endswith(".exe"):
        return a
    return None


def is_packaged_aumid(aumid: str) -> bool:
    return "!" in aumid and "\\" not in aumid


def exe_basename(path: str) -> str:
    return path.replace("/", "\\").rsplit("\\", 1)[-1].lower()


# ----------------------------------------------------------------------------
# manifest
# ----------------------------------------------------------------------------
class AppStore:
    """STATE_DIR/apps.json: {"apps": {aumid: {...}}, "hidden": [...], "learned_exes": {...}}"""

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "apps.json"
        self.data = {"version": 1, "apps": {}, "hidden": [], "learned_exes": {}, "fixed": []}
        if self.path.exists():
            try:
                d = json.loads(self.path.read_text())
                if isinstance(d, dict):
                    self.data.update(d)
            except (OSError, ValueError):
                pass

    @property
    def apps(self) -> dict:
        return self.data["apps"]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def mtime(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def is_hidden(self, app: dict) -> bool:
        hid = {h.lower() for h in self.data.get("hidden", [])}
        return (app.get("aumid", "").lower() in hid or app.get("slug", "").lower() in hid)

    def hide(self, key: str):
        if key not in self.data["hidden"]:
            self.data["hidden"].append(key)

    def unhide(self, key: str) -> bool:
        before = len(self.data["hidden"])
        self.data["hidden"] = [h for h in self.data["hidden"] if h.lower() != key.lower()]
        return len(self.data["hidden"]) != before

    def learn_exe(self, exe: str, slug: str):
        if exe and slug:
            self.data.setdefault("learned_exes", {})[exe.lower()] = slug

    def resolve(self, query: str) -> dict | None:
        """slug (exact) > aumid (exact) > name (case-insensitive, unique) > unique slug prefix."""
        q = query.strip()
        apps = list(self.apps.values())
        for key in ("slug", "aumid"):
            for a in apps:
                if a.get(key) == q:
                    return a
        ql = q.lower()
        hits = [a for a in apps if (a.get("name") or "").lower() == ql]
        if len(hits) == 1:
            return hits[0]
        hits = [a for a in apps if a.get("slug", "").startswith(ql)]
        if len(hits) == 1:
            return hits[0]
        hits = [a for a in apps if ql in (a.get("name") or "").lower()]
        return hits[0] if len(hits) == 1 else None


# ----------------------------------------------------------------------------
# desktop files
# ----------------------------------------------------------------------------
def _exec_quote(arg: str) -> str:
    """Quote one Exec= argument per the Desktop Entry spec."""
    if re.fullmatch(r"[A-Za-z0-9_./:=+,@-]+", arg):
        return arg.replace("%", "%%")
    esc = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return '"' + esc.replace("%", "%%") + '"'


def _value(s: str) -> str:
    return s.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "").replace("\t", "\\t")


def desktop_id(slug: str) -> str:
    return PREFIX + slug


def desktop_entry(app: dict, winlink: str, icon: str | None) -> str:
    exec_line = " ".join(_exec_quote(a) for a in (winlink, "run", "--app", app["slug"])) + " %F"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.5",
        f"Name={_value(app['name'])}",
        "GenericName=Windows application",
        f"Comment={_value('Windows app (winlink): ' + app['aumid'])}",
        f"Exec={_value(exec_line)}",
        f"TryExec={_value(winlink)}",
        f"Icon={_value(icon or 'computer')}",
        "Terminal=false",
        f"Categories={CATEGORY};",
        "Keywords=windows;winlink;",
        "StartupNotify=false",
        "X-KDE-StartupNotify=false",
        f"X-WinLink-AUMID={_value(app['aumid'])}",
        f"X-WinLink-Slug={app['slug']}",
    ]
    return "\n".join(lines) + "\n"


def fixed_entries(winlink: str) -> dict[str, str]:
    def entry(name, comment, args, icon):
        ex = " ".join(_exec_quote(a) for a in [winlink] + args)
        return "\n".join([
            "[Desktop Entry]", "Type=Application", "Version=1.5", f"Name={name}",
            f"Comment={comment}", f"Exec={_value(ex)}", f"TryExec={_value(winlink)}", f"Icon={icon}",
            "Terminal=false", f"Categories={CATEGORY};", "Keywords=windows;winlink;",
            "StartupNotify=false", ""])
    return {
        "desktop": entry("Windows Desktop (full session)",
                         "Open the whole Windows desktop (ends the app session)",
                         ["desktop"], "computer"),
        "shutdown": entry("Windows VM: shut down", "Shut down the winlink Windows VM",
                          ["session", "stop", "--force", "--vm"], "system-shutdown"),
    }


DIRECTORY_FILE = "winlink.directory"
MENU_FILE = "winlink.menu"


def directory_entry() -> str:
    return ("[Desktop Entry]\nType=Directory\nName=Windows Apps\n"
            "Comment=Applications running in the winlink Windows VM\nIcon=computer\n")


def menu_xml() -> str:
    return f"""<!DOCTYPE Menu PUBLIC "-//freedesktop//DTD Menu 1.0//EN"
 "http://www.freedesktop.org/standards/menu-spec/menu-1.0.dtd">
<!-- generated by winlink; removed by `winlink apps clean` -->
<Menu>
  <Name>Applications</Name>
  <Menu>
    <Name>WinLink</Name>
    <Directory>{DIRECTORY_FILE}</Directory>
    <Include>
      <Category>{CATEGORY}</Category>
    </Include>
  </Menu>
</Menu>
"""


def _write_if_changed(path: Path, data: bytes | str) -> bool:
    raw = data.encode() if isinstance(data, str) else data
    try:
        if path.read_bytes() == raw:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)
    return True


def _ours(path: Path) -> bool:
    return path.name.startswith(PREFIX) and path.suffix in (".desktop", ".png")


@dataclass
class SyncReport:
    added: list
    updated: list
    removed: list
    skipped: list
    hidden: list

    def summary(self) -> str:
        return (f"{len(self.added)} added, {len(self.updated)} updated, {len(self.removed)} removed, "
                f"{len(self.hidden)} hidden, {len(self.skipped)} filtered")


def sync(discovered: list[dict], store: AppStore, paths: MenuPaths, winlink: str,
         include=(), exclude=(), only=(), prune: bool = True) -> SyncReport:
    """Write desktop entries for `discovered` apps; remove entries for apps that vanished.

    include: if non-empty, only apps matching these globs are kept.
    exclude/only: additional glob filters (only = include for this run).
    prune: remove entries for apps no longer discovered (False with --only).
    """
    include, exclude, only = split_patterns(include), split_patterns(exclude), split_patterns(only)
    rep = SyncReport([], [], [], [], [])
    old = dict(store.apps)
    new_apps: dict[str, dict] = {}
    used_slugs = {}
    for raw in discovered:
        aumid, name = (raw.get("aumid") or "").strip(), (raw.get("name") or "").strip()
        if not aumid or not name:
            continue
        prev = old.get(aumid)
        slug = prev["slug"] if prev else make_slug(name, aumid)
        if slug in used_slugs and used_slugs[slug] != aumid:
            slug = f"{slug_base(name)}-{hashlib.sha1(aumid.encode()).hexdigest()[:10]}"
        used_slugs[slug] = aumid
        app = {"aumid": aumid, "name": name, "slug": slug}
        if is_junk(app) or (include and not _matches(app, include)) or \
                (exclude and _matches(app, exclude)) or (only and not _matches(app, only)):
            rep.skipped.append(name)
            if only and prev and not prune:
                new_apps[aumid] = prev  # untouched by a filtered run
            continue
        if store.is_hidden(app):
            rep.hidden.append(name)
            continue
        icon_path = None
        b64 = raw.get("icon") or ""
        paths.icons.mkdir(parents=True, exist_ok=True)
        png = paths.icons / f"{PREFIX}{slug}.png"
        if b64:
            try:
                data = base64.b64decode(b64, validate=False)
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    _write_if_changed(png, data)
                    icon_path = str(png)
            except (ValueError, OSError):
                pass
        elif png.exists():
            icon_path = str(png)
        app["icon"] = icon_path or ""
        dfile = paths.applications / f"{PREFIX}{slug}.desktop"
        changed = _write_if_changed(dfile, desktop_entry(app, winlink, icon_path))
        if not prev:
            rep.added.append(name)
        elif changed:
            rep.updated.append(name)
        new_apps[aumid] = app
    if not prune:
        for aumid, prev in old.items():
            new_apps.setdefault(aumid, prev)
    # remove entries for apps that disappeared or got hidden/filtered
    keep_slugs = {a["slug"] for a in new_apps.values()} | set(FIXED_SLUGS)
    for aumid, prev in old.items():
        if prev["slug"] not in keep_slugs:
            _remove_app_files(prev["slug"], paths)
            rep.removed.append(prev.get("name", prev["slug"]))
    store.data["apps"] = new_apps
    write_menu_files(paths, winlink)
    store.save()
    return rep


def _remove_app_files(slug: str, paths: MenuPaths):
    for p in (paths.applications / f"{PREFIX}{slug}.desktop", paths.icons / f"{PREFIX}{slug}.png"):
        if _ours(p):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


def write_menu_files(paths: MenuPaths, winlink: str):
    _write_if_changed(paths.directories / DIRECTORY_FILE, directory_entry())
    _write_if_changed(paths.menus / MENU_FILE, menu_xml())
    for slug, text in fixed_entries(winlink).items():
        _write_if_changed(paths.applications / f"{PREFIX}{slug}.desktop", text)


def remove_app(store: AppStore, paths: MenuPaths, query: str) -> dict | None:
    """Hide one app (survives later syncs) and delete its menu entry."""
    app = store.resolve(query)
    if not app:
        return None
    store.hide(app["aumid"])
    _remove_app_files(app["slug"], paths)
    store.apps.pop(app["aumid"], None)
    store.save()
    return app


def clean_all(store: AppStore, paths: MenuPaths) -> int:
    """Remove every file winlink generated (desktop files, icons, menu, directory)."""
    n = 0
    for d in (paths.applications, paths.icons):
        if d.is_dir():
            for p in d.iterdir():
                if _ours(p):
                    p.unlink()
                    n += 1
    for p in (paths.directories / DIRECTORY_FILE, paths.menus / MENU_FILE):
        if p.exists():
            p.unlink()
            n += 1
    store.data["apps"] = {}
    store.save()
    return n


def refresh_desktop_caches(paths: MenuPaths):
    """Best effort: let Plasma/others notice new entries."""
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(paths.applications)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if shutil.which("kbuildsycoca6"):
        subprocess.run(["kbuildsycoca6"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=120)


# ----------------------------------------------------------------------------
# window -> app mapping
# ----------------------------------------------------------------------------
class AppIndex:
    """Maps a Windows window (aumid / exe) to a desktop-file id ("winlink-<slug>")."""

    def __init__(self, store: AppStore, user: str = ""):
        self.by_aumid: dict[str, str] = {}
        self.by_exe: dict[str, str] = {}
        base: dict[str, set] = {}
        for a in store.apps.values():
            self.by_aumid[a["aumid"].lower()] = a["slug"]
            exe = aumid_exe_path(a["aumid"], user)
            if exe:
                self.by_exe[exe.lower()] = a["slug"]
                base.setdefault(exe_basename(exe), set()).add(a["slug"])
        self.by_base = {b: next(iter(s)) for b, s in base.items() if len(s) == 1}
        valid = {a["slug"] for a in store.apps.values()}
        self.learned = {k: v for k, v in store.data.get("learned_exes", {}).items() if v in valid}

    def slug_for(self, aumid: str = "", exe: str = "") -> str | None:
        if aumid and aumid.lower() in self.by_aumid:
            return self.by_aumid[aumid.lower()]
        e = exe.lower()
        if e:
            for table in (self.by_exe, self.learned):
                if e in table:
                    return table[e]
            b = exe_basename(e)
            if b in self.by_base:
                return self.by_base[b]
            if b in self.learned:
                return self.learned[b]
        return None

    def desktop_for(self, win) -> str | None:
        s = self.slug_for(getattr(win, "aumid", ""), getattr(win, "exe", ""))
        return desktop_id(s) if s else None


# ----------------------------------------------------------------------------
# run-target helpers
# ----------------------------------------------------------------------------
_WIN_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|shell:|%[A-Za-z_]+%)", re.I)


def classify_target(s: str) -> str:
    """'windows' (path/URI understood by the guest), 'linux' (host path), or 'app' (app id)."""
    if _WIN_PATH_RE.match(s) or re.match(r"^[a-z][a-z0-9+.-]+://", s, re.I):
        return "windows"
    if s.startswith(("/", "~", "./", "../")) or os.path.exists(s):
        return "linux"
    return "app"


def to_windows_path(path: str, home: str | None = None, share_root: bool = False) -> str:
    """Linux path -> UNC path through FreeRDP drive redirection.

    $HOME is shared as \\\\tsclient\\home (/drive:home,$HOME); with share_root,
    everything else is reachable as \\\\tsclient\\root (/drive:root,/).
    """
    home = os.path.realpath(home or os.path.expanduser("~"))
    p = os.path.realpath(os.path.expanduser(path))
    if p == home or p.startswith(home.rstrip("/") + "/"):
        rel = os.path.relpath(p, home)
        return "\\\\tsclient\\home" + ("" if rel == "." else "\\" + rel.replace("/", "\\"))
    if share_root:
        return "\\\\tsclient\\root" + p.replace("/", "\\")
    raise ValueError(f"{path}: only files under {home} are shared with Windows "
                     f"(set rdp_share_root = true in the config to share /)")


def win_quote(arg: str) -> str:
    """Quote one argument for a Windows command line (CommandLineToArgvW rules)."""
    if arg and not re.search(r'[\s"]', arg):
        return arg
    out, bs = ['"'], 0
    for ch in arg:
        if ch == "\\":
            bs += 1
        elif ch == '"':
            out.append("\\" * (2 * bs + 1) + '"')
            bs = 0
        else:
            out.append("\\" * bs + ch)
            bs = 0
    out.append("\\" * (2 * bs) + '"')
    return "".join(out)


def win_cmdline(args: list[str]) -> str:
    return " ".join(win_quote(a) for a in args)
