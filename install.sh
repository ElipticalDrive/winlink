#!/bin/sh
# winlink installer / updater / uninstaller (POSIX sh, any distro, no package manager, no root).
#   ./install.sh [ACTION] [--prefix DIR] [--copy] [--systemd] [--check] [--dry-run] [--purge]
# ACTION is install, update, uninstall or reinstall; with none given and a terminal on stdin
# you get a numbered menu (without a terminal, usage is printed and the exit status is 2).
# Installs `winlink` to PREFIX/bin (default ~/.local). Default is a symlink to this
# checkout; --copy copies host/, guest/ and the launcher to PREFIX/share/winlink instead.
# winlink's host side is pure Python standard library, so there is nothing to pip-install;
# the installer probes for the runtime dependencies and lists any that are missing.
# The prefix and mode are recorded in ~/.config/winlink/install.manifest; update, uninstall
# and reinstall reuse them (an explicit --prefix/--copy/--systemd overrides).
# --check only probes dependencies. Idempotent. The VM disk/config are kept by uninstall
# unless --purge is given.
set -eu
REPO=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
CONF="${XDG_CONFIG_HOME:-$HOME/.config}/winlink"
MANIFEST="$CONF/install.manifest"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/winlink.service"
STATE="${XDG_DATA_HOME:-$HOME/.local/share}/winlink"
ACTION="" CLI_PREFIX="" CLI_COPY="" CLI_SYSTEMD="" DRY=0 CHECK=0 PURGE=0

usage() {
  cat <<'EOU'
usage: install.sh [ACTION] [OPTIONS]

actions (with none given, an interactive menu is shown):
  install      install winlink (symlink to this checkout, or --copy)
  update       refresh an existing install in place, same prefix/mode, config kept
  uninstall    stop the daemon, remove menu entries, symlink and systemd unit
  reinstall    uninstall, then install again with the recorded prefix/mode

options:
  --prefix DIR   install under DIR (default ~/.local)
  --copy         copy the tree to PREFIX/share/winlink instead of symlinking
  --systemd      install and enable a systemd user unit
  --check        only probe dependencies, change nothing
  --dry-run, -n  print what would be done
  --purge        (uninstall) also delete the VM disk and all state, after confirmation
  -h, --help     this text
EOU
}

while [ $# -gt 0 ]; do
  case "$1" in
    install|update|uninstall|reinstall)
      [ -z "$ACTION" ] || { echo "only one action allowed (got '$ACTION' and '$1')" >&2; exit 2; }
      ACTION=$1 ;;
    --prefix) [ $# -ge 2 ] || { echo "--prefix needs a directory" >&2; exit 2; }; CLI_PREFIX=$2; shift ;;
    --prefix=*) CLI_PREFIX=${1#--prefix=} ;;
    --copy) CLI_COPY=1 ;;
    --systemd) CLI_SYSTEMD=1 ;;
    --check) CHECK=1 ;;
    --purge) PURGE=1 ;;
    --dry-run|-n) DRY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
run() { if [ "$DRY" = 1 ]; then echo "+ $*"; else "$@"; fi; }
have() { command -v "$1" >/dev/null 2>&1; }
warn() { echo "warning: $*" >&2; }

# ---- manifest -----------------------------------------------------------------------
M_PREFIX="" M_COPY=0 M_SYSTEMD=0 HAVE_MANIFEST=0
load_manifest() {
  [ -r "$MANIFEST" ] || return 0
  HAVE_MANIFEST=1
  while IFS='=' read -r k v; do
    case "$k" in prefix) M_PREFIX=$v ;; copy) M_COPY=$v ;; systemd) M_SYSTEMD=$v ;; esac
  done < "$MANIFEST"
  [ -n "$M_PREFIX" ] || HAVE_MANIFEST=0
}

# Effective PREFIX/COPY/SYSTEMD: explicit options win, then (unless fresh) the manifest,
# then the defaults.
resolve() { # $1 = fresh|recorded
  PREFIX="${HOME}/.local" COPY=0 SYSTEMD=0
  if [ "$1" = recorded ] && [ "$HAVE_MANIFEST" = 1 ]; then
    PREFIX=$M_PREFIX COPY=$M_COPY SYSTEMD=$M_SYSTEMD
  fi
  [ -z "$CLI_PREFIX" ] || PREFIX=$CLI_PREFIX
  [ -z "$CLI_COPY" ] || COPY=$CLI_COPY
  [ -z "$CLI_SYSTEMD" ] || SYSTEMD=$CLI_SYSTEMD
  BIN="$PREFIX/bin"
  SHARE="$PREFIX/share/winlink"
}

# ---- dependency probing -------------------------------------------------------------
MISSING=""
need() { MISSING="$MISSING
  - $1"; }

probe_deps() {
  MISSING=""

  PY=""
  for c in python3 python; do
    if have "$c" && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY=$c; break; fi
  done
  [ -n "$PY" ] || need "Python 3.11 or newer ('python3' on PATH)"

  # FreeRDP 3 client: any of these names (winlink looks for the same ones).
  XF=""
  for c in xfreerdp3 xfreerdp sdl-freerdp3 sdl-freerdp; do
    if have "$c" && "$c" --version 2>/dev/null | grep -q 'version 3\.'; then XF=$c; break; fi
  done
  [ -n "$XF" ] || need "FreeRDP 3.x client (one of: xfreerdp3, xfreerdp, sdl-freerdp3, sdl-freerdp)"

  have qemu-system-x86_64 || need "QEMU for x86_64 with KVM ('qemu-system-x86_64')"

  # libX11 (window handling through ctypes)
  if [ -n "$PY" ] && ! "$PY" -c 'import ctypes.util,sys; sys.exit(not (ctypes.util.find_library("X11") or __import__("os").path.exists("/usr/lib64/libX11.so.6")))' 2>/dev/null; then
    need "libX11 shared library (X11 client library, libX11.so.6)"
  fi

  # Optional pieces: warn only.
  have swtpm || warn "swtpm not found (only needed if the 'tpm' option is enabled)"
  if ! have mkfs.vfat && ! have mkfs.fat; then warn "mkfs.vfat (dosfstools) not found (used for the setup media)"; fi
  have notify-send || warn "notify-send not found (Windows notifications will not be shown)"
  have pactl || warn "pactl not found (per-app sound volume control disabled)"
  if [ -n "$PY" ] && ! "$PY" -c 'import tkinter' 2>/dev/null; then
    have kdialog || warn "neither Python tkinter nor kdialog found (no notification block menu)"
  fi
  ovmf=0
  for d in /usr/share/edk2/ovmf /usr/share/edk2-ovmf /usr/share/OVMF /usr/share/edk2/x64 /usr/share/qemu; do
    if [ -r "$d/OVMF_CODE.fd" ] || [ -r "$d/OVMF_CODE.secboot.fd" ]; then ovmf=1; ovmfdir=$d; break; fi
  done
  if [ "$ovmf" = 0 ]; then need "OVMF/edk2 UEFI firmware (OVMF_CODE.fd and OVMF_VARS.fd)"
  elif [ "$ovmfdir" != /usr/share/edk2/ovmf ]; then
    warn "OVMF firmware is in $ovmfdir, but winlink expects /usr/share/edk2/ovmf (host/winlink/vm.py); a symlink (needs root) may be required"
  fi
  if [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then
    warn "/dev/kvm is not accessible (enable virtualization in firmware; add your user to the 'kvm' group)"
  fi

  if [ -n "$MISSING" ]; then
    echo "winlink cannot be fully set up: these dependencies are missing and must be installed" >&2
    echo "with your system's own tools (install.sh does not use a package manager):$MISSING" >&2
  fi
}

# ---- install / update ---------------------------------------------------------------
do_install() {
  if [ "$COPY" = 1 ]; then
    [ "$SHARE" != "$REPO" ] || { echo "refusing to copy onto the source tree" >&2; exit 1; }
    run rm -rf "$SHARE"
    run mkdir -p "$SHARE"
    run cp -R "$REPO/host" "$REPO/guest" "$REPO/winlink" "$SHARE/"
    run find "$SHARE" -name __pycache__ -type d -prune -exec rm -rf {} +
    TARGET="$SHARE/winlink"
  else
    TARGET="$REPO/winlink"
  fi
  run chmod +x "$TARGET"
  run mkdir -p "$BIN"
  run ln -sfn "$TARGET" "$BIN/winlink"
  echo "installed: $BIN/winlink -> $TARGET"
  case ":$PATH:" in *":$BIN:"*) ;; *) echo "note: add $BIN to your PATH" >&2 ;; esac

  # Manifest so update/uninstall/reinstall find everything without being told again.
  if [ "$DRY" = 1 ]; then echo "+ write $MANIFEST"; else
    mkdir -p "$CONF"
    printf 'prefix=%s\ncopy=%s\nsystemd=%s\n' "$PREFIX" "$COPY" "$SYSTEMD" > "$MANIFEST"
  fi

  if [ "$SYSTEMD" = 1 ]; then
    have systemctl || { echo "systemctl not found; skipping --systemd" >&2; SYSTEMD=0; }
  fi
  if [ "$SYSTEMD" = 1 ]; then
    unit="$UNIT_DIR/winlink.service"
    content="[Unit]
  Description=winlink session daemon (Windows apps as Linux windows)
  After=graphical-session.target
  PartOf=graphical-session.target

  [Service]
  Type=simple
  ExecStart=$TARGET daemon --foreground
  Restart=on-failure
  RestartSec=5

  [Install]
  WantedBy=graphical-session.target
  "
    if [ "$DRY" = 1 ]; then echo "+ write $unit"; printf '%s' "$content"; else
      mkdir -p "$UNIT_DIR"; printf '%s' "$content" > "$unit"
      systemctl --user daemon-reload
      systemctl --user enable winlink.service
      echo "systemd user unit installed: $unit (needs DISPLAY in the user manager environment)"
    fi
  fi

  if [ "$ACTION" = update ]; then
    echo "updated (prefix $PREFIX, $([ "$COPY" = 1 ] && echo copy || echo symlink)); config and VM untouched"
    return 0
  fi
  cat <<EOT

next steps:
  winlink setup            # create + install the Windows VM (unattended, ~30 min)
  winlink apps sync        # put the Windows apps into the start menu
  winlink doctor           # check everything
optional: 'winlink build-freerdp' builds a patched xfreerdp (stock 3.32 shrinks fixed-size dialogs moved by Meta+drag or keyboard)
EOT
}

# ---- uninstall ----------------------------------------------------------------------
do_uninstall() { # expects resolve to have run; $1 = purge (0/1)
  BINLINK="$BIN/winlink"
  LAUNCHER="$REPO/winlink"; [ -x "$SHARE/winlink" ] && LAUNCHER="$SHARE/winlink"
  run "$LAUNCHER" daemon --stop || true
  # stop the VM while the launcher still exists (the copy below deletes it)
  if [ "$1" = 1 ]; then run "$LAUNCHER" vm stop || true; fi
  if [ -f "$UNIT" ]; then
    run systemctl --user disable --now winlink.service || true
    run rm -f "$UNIT"
    run systemctl --user daemon-reload || true
  fi
  run "$LAUNCHER" apps clean || true
  if [ -L "$BINLINK" ]; then run rm -f "$BINLINK"; fi
  if [ "$COPY" = 1 ] && [ -d "$SHARE" ] && [ "$SHARE" != "$REPO" ]; then run rm -rf "$SHARE"; fi
  if [ "$1" = 1 ]; then
    printf 'Delete the VM disk and all winlink state in %s and %s? [y/N] ' "$STATE" "$CONF"
    ans=""; read -r ans || true
    case "$ans" in y|Y|yes|YES|Yes) run rm -rf "$STATE" "$CONF" ;; esac
  else
    run rm -f "$MANIFEST"
    echo "kept VM + config: $STATE, $CONF (use --purge to delete)"
  fi
  echo "winlink uninstalled"
}

# ---- menu ---------------------------------------------------------------------------
menu() {
  while :; do
    cat <<'EOM'
winlink: what would you like to do?
  1) install
  2) update
  3) uninstall
  4) reinstall
  5) quit
EOM
    printf 'Choice [1-5]: '
    c=""
    read -r c || { echo >&2; echo "no input; aborting" >&2; exit 1; }
    case "$c" in
      1|install) ACTION=install; return ;;
      2|update) ACTION=update; return ;;
      3|uninstall) ACTION=uninstall; return ;;
      4|reinstall) ACTION=reinstall; return ;;
      5|q|quit|exit) echo "nothing done"; exit 0 ;;
      *) echo "invalid choice: '$c' (enter 1-5)" ;;
    esac
  done
}

# ---- main ---------------------------------------------------------------------------
load_manifest

if [ -z "$ACTION" ] && [ "$CHECK" = 1 ]; then ACTION=install; fi
if [ -z "$ACTION" ]; then
  if [ ! -t 0 ]; then
    echo "no action given and stdin is not a terminal" >&2
    usage >&2
    exit 2
  fi
  menu
fi

if [ "$PURGE" = 1 ] && [ "$ACTION" != uninstall ]; then
  echo "--purge only applies to uninstall" >&2; exit 2
fi
if [ "$ACTION" = uninstall ]; then
  { [ -z "$CLI_COPY" ] && [ -z "$CLI_SYSTEMD" ]; } || warn "--copy/--systemd are ignored by uninstall"
fi

# update/reinstall need an existing install: say so, and offer to install instead.
if { [ "$ACTION" = update ] || [ "$ACTION" = reinstall ]; } && [ "$HAVE_MANIFEST" = 0 ] && [ "$CHECK" = 0 ]; then
  echo "winlink is not installed (no $MANIFEST)."
  if [ -t 0 ]; then
    printf 'Install it now? [y/N] '
    ans=""; read -r ans || true
    case "$ans" in y|Y|yes|YES|Yes) ACTION=install ;; *) echo "nothing done"; exit 1 ;; esac
  else
    echo "run './install.sh install' first." >&2
    exit 1
  fi
fi

case "$ACTION" in
  install|update|reinstall)
    if [ "$ACTION" = install ]; then resolve fresh; else resolve recorded; fi
    probe_deps
    if [ "$CHECK" = 1 ]; then
      [ -z "$MISSING" ] && echo "all required dependencies found"
      [ -z "$MISSING" ]; exit
    fi
    [ -z "$MISSING" ] || { echo "nothing done." >&2; exit 1; }
    if [ "$ACTION" = reinstall ]; then
      echo "== uninstalling =="
      do_uninstall 0
      echo "== installing =="
    fi
    do_install
    ;;
  uninstall)
    resolve recorded
    if [ "$CHECK" = 1 ]; then echo "--check has nothing to do for uninstall" >&2; exit 2; fi
    do_uninstall "$PURGE"
    ;;
esac
