"""CLI commands for the VM layer: `setup` and `vm start|stop|pause|resume|status|kill|screenshot|console`."""

from __future__ import annotations

import argparse
import json
import sys
import time

from . import config, install, vm


def _log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def cmd_setup(args) -> int:
    try:
        return install.run_setup(iso=args.iso, force=args.force, log=_log)
    except KeyboardInterrupt:
        _log("interrupted; the VM keeps running - re-run `setup` to resume")
        return 130
    except Exception as e:  # noqa: BLE001
        _log(f"setup failed: {e}")
        return 1


def cmd_start(args) -> int:
    try:
        vm.start(wait=not args.no_wait, timeout=args.timeout)
    except vm.VMError as e:
        print(e, file=sys.stderr)
        return 1
    print("running" + ("" if args.no_wait else f"; RDP ready on 127.0.0.1:{config.load().rdp_port}"))
    return 0


def cmd_stop(args) -> int:
    vm.stop(timeout=args.timeout, force=args.force)
    print("stopped")
    return 0


def cmd_pause(args) -> int:
    try:
        changed = vm.resume() if args.vm_cmd == "resume" else vm.pause()
    except vm.VMError as e:
        _log(f"error: {e}")
        return 1
    done = "resumed" if args.vm_cmd == "resume" else "paused"
    _log(done if changed else f"nothing to do (VM is {'not running' if not vm.is_running() else 'already ' + done})")
    return 0


def cmd_kill(args) -> int:
    vm.kill()
    print("killed")
    return 0


def cmd_status(args) -> int:
    st = vm.status()
    if args.json:
        print(json.dumps(st, indent=2))
    else:
        for k, v in st.items():
            print(f"{k:14} {v}")
    return 0 if st["running"] else 3


def cmd_screenshot(args) -> int:
    try:
        vm.screenshot(args.path)
    except vm.VMError as e:
        print(f"{e} (the final config has no video device; use `vm console` or display=\"vga\")", file=sys.stderr)
        return 1
    print(args.path)
    return 0


def cmd_console(args) -> int:
    """Run the VM in the foreground with a GTK window (debugging / recovery). VM must be stopped."""
    if vm.is_running():
        print("VM is running; stop it first (`vm stop`) - the console runs it in the foreground", file=sys.stderr)
        return 1
    cfg = config.load()
    rc = vm.launch(cfg, vm.LaunchOptions(display=args.display, daemonize=False))
    return int(rc or 0)


def cmd_job(a) -> int:
    from . import guest
    from .agentclient import AgentClient
    cfg = config.load()
    script = sys.stdin.read() if a.script == "-" else open(a.script, encoding="utf-8").read()
    with AgentClient.from_config(cfg, timeout=60) as ag:
        sys.stdout.write(guest.run_job(ag, cfg, script, a.timeout))
    return 0


def cmd_push_setup(a) -> int:
    from . import guest
    from .agentclient import AgentClient
    cfg = config.load()
    with AgentClient.from_config(cfg, timeout=60) as ag:
        if a.bootstrap:
            guest.bootstrap(ag, cfg)
            print("setup.ps1 + update.key copied; they take effect at the next boot (`winlink vm stop` / `start`)")
        else:
            guest.push_setup(ag, cfg)
            print("signed setup.ps1 staged and the SYSTEM job task triggered")
    return 0


def add_commands(subparsers) -> None:
    p = subparsers.add_parser("setup", help="create and install the Windows VM (resumable)")
    p.add_argument("--iso", help="Windows 11 ISO (default from config)")
    p.add_argument("--force", action="store_true", help="wipe the disk and reinstall from scratch")
    p.set_defaults(func=cmd_setup)

    pv = subparsers.add_parser("vm", help="control the Windows VM")
    sub = pv.add_subparsers(dest="vm_cmd", required=True)
    s = sub.add_parser("start", help="start the VM (waits for RDP)")
    s.add_argument("--no-wait", action="store_true")
    s.add_argument("--timeout", type=float, default=300)
    s.set_defaults(func=cmd_start)
    s = sub.add_parser("stop", help="ACPI shutdown (escalates to quit)")
    s.add_argument("--timeout", type=float, default=90)
    s.add_argument("--force", action="store_true", help="QMP quit immediately")
    s.set_defaults(func=cmd_stop)
    s = sub.add_parser("pause", help="freeze the guest in place (as done while the host sleeps)")
    s.set_defaults(func=cmd_pause)
    s = sub.add_parser("resume", help="continue a paused guest")
    s.set_defaults(func=cmd_pause)
    s = sub.add_parser("kill", help="SIGKILL QEMU")
    s.set_defaults(func=cmd_kill)
    s = sub.add_parser("status", help="show VM status")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)
    s = sub.add_parser("screenshot", help="QMP screendump to PNG (needs a video device)")
    s.add_argument("path", nargs="?", default="winlink-screen.png")
    s.set_defaults(func=cmd_screenshot)
    s = sub.add_parser("console", help="run the stopped VM in the foreground with a GTK window")
    s.add_argument("--display", default="gtk", choices=["gtk", "sdl"])
    s.set_defaults(func=cmd_console)
    s = sub.add_parser("job", help="run a PowerShell script as SYSTEM in the guest (signed job)")
    s.add_argument("script", help="script file, or - for stdin")
    s.add_argument("--timeout", type=float, default=300)
    s.set_defaults(func=cmd_job)
    s = sub.add_parser("push-setup", help="deploy guest/unattend/setup.ps1 to the installed guest")
    s.add_argument("--bootstrap", action="store_true",
                   help="unsigned first deployment (installs made before signed updates existed)")
    s.set_defaults(func=cmd_push_setup)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="winlink-vm", description="winlink VM layer")
    sp = ap.add_subparsers(dest="cmd", required=True)
    add_commands(sp)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
