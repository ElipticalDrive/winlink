"""`winlink` command line: run Windows apps as Linux windows, manage the session and menu.

Top-level parser; VM-layer commands (`setup`, `vm ...`) are registered by
winlink.vmcli.  Session/link/menu commands live here.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import __version__


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def die(msg: str, code: int = 1) -> int:
    """Report an error on stderr, and as a desktop notification when not run from a terminal."""
    print(f"winlink: {msg}", file=sys.stderr)
    if not _interactive() and shutil.which("notify-send") and os.environ.get("DISPLAY"):
        subprocess.run(["notify-send", "-a", "winlink", "-i", "dialog-error", "winlink", msg],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    return code


def confirm(question: str) -> bool:
    if _interactive():
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    for tool, argv in (("kdialog", ["kdialog", "--title", "winlink", "--yesno", question]),
                       ("zenity", ["zenity", "--question", "--title=winlink", f"--text={question}"])):
        if shutil.which(tool) and os.environ.get("DISPLAY"):
            return subprocess.run(argv).returncode == 0
    return False


def _cfg():
    from . import config
    return config.load()


def _agent(cfg, timeout=10.0):
    from .agentclient import AgentClient
    return AgentClient.from_config(cfg, timeout=timeout)


def _store(a=None):
    """App manifest; `--dest DIR` (testing) keeps it under DIR/state instead of STATE_DIR."""
    from .apps import AppStore
    if a is not None and getattr(a, "dest", None):
        return AppStore(Path(a.dest) / "state")
    from . import config
    return AppStore(config.STATE_DIR)


_notified = False


def _progress(state: str):
    global _notified
    msg = {"starting-vm": "starting the Windows VM ...", "connecting": "connecting RDP ...",
           "waiting-agent": "waiting for the Windows session ..."}.get(state)
    if not msg:
        return
    if sys.stderr.isatty():
        print(f"winlink: {msg}", file=sys.stderr)
    elif not _notified and shutil.which("notify-send") and os.environ.get("DISPLAY"):
        _notified = True  # launched from the menu: one hint that a cold start takes a while
        subprocess.Popen(["notify-send", "-a", "winlink", "-i", "computer", "-t", "8000", "winlink",
                          "Starting Windows - the app will appear shortly"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _ensure_session():
    from . import session
    return session.ensure_session(progress=_progress)


# ----------------------------------------------------------------------------
# run
# ----------------------------------------------------------------------------
def build_launch(cfg, store, app_query: str | None, target: str | None, extra: list[str],
                 home: str | None = None) -> dict:
    """Resolve `winlink run` arguments into an agent launch request (pure-ish, testable)."""
    from .apps import aumid_exe_path, classify_target, to_windows_path, win_cmdline
    from .session import opt
    share_root = bool(opt(cfg, "rdp_share_root", False))

    def conv(arg: str, force: bool = False) -> str:
        if (force or os.path.exists(arg)) and classify_target(arg) == "linux":
            return to_windows_path(arg, home, share_root)
        return arg

    home_cwd = f"C:\\Users\\{cfg.username}"  # the guest profile, not the agent's directory
    app = None
    docs = list(extra)
    if app_query:
        app = store.resolve(app_query)
        if not app:
            raise LookupError(f"unknown app {app_query!r} (see `winlink apps list`)")
        if target:
            docs.insert(0, target)
    elif target:
        kind = classify_target(target)
        if kind == "app":
            app = store.resolve(target)
            if not app:
                raise LookupError(f"{target!r} is neither a known app nor an existing path "
                                  f"(see `winlink apps list`)")
        elif kind == "linux":
            return {"target": conv(target, force=True), "args": win_cmdline([conv(a) for a in docs]),
                    "cwd": home_cwd, "app": None}
        else:
            return {"target": target, "args": win_cmdline([conv(a) for a in docs]), "cwd": home_cwd,
                    "app": None}
    else:
        raise LookupError("nothing to run")
    docs = [conv(a) for a in docs]
    exe = aumid_exe_path(app["aumid"], cfg.username)
    if docs and exe:
        tgt = exe   # classic Win32 app: pass documents directly on its command line
    else:
        tgt = "shell:AppsFolder\\" + app["aumid"]
    return {"target": tgt, "args": win_cmdline(docs), "cwd": home_cwd, "app": app["slug"]}


def cmd_run(a) -> int:
    from . import session
    cfg = _cfg()
    try:
        req = build_launch(cfg, _store(), a.app, a.target, a.args)
    except (LookupError, ValueError) as e:
        return die(str(e), 2)
    try:
        _ensure_session()
        r = session.request({"cmd": "launch", **req}, timeout=30)
    except Exception as e:  # noqa: BLE001 - user-facing
        return die(f"could not start {a.app or a.target}: {e}")
    if not r.get("ok"):
        return die(f"launch failed: {r.get('error')}")
    return 0


# ----------------------------------------------------------------------------
# apps
# ----------------------------------------------------------------------------
def _menu_paths(a):
    from .apps import MenuPaths
    if getattr(a, "dest", None):
        return MenuPaths.under(Path(a.dest), Path(a.dest) / "config")
    return MenuPaths.default()


def cmd_apps_sync(a) -> int:
    from . import apps, session
    cfg = _cfg()
    try:
        if a.from_json:
            discovered = json.loads(Path(a.from_json).read_text())
            discovered = discovered.get("apps", discovered) if isinstance(discovered, dict) else discovered
        else:
            _ensure_session()
            print("winlink: reading the Windows app list (can take a minute) ...", file=sys.stderr)
            with _agent(cfg, timeout=300) as ag:
                discovered = ag.apps()
    except Exception as e:  # noqa: BLE001
        return die(f"apps sync: {e}")
    store, paths = _store(a), _menu_paths(a)
    rep = apps.sync(discovered, store, paths, session.winlink_executable(),
                    include=session.opt(cfg, "apps_include", ""),
                    exclude=session.opt(cfg, "apps_exclude", ""),
                    only=a.only or (), prune=not a.only)
    if not a.dest and not a.no_refresh:
        apps.refresh_desktop_caches(paths)
    print(f"winlink: {rep.summary()} -> {paths.applications}")
    for n in rep.added:
        print(f"  + {n}")
    for n in rep.removed:
        print(f"  - {n}")
    return 0


def cmd_apps_list(a) -> int:
    store = _store(a)
    rows = sorted(store.apps.values(), key=lambda x: x["name"].lower())
    if a.json:
        print(json.dumps({"apps": rows, "hidden": store.data.get("hidden", [])}, indent=1))
        return 0
    if not rows:
        print("no apps synced yet - run `winlink apps sync`")
    w = max([len(r["slug"]) for r in rows] + [4])
    for r in rows:
        print(f"{r['slug']:<{w}}  {r['name']}" + (f"   [{r['aumid']}]" if a.verbose else ""))
    hidden = store.data.get("hidden", [])
    if hidden:
        print(f"\n{len(hidden)} hidden (winlink apps unhide <aumid>): " + ", ".join(hidden[:5])
              + (" ..." if len(hidden) > 5 else ""))
    return 0


def cmd_apps_remove(a) -> int:
    from . import apps
    store, paths = _store(a), _menu_paths(a)
    rc = 0
    for q in a.app:
        app = apps.remove_app(store, paths, q)
        if app:
            print(f"removed {app['name']} ({app['slug']}); it stays hidden on future syncs")
        else:
            rc = die(f"no such app: {q}", 2)
    if not a.dest:
        apps.refresh_desktop_caches(paths)
    return rc


def cmd_apps_unhide(a) -> int:
    store = _store()
    if store.unhide(a.app):
        store.save()
        print("unhidden; run `winlink apps sync` to recreate its menu entry")
        return 0
    return die(f"{a.app} is not hidden", 2)


def cmd_apps_clean(a) -> int:
    from . import apps
    store, paths = _store(a), _menu_paths(a)
    n = apps.clean_all(store, paths)
    if not a.dest:
        apps.refresh_desktop_caches(paths)
    print(f"removed {n} winlink menu files")
    return 0


# ----------------------------------------------------------------------------
# windows
# ----------------------------------------------------------------------------
def _rect(r) -> str:
    return "-" if not r else f"{r[0]},{r[1]} {r[2]}x{r[3]}"


def cmd_windows(a) -> int:
    from . import session
    try:
        snap = session.request({"cmd": "windows"})
    except session.DaemonUnavailable as e:
        return die(str(e))
    if a.json:
        print(json.dumps(snap, indent=1, default=str))
        return 0
    links = snap.get("links") or []
    if snap.get("state") != "running":
        print(f"session state: {snap.get('state')}")
    if not links:
        print("no Windows windows")
    if a.diff:
        cal = snap.get("calibration", {})
        print(f"calibration: rect={cal.get('rect_mode')} scale={cal.get('scale')} "
              f"offset=({cal.get('dx')},{cal.get('dy')}) tol={cal.get('tolerance')}  "
              f"X screen={cal.get('x_screen')} workarea={cal.get('workarea')} "
              f"scale-desktop={cal.get('scale_desktop')}%  policy={snap.get('policy')}")
        for l in links:
            print(f"\n{l['hwnd']:#010x} <-> {('%#x' % l['xid']) if l.get('xid') else '(none)'}  "
                  f"{l['title'][:60]!r}  app={l.get('app') or '-'}")
            print(f"   windows rect  {_rect(l['win_rect']):<24} state={l['win_state']}")
            print(f"   windows frame {_rect(l['frame_rect']):<24}")
            print(f"   x raw         {_rect(l.get('x_rect')):<24} state={l.get('x_state')}")
            xr, wr = l.get("x_rect_win"), l["win_rect"]
            delta = "-" if not xr else " ".join(f"{k}{xr[i] - wr[i]:+d}" for i, k in enumerate("xywh"))
            print(f"   x->windows    {_rect(xr):<24} delta {delta}   issues={','.join(l['issues']) or 'none'}")
        for xid in snap.get("unlinked_x") or []:
            print(f"\nunlinked X window {xid:#x}")
        for xid in snap.get("ghosts") or []:
            print(f"ghost X window {xid:#x} (HWND gone)")
        return 0
    print(f"{'HWND':<10} {'XID':<10} {'STATE':<9} {'APP':<28} {'ISSUES':<16} TITLE")
    for l in links:
        print(f"{l['hwnd']:#010x} {('%#x' % l['xid']) if l.get('xid') else '-':<10} "
              f"{l['win_state']:<9} {(l.get('app') or '-')[:28]:<28} "
              f"{','.join(l['issues']) or 'ok':<16} {l['title'][:60]}")
    return 0


# ----------------------------------------------------------------------------
# session / daemon / desktop
# ----------------------------------------------------------------------------
def cmd_session(a) -> int:
    from . import session
    if a.action == "start":
        try:
            st = _ensure_session()
        except Exception as e:  # noqa: BLE001
            return die(str(e))
        print(f"session running (agent {st.get('agent', {}).get('version', '?')})")
        return 0
    if a.action == "stop":
        if not session.daemon_running():
            print("no session")
        else:
            r = session.request({"cmd": "stop-session", "force": a.force, "logoff": a.force}, timeout=60)
            if not r.get("ok"):
                return die(f"{r.get('error')}; use --force to log off (closes those apps)")
            print("session ended")
        if a.vm:
            from . import vm
            vm.stop()
            print("VM stopped")
        return 0
    # status
    try:
        st = session.request({"cmd": "status"})
    except session.DaemonUnavailable:
        print("daemon: not running")
        return 0
    if a.json:
        print(json.dumps(st, indent=1))
        return 0
    print(f"daemon pid {st.get('daemon_pid')}  state {st.get('state')}  wanted {st.get('wanted')}"
          f"  windows {st.get('windows')}")
    if st.get("rdp_pid"):
        print(f"xfreerdp pid {st['rdp_pid']}  scale {st.get('scale')}%")
    if st.get("agent"):
        ag = st["agent"]
        print(f"agent {ag.get('version')} pid {ag.get('pid')} session {ag.get('session')} "
              f"user {ag.get('user')} remote {ag.get('remote')}")
    if st.get("error"):
        print(f"last error: {st['error']}")
    return 0


def cmd_daemon(a) -> int:
    from . import session
    if a.stop:
        if session.stop_daemon():
            print("daemon stopped (RDP disconnected; Windows apps keep running in the VM)")
        else:
            print("daemon not running")
        return 0
    if a.foreground:
        return session.run_daemon()
    if session.spawn_daemon():
        print("daemon running")
        return 0
    return die("daemon failed to start; see ~/.local/share/winlink/daemon.log")


def _wait_session_gone(cfg, timeout: float = 60.0):
    """Wait until the agent of the old session stops answering (logoff finished)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with _agent(cfg, timeout=2) as ag:
                ag.ping()
        except Exception:  # noqa: BLE001 - gone
            return
        time.sleep(1)


def cmd_desktop(a) -> int:
    from . import session, vm
    from .x11 import X11, X11Error
    cfg = _cfg()
    if session.desktop_active():
        return die("a full desktop session is already open")
    # Any existing Windows session (RemoteApp, possibly disconnected) must be signed out:
    # the desktop connection would otherwise take it over in an unusable mixed mode.
    from .linker import WinWin, presentable
    n, reachable = 0, False
    try:
        with _agent(cfg, timeout=5) as ag:
            info = ag.ping()
            wins = [WinWin.from_dict(d) for d in ag.list_windows().get("windows") or []]
        reachable = True
        n = sum(1 for w in wins if presentable(w, int(info.get("pid") or 0)))
    except Exception:  # noqa: BLE001 - no session running
        pass
    if n and not a.yes and not confirm(
            f"{n} Windows app window(s) are open. The full desktop needs a fresh Windows "
            f"session, so they will be closed (sign-out). Continue?"):
        return die("cancelled", 1)
    if session.daemon_running():
        r = session.request({"cmd": "suspend", "force": True, "logoff": True}, timeout=60)
        if not r.get("ok"):
            return die(f"could not end the app session: {r.get('error')}")
    elif reachable:
        with _agent(cfg, timeout=10) as ag:
            ag.logoff()
    if reachable:
        _wait_session_gone(cfg)
    print("winlink: the app session is ended; opening the full Windows desktop. Closing its "
          "window signs out of that desktop session (save your work there first); afterwards "
          "Windows apps open as Linux windows again.", file=sys.stderr)
    marker = session.desktop_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{os.getpid()}\n")
    try:
        if not vm.is_running():
            print("winlink: starting the VM ...", file=sys.stderr)
            vm.start(wait=True, timeout=300)
        vm.wait_rdp(120)
        try:
            with X11() as x:
                screen = x.screen_size()
        except X11Error:
            screen = None
        args = session.build_rdp_args(cfg, "desktop", session.resolve_scale(cfg), screen=screen)
        from .config import STATE_DIR
        with open(STATE_DIR / "xfreerdp-desktop.log", "ab") as fh:
            from .rdpwatch import wait_or_kill_hung
            limit = float(session.opt(cfg, "rdp_hang_seconds", 5) or 0)
            for _attempt in range(5):
                hung = []
                p = session.spawn_xfreerdp(args, log_fh=fh, binary=session.resolve_rdp_binary(cfg))
                rc = wait_or_kill_hung(p, int(cfg.rdp_port), limit,
                                       on_hang=lambda t, n: hung.append((t, n)))
                if not hung:
                    break
                # The desktop session is still signed in with the user's work: reconnect to it
                # instead of signing it out.
                print(f"winlink: the desktop window stopped responding ({hung[0][1]} bytes unread "
                      f"for {hung[0][0]:.0f}s); reopening it ...", file=sys.stderr)
        # A RemoteApp connection that reattaches to a full-desktop session cannot present
        # windows, so sign the desktop session out once its window is closed.
        print("winlink: signing out of the Windows desktop session ...", file=sys.stderr)
        try:
            with _agent(cfg, timeout=10) as ag:
                ag.logoff()
            _wait_session_gone(cfg)
        except Exception as e:  # noqa: BLE001
            print(f"winlink: could not sign out ({e}); run `winlink session stop --force`",
                  file=sys.stderr)
    finally:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        if session.daemon_running():
            session.request({"cmd": "resume"})
    return 0 if rc in (0, 1, 2, 11, 12) else rc


# ----------------------------------------------------------------------------
# agent helpers
# ----------------------------------------------------------------------------
def cmd_agent_update(a) -> int:
    from .config import REPO_DIR
    cfg = _cfg()
    build = Path(REPO_DIR) / "guest" / "build"
    exe = Path(a.exe) if a.exe else build / "winlink-agent.exe"
    extras = [Path(p) for p in a.put] if a.put else [p for p in (build / "apps.ps1",) if p.exists()]
    if not exe.exists():
        return die(f"{exe} not found (build the guest agent first)")
    try:
        with _agent(cfg, timeout=60) as ag:
            old = ag.ping()
            before = old.get("version")
            for f in extras:
                ag.put(f.name, f.read_bytes())
                print(f"put {f.name}")
            ag.selfupdate(exe.read_bytes())
            print(f"selfupdate sent (was {before}); waiting for the agent to come back ...")
            end, info = time.monotonic() + 60, None
            while time.monotonic() < end:       # the old process may still answer for a moment
                ag.close()
                info = ag.wait_ready(max(1.0, end - time.monotonic()))
                if not info or info.get("pid") != old.get("pid"):
                    break
                info = None
                time.sleep(0.5)
    except Exception as e:  # noqa: BLE001
        return die(f"agent-update: {e}")
    if not info:
        return die("agent did not come back after selfupdate")
    print(f"agent {info.get('version')} pid {info.get('pid')} running")
    return 0


def cmd_exec(a) -> int:
    cfg = _cfg()
    from .apps import win_cmdline
    line = a.cmd[0] if len(a.cmd) == 1 else win_cmdline(a.cmd)
    try:
        with _agent(cfg) as ag:
            r = ag.exec(line, timeout=a.timeout)
    except Exception as e:  # noqa: BLE001
        return die(f"exec: {e}")
    out = r.get("output") or ""
    sys.stdout.write(out if out.endswith("\n") or not out else out + "\n")
    return int(r.get("code") or 0) & 0xFF


# ----------------------------------------------------------------------------
# audio / notifications
# ----------------------------------------------------------------------------
def cmd_audio(a) -> int:
    from . import audio
    from .apps import AppIndex
    from .config import STATE_DIR
    cfg = _cfg()
    store, apps = audio.AudioStore(STATE_DIR), _store()
    groups = {}
    ag = None
    try:
        ag = _agent(cfg, timeout=5)
        groups = audio.group_sessions(ag.audio_sessions(), AppIndex(apps, cfg.username), apps.apps)
    except Exception as e:  # noqa: BLE001 - no session: the stored state can still be shown/changed
        if a.action != "list":
            print(f"winlink: Windows is not reachable ({e}); the change applies when it is", file=sys.stderr)
        ag = None
        groups = audio.group_sessions([])
    try:
        if a.action == "list":
            keys = sorted(set(groups) | set(store.streams), key=lambda k: (k != audio.SYSTEM_KEY, k))
            rows = []
            for k in keys:
                g, st = groups.get(k), store.get(k)
                rows.append({"key": k, "name": g.name if g else store.streams[k].get("name") or k,
                             "playing": bool(g and g.active), "open": g is not None,
                             "muted": st[0] if st else (g.muted if g else False),
                             "volume": st[1] if st else (g.volume if g else 100)})
            if a.json:
                print(json.dumps(rows, indent=1))
                return 0
            if not rows:
                print("no Windows audio sessions (nothing has played sound yet)")
            for r in rows:
                state = "playing" if r["playing"] else "open" if r["open"] else "-"
                print(f"{r['key']:<34} {state:<8} {'muted' if r['muted'] else 'on':<6} "
                      f"{r['volume']:>3}%  {r['name']}")
            return 0
        if not a.name:
            return die(f"audio {a.action} needs a name (see `winlink audio list`)", 2)
        key = a.name if a.name in groups else store.resolve(a.name)
        if key is None:
            q = a.name.lower()
            hits = [k for k, g in groups.items() if q in k.lower() or q in g.name.lower()]
            key = hits[0] if len(hits) == 1 else None
        if key is None:
            return die(f"no audio stream matches {a.name!r} (see `winlink audio list`)", 2)
        g = groups.get(key)
        cur = store.get(key) or ((g.muted, g.volume) if g else (False, 100))
        if a.action == "volume":
            if a.value is None or not 0 <= a.value <= 100:
                return die("audio volume needs a percentage from 0 to 100", 2)
            want = (cur[0], int(a.value))
        else:
            want = (a.action == "mute", cur[1])
        store.set(key, want, g.name if g else "")
        if ag is not None and g:
            for pid in g.pids:
                ag.audio_set(pid, want[0], want[1])
        print(f"{key}: {'muted' if want[0] else 'on'} {want[1]}%")
        return 0
    finally:
        if ag is not None:
            ag.close()


def cmd_notifications(a) -> int:
    from . import notify
    from .config import STATE_DIR
    cfg = _cfg()
    store, apps = notify.BlockStore(STATE_DIR), _store().apps
    if a.action == "menu":          # started by the daemon on a right click on a banner
        try:
            x, y = (int(v) for v in (a.at or "0,0").split(","))
            with _agent(cfg, timeout=15) as ag:
                print(notify.run_menu(ag, store, apps, x, y))
        except Exception as e:  # noqa: BLE001
            return die(f"notifications: {e}")
        return 0
    senders, ag = [], None
    try:
        ag = _agent(cfg, timeout=5)
        senders = notify.sender_names(ag.toasts(), apps)
    except Exception as e:  # noqa: BLE001
        ag = None
        if a.action != "list":
            print(f"winlink: Windows is not reachable ({e})", file=sys.stderr)
    try:
        if a.action == "list":
            known = {s["aumid"].lower() for s in senders}
            rows = [{**s, "blocked": store.is_blocked(s["aumid"])} for s in senders]
            for r in rows:      # switched off in Windows' own settings, not by us
                if not r["enabled"] and not r["blocked"]:
                    r["name"] += " (off in Windows)"
            rows += [{"aumid": k, "name": v, "enabled": False, "last": 0, "blocked": True}
                     for k, v in store.blocked.items() if k.lower() not in known]
            if a.json:
                print(json.dumps(rows, indent=1))
                return 0
            if not rows:
                print("no notification senders yet")
            for r in rows:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last"] / 1000)) if r["last"] else "-"
                print(f"{'blocked' if r['blocked'] else 'allowed':<8} {when:<17} {r['name']}   [{r['aumid']}]")
            return 0
        if not a.name:
            return die(f"notifications {a.action} needs a sender (see `winlink notifications list`)", 2)
        s = notify.find_sender(senders, a.name, store)
        if s is None:
            return die(f"no single notification sender matches {a.name!r} "
                       f"(see `winlink notifications list`)", 2)
        if a.action == "block":
            notify.block(ag, store, s["aumid"], s["name"])
            print(f"blocked {s['name']} [{s['aumid']}]")
        else:
            if not store.unblock(s["aumid"]):
                return die(f"{s['name']} is not blocked", 2)
            print(f"allowed {s['name']} [{s['aumid']}]")
        return 0
    except Exception as e:  # noqa: BLE001
        return die(f"notifications: {e}")
    finally:
        if ag is not None:
            ag.close()


# ----------------------------------------------------------------------------
# doctor
# ----------------------------------------------------------------------------
def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _agent_source_version() -> str:
    from .config import REPO_DIR
    try:
        src = (Path(REPO_DIR) / "guest/agent/agent.c").read_text(errors="replace")
        return src.split('#define AGENT_VERSION "', 1)[1].split('"', 1)[0]
    except (OSError, IndexError):
        return ""


FREERDP_BUILD_SCRIPT = Path("host") / "freerdp" / "build.sh"


def cmd_build_freerdp(a) -> int:
    """Build the patched xfreerdp (host/freerdp/build.sh); its output goes straight to the terminal."""
    from . import config
    script = config.REPO_DIR / FREERDP_BUILD_SCRIPT
    if not script.is_file():
        return die(f"{script} not found; build-freerdp needs the winlink source tree")
    argv = ["bash", str(script)]
    if a.prefix:
        argv += ["--prefix", a.prefix]
    try:
        rc = subprocess.run(argv).returncode
    except OSError as e:
        return die(f"cannot run {script}: {e}")
    if rc != 0:
        print(f"winlink: building FreeRDP failed (exit code {rc}); the xfreerdp in use is unchanged",
              file=sys.stderr)
        return rc
    if a.prefix:
        exe = Path(a.prefix).expanduser() / "bin" / "xfreerdp"
        print(f"Built {exe}. To use it, set rdp_binary = \"{exe}\" in {config.CONFIG_PATH}.")
    else:
        print("winlink uses the patched xfreerdp from the next connect on.")
    print("A running session keeps its client until it reconnects: `winlink daemon --stop && winlink session start`"
          " (the Windows apps keep running).")
    return 0


def cmd_doctor(a) -> int:
    results = []

    def check(name, ok, detail="", level="FAIL"):
        results.append((name, "ok" if ok else level, detail))

    check("/dev/kvm", os.access("/dev/kvm", os.R_OK | os.W_OK), "read/write access")
    try:
        cfg = _cfg()
        check("config", True, f"user={cfg.username} rdp_port={cfg.rdp_port} agent_port={cfg.agent_port}"
              f" installed={getattr(cfg, 'installed', '?')}")
    except Exception as e:  # noqa: BLE001
        check("config", False, str(e))
        cfg = None
    qemu = getattr(cfg, "qemu", "qemu-system-x86_64") if cfg else "qemu-system-x86_64"
    check("qemu", bool(shutil.which(qemu)), shutil.which(qemu) or f"{qemu} not in PATH")
    from . import session as _session
    rdp_bin = _session.resolve_rdp_binary(cfg)
    xf = shutil.which(rdp_bin)
    ver = ""
    if xf:
        try:
            ver = subprocess.run([xf, "--version"], capture_output=True, text=True).stdout.strip().splitlines()
        except OSError as e:
            ver = [str(e)]
        ver = ver[0] if ver else ""
    if _session.is_built_rdp_binary(rdp_bin):
        origin = "patched build from `winlink build-freerdp`"
    elif str(_session.opt(cfg, "rdp_binary", "") or "").strip():
        origin = "rdp_binary from the config"
    else:
        origin = "from PATH; `winlink build-freerdp` builds a patched one"
    check("xfreerdp", bool(xf) and "version 3." in ver,
          f"{xf}: {ver} ({origin})" if xf else f"{rdp_bin} (FreeRDP 3) not found")
    disp = os.environ.get("DISPLAY")
    try:
        from .x11 import X11, display_scale_percent
        with X11() as x:
            sw, sh = x.screen_size()
            pct = display_scale_percent(x)
        check("X11 display", True, f"DISPLAY={disp} {sw}x{sh}, scale {pct}%"
              + (" (XWayland)" if os.environ.get("WAYLAND_DISPLAY") else ""))
    except Exception as e:  # noqa: BLE001
        check("X11 display", False, str(e))
    try:
        from . import vm
        st = vm.status()
        running = vm.is_running()
        check("VM", running, json.dumps(st, default=str)[:200] if st else "", level="warn")
    except Exception as e:  # noqa: BLE001
        check("VM", False, f"vm module: {e}")
        running = False
    if cfg:
        try:
            from .vm import rdp_probe  # real X.224 handshake (slirp accepts any TCP connect)
            rdp = rdp_probe(cfg.rdp_port, timeout=3)
        except ImportError:
            rdp = _port_open(cfg.rdp_port)
        check("RDP server", rdp, f"127.0.0.1:{cfg.rdp_port}", level="warn" if not running else "FAIL")
        try:
            with _agent(cfg, timeout=3) as ag:
                p = ag.ping()
            check("agent", True, f"version {p.get('version')} session {p.get('session')} "
                  f"user {p.get('user')} remote {p.get('remote')}")
            built = _agent_source_version()
            if built and p.get("version") != built:
                check("agent version", False, f"guest runs {p.get('version')}, the repo has {built}: "
                      f"`make -C guest/agent && winlink agent-update`", level="warn")
            if "time" in p:
                off = p["time"] / 1000.0 - time.time()
                check("guest clock", abs(off) < float(getattr(cfg, "clock_tolerance", 5.0)),
                      f"{off:+.1f}s against the host (the daemon corrects it)", level="warn")
        except Exception as e:  # noqa: BLE001
            check("agent", False, f"{e} (the agent runs inside the RemoteApp session: "
                  f"`winlink session start`)", level="warn")
    from . import session
    try:
        st = session.request({"cmd": "status"}, timeout=3)
        check("daemon", True, f"state {st.get('state')} windows {st.get('windows')}"
              + (f" error: {st.get('error')}" if st.get("error") else ""))
        snap = session.request({"cmd": "windows"}, timeout=3)
        links = snap.get("links") or []
        bad = [l for l in links if l.get("issues")]
        check("link table", not bad and not snap.get("ghosts"),
              f"{len(links)} linked, {len(bad)} with issues, {len(snap.get('ghosts') or [])} ghosts, "
              f"{len(snap.get('unlinked_x') or [])} unlinked X windows", level="warn")
    except session.DaemonUnavailable:
        check("daemon", False, "not running (started on demand)", level="info")
    if cfg and getattr(cfg, "sleep_pause", True):
        from .power import SleepWatcher
        check("host sleep hook", SleepWatcher.available(),
              "gdbus + systemd-inhibit (the daemon pauses the VM while the host sleeps)"
              if SleepWatcher.available() else "gdbus (glib2) or systemd-inhibit not found", level="warn")
    if cfg and session.opt(cfg, "audio_per_app", True) and session.opt(cfg, "rdp_sound", True):
        from .audio import PulseStreams
        check("per-app volume", PulseStreams.available(),
              "pactl + libpulse (one volume control per Windows app in the KDE mixer and task manager)"
              if PulseStreams.available() else "pactl or libpulse not found", level="warn")
    if cfg and session.opt(cfg, "notifications", True):
        try:
            import tkinter  # noqa: F401
            menu = "tkinter (right click on a Windows notification opens the block menu)"
        except ImportError:
            menu = "" if not shutil.which("kdialog") else "kdialog (python3-tkinter gives a real context menu)"
        check("notification menu", bool(menu), menu or "neither python3-tkinter nor kdialog found",
              level="warn")
    from .config import REPO_DIR
    exe = Path(REPO_DIR) / "guest/build/winlink-agent.exe"
    check("guest agent build", exe.exists(), str(exe), level="warn")
    from .apps import MenuPaths
    mp = MenuPaths.default()
    n = len(list(mp.applications.glob("winlink-*.desktop"))) if mp.applications.is_dir() else 0
    check("menu entries", n > 0, f"{n} winlink desktop files", level="warn")
    w = max(len(r[0]) for r in results)
    for name, status, detail in results:
        print(f"[{status:>4}] {name:<{w}}  {detail}")
    return 1 if any(s == "FAIL" for _, s, _ in results) else 0


# ----------------------------------------------------------------------------
# parser
# ----------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="winlink", description="Run Windows apps from the winlink VM "
                                "as native Linux windows.")
    p.add_argument("--version", action="version", version=f"winlink {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    r = sub.add_parser("run", help="start a Windows app / file / program in the session")
    r.add_argument("--app", help="app id (slug, AUMID or unique name) from `winlink apps list`")
    r.add_argument("target", nargs="?", help="app id, Windows path, or Linux path (under $HOME)")
    r.add_argument("args", nargs=argparse.REMAINDER, help="arguments / documents (Linux paths are translated)")
    r.set_defaults(func=cmd_run)

    ap = sub.add_parser("apps", help="Windows apps in the Linux start menu")
    asub = ap.add_subparsers(dest="apps_cmd", required=True)
    s = asub.add_parser("sync", help="(re)create menu entries from the apps installed in Windows")
    s.add_argument("--only", action="append", help="only sync apps matching this glob (name/aumid)")
    s.add_argument("--dest", help="write into this directory instead of ~/.local/share (testing)")
    s.add_argument("--from-json", help="use an `apps` reply saved to a file instead of asking the agent")
    s.add_argument("--no-refresh", action="store_true", help="skip kbuildsycoca6/update-desktop-database")
    s.set_defaults(func=cmd_apps_sync)
    s = asub.add_parser("list", help="list synced apps")
    s.add_argument("--json", action="store_true")
    s.add_argument("--dest")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(func=cmd_apps_list)
    s = asub.add_parser("remove", help="remove and hide app(s) from the menu")
    s.add_argument("app", nargs="+")
    s.add_argument("--dest")
    s.set_defaults(func=cmd_apps_remove)
    s = asub.add_parser("unhide", help="allow a removed app to be synced again")
    s.add_argument("app")
    s.set_defaults(func=cmd_apps_unhide)
    s = asub.add_parser("clean", help="delete every winlink menu entry")
    s.add_argument("--dest")
    s.set_defaults(func=cmd_apps_clean)

    w = sub.add_parser("windows", help="show the Windows <-> Linux window link table")
    g = w.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--diff", action="store_true", help="geometry/state of both sides (calibration)")
    w.set_defaults(func=cmd_windows)

    d = sub.add_parser("desktop", help="open the full Windows desktop (ends the app session)")
    d.add_argument("-y", "--yes", action="store_true", help="don't ask before closing open apps")
    d.set_defaults(func=cmd_desktop)

    ss = sub.add_parser("session", help="start/stop/inspect the RemoteApp session")
    ss.add_argument("action", choices=["start", "stop", "status"])
    ss.add_argument("--force", action="store_true", help="stop: log off even if apps are open")
    ss.add_argument("--vm", action="store_true", help="stop: also shut down the VM")
    ss.add_argument("--json", action="store_true")
    ss.set_defaults(func=cmd_session)

    dm = sub.add_parser("daemon", help="run/start/stop the background session daemon")
    dm.add_argument("--foreground", action="store_true", help="run in this process")
    dm.add_argument("--stop", action="store_true", help="stop the daemon (disconnects RDP)")
    dm.set_defaults(func=cmd_daemon)

    au = sub.add_parser("agent-update", help="push guest/build/winlink-agent.exe (+apps.ps1) to the guest")
    au.add_argument("--exe")
    au.add_argument("--put", action="append", help="extra file(s) to put into the agent dir")
    au.set_defaults(func=cmd_agent_update)

    ex = sub.add_parser("exec", help="run a command line in the guest (diagnostics)")
    ex.add_argument("--timeout", type=float, default=120)
    ex.add_argument("cmd", nargs=argparse.REMAINDER)
    ex.set_defaults(func=cmd_exec)

    au = sub.add_parser("audio", help="volume control per Windows app and for the Windows system sounds")
    au.add_argument("action", nargs="?", default="list", choices=["list", "mute", "unmute", "volume"])
    au.add_argument("name", nargs="?", help="'system', an app id or part of a name from `audio list`")
    au.add_argument("value", nargs="?", type=int, help="volume: percent")
    au.add_argument("--json", action="store_true")
    au.set_defaults(func=cmd_audio)

    nt = sub.add_parser("notifications", help="list, block or allow the senders of Windows notifications")
    nt.add_argument("action", nargs="?", default="list", choices=["list", "block", "unblock", "menu"])
    nt.add_argument("name", nargs="?", help="sender id or part of its name from `notifications list`")
    nt.add_argument("--at", help=argparse.SUPPRESS)
    nt.add_argument("--json", action="store_true")
    nt.set_defaults(func=cmd_notifications)

    bf = sub.add_parser("build-freerdp",
                        help="build a patched xfreerdp (fixes fixed-size dialogs shrinking when moved)")
    bf.add_argument("--prefix", help="install directory (default: ~/.local/share/winlink/freerdp)")
    bf.set_defaults(func=cmd_build_freerdp)

    dc = sub.add_parser("doctor", help="check the host, VM, session and link table")
    dc.set_defaults(func=cmd_doctor)

    try:
        from . import vmcli
    except ImportError as e:
        vmcli = None
        _vmcli_error = str(e)
    if vmcli is not None:
        vmcli.add_commands(sub)
    else:
        v = sub.add_parser("vm", help="(VM layer unavailable)")
        v.set_defaults(func=lambda a: die(f"VM commands unavailable: {_vmcli_error}"))
    return p


def main(argv: list[str] | None = None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    if not getattr(a, "func", None):
        p.print_help()
        return 2
    if a.command == "exec" and not a.cmd:
        p.error("exec needs a command line")
    try:
        return int(a.func(a) or 0)
    except KeyboardInterrupt:
        return 130
