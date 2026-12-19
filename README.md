# winlink: Windows apps as native Linux windows

[![CI](https://github.com/ElipticalDrive/winlink/actions/workflows/ci.yml/badge.svg)](https://github.com/ElipticalDrive/winlink/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

winlink runs Windows 11 in a KVM virtual machine and shows each open Windows
window as its own Linux window. Each Linux window has its own taskbar entry,
icon, move/resize/minimize/maximize/close and clipboard. The Windows apps also
appear in the KDE start menu under **Windows Apps**. The VM is configured to
hide that it is a VM from software running inside it. That hiding is not
complete: see [VM detection](#vm-detection-what-is-hidden-and-what-is-not).

What it needs on the host:
- KVM.
- QEMU.
- FreeRDP 3 (`xfreerdp`).
- Python 3.11 or newer (standard library only).
- An X11 or XWayland display.

It was developed and tested on Fedora with KDE Plasma 6 (Wayland, so the
windows go through XWayland).

```
 Linux (KDE Plasma, XWayland)                         Windows 11 VM (KVM/QEMU, no video device)
 ┌───────────────────────────────────────────┐       ┌─────────────────────────────────────────┐
 │ start menu: winlink-<app>.desktop         │       │ one RemoteApp (RAIL) session per user   │
 │   └─ winlink run --app <id> [files]       │       │                                         │
 │        │ unix socket                      │       │  winlink-agent.exe (initial program,    │
 │        ▼                                  │  RDP  │  windowless, TCP 47700)                 │
 │ winlink daemon ── owns ── xfreerdp /app ──┼───────┼─► rdpinit/rdpshell: every top-level      │
 │   │   (one RAIL connection, /args-from)   │ 33890 │    window -> RAIL window orders          │
 │   │                                       │       │                                         │
 │   │  X11 windows WM_CLASS "RAIL:<HWND>" ◄─┘       │  app windows (Notepad, Explorer, ...)   │
 │   │                                               │                                         │
 │   └─ link/reconcile loop (1 s) ──── agent TCP ────┼─► list / move / show / refresh / launch │
 │        X11 (ctypes Xlib)              47701       │                                         │
 └───────────────────────────────────────────┘       └─────────────────────────────────────────┘
```

## How it works

1. **One RDP RemoteApp session.** The background daemon starts the VM when it
   is needed, then starts one `xfreerdp` RemoteApp connection. That connection
   uses HiDef RAIL, and its initial program is the small guest agent
   (`C:\ProgramData\winlink\winlink-agent.exe`).
   - RDP's RAIL protocol forwards every Windows top-level window to the
     client. FreeRDP creates one X11 window for each.
   - Input, move, resize, minimize, maximize, close, focus, title and icon
     are forwarded in both directions.
   - The password is passed to FreeRDP over a pipe (`/args-from:fd:N`). It
     never appears in `ps` output or in the logs.
2. **Starting apps.** More apps start inside the same session through the
   agent's `launch` command. Windows client editions allow only one session
   per user, so there is no second RDP connection.
3. **Linking.** FreeRDP names each app window's X11 `WM_CLASS` `RAIL:%08X`,
   where the number is the RAIL window id, which is the HWND. Every second the
   daemon does the following:
   - It gets the agent's window `list` and enumerates the X11 windows that
     belong to xfreerdp.
   - It pairs them by HWND. If a window has no `RAIL:` class, it falls back
     to matching title plus geometry.
   - It sets `_KDE_NET_WM_DESKTOP_FILE` on each linked X window, so Plasma
     groups it under the right start-menu entry and uses its icon.
   - `winlink windows` shows the resulting link table.
4. **Reconciling.** RAIL keeps most things in sync by itself. The reconciler
   fixes what it misses, by adjusting Windows or X:
   - **Geometry and state.** If a mismatch lasts more than 1.5 s while both
     sides are at rest, it is corrected. The side that changed last wins: a
     user move on Linux moves the Windows window, and a Windows-side restore
     restores the Linux window. If the origin is unknown, the Linux state wins
     and the app's own window position wins. Windows without a sizing border
     (fixed-size dialogs) are only ever moved, never resized: their size is
     not compared, and their position counts as matching when the Linux window
     sits at either the visible frame or the full window rect.
     Known limitation: moving a fixed-size dialog from the Linux side by
     means other than dragging its title bar (e.g. Meta+drag, keyboard move,
     window rules) shrinks it by its invisible border (14x7 px at 100 %
     scale). With stock xfreerdp 3.32.2 every such move shrinks it again and
     lands 7 px off, so it adds up and can clip the content. This is an
     xfreerdp bug (FreeRDP pull request #13963, not yet merged). Closing and
     reopening the dialog restores it. `winlink build-freerdp` builds an
     xfreerdp with that patch into `~/.local/share/winlink/freerdp`, and
     winlink uses it from the next connect on. It reduces the problem to a
     single shrink on the first such move (see
     [Patched xfreerdp](#patched-xfreerdp)).
   - **Unplaced windows.** The RDP client sometimes leaves a new window at
     the top-left corner although Windows placed it elsewhere. Menus and
     flyouts of modern apps stay 1x1 pixel there (invisible), and some dialogs
     are drawn there while input already goes to the right place. Both are
     moved to the Windows rect as soon as they are seen, without the 1.5 s
     wait (3 attempts per menu). After a new window appears, the reconciler
     polls every 0.3 s for 5 s instead of every second.
   - **Refusals.** If Windows refuses a correction (for example a minimum
     window size), the next attempt goes the other way. After 3 attempts it
     backs off for 60 s.
   - **No fighting the user.** Windows that are being dragged or resized are
     left alone.
   - **Missing windows.** A Windows window with no Linux window for 3 s gets a
     `refresh` (hide and show, so RAIL announces it again), with back-off.
   - **Ghosts.** A Linux window whose HWND has been gone for 2 s is withdrawn.
     The X client is never killed.
   - **Taskbar fix.** FreeRDP types some real app windows as dialog and
     skip-taskbar (UWP apps such as Calculator). The reconciler changes them
     back to normal so they show up in the taskbar.
   - **Titles.** Title differences are only logged.
5. **Ending the session.**
   - After `idle_minutes` with no Windows windows, the session is signed out.
     Optionally the VM is shut down too.
   - When the last app window closes, Windows ends the RemoteApp connection
     by itself after about 20 s. The daemon then goes idle, and the next
     launch reconnects in about 2–5 s.

## Quick start

```sh
git clone https://github.com/ElipticalDrive/winlink.git && cd winlink
./install.sh install          # probes dependencies, symlinks ~/.local/bin/winlink (add --systemd for an optional user unit)
winlink setup           # creates the VM and installs Windows unattended (~30 min, resumable)
winlink apps sync       # puts the Windows apps into the KDE menu ("Windows Apps")
winlink doctor          # checks everything
```

`install.sh` is POSIX sh, needs no root and never calls a package manager. Options:
`--prefix DIR` (default `~/.local`), `--copy` (copy the tree to `PREFIX/share/winlink`
instead of symlinking this checkout), `--systemd`, `--check` (only probe), `--dry-run`.
The host side is pure Python standard library, so there is nothing to pip-install. The
installer only probes for what must come from your distro and exits non-zero, listing it, if
missing: Python 3.11+, a FreeRDP 3 client (`xfreerdp3`/`xfreerdp`/`sdl-freerdp3`),
`qemu-system-x86_64`, libX11 and the OVMF/edk2 UEFI firmware (winlink expects it in
`/usr/share/edk2/ovmf`; on other layouts you may need a symlink). Optional: `swtpm`,
dosfstools, `notify-send`, `pactl`, tkinter or `kdialog`, and access to `/dev/kvm`.
Run `./install.sh` with no arguments for a menu (install, update, uninstall, reinstall), or name the action, e.g. `./install.sh update`; it refuses to hang when stdin is not a terminal and prints usage instead. `update` refreshes an existing install in place using the prefix and mode recorded in `~/.config/winlink/install.manifest` (your config and VM are kept); `uninstall` removes the launcher link, menu entries and systemd unit but keeps the VM and config unless `--purge` is given (with confirmation); `reinstall` is uninstall then install with the recorded prefix and mode.

After that, open apps from the start menu, or from a terminal:

```sh
winlink run notepad                      # app id, unique name, or AUMID (see `winlink apps list`)
winlink run --app paint ~/Pictures/a.png # Linux files are passed as \\tsclient\home\...
winlink run 'C:\Windows\System32\cmd.exe' /k ver
winlink run ~/Downloads/setup.exe        # run a Windows installer that is on the Linux side
```

The first launch boots the VM if it is not running (about 10–15 s) and signs
in to Windows (about 5 s). After that, launches take well under a second.

## Commands

| command | what it does |
|---|---|
| `winlink run [--app ID] [TARGET] [ARGS...]` | Starts a Windows app, file or program in the session, starting the daemon, VM and session if needed. Returns quickly. This is what the menu entries call. |
| `winlink apps sync [--only GLOB] [--dest DIR] [--from-json F]` | Reads the Start-menu app list from Windows (`shell:AppsFolder`) and writes `winlink-<slug>.desktop`, icons and the "Windows Apps" submenu. Removes entries for uninstalled apps. |
| `winlink apps list [-v] [--json]` / `apps remove ID...` / `apps unhide AUMID` / `apps clean` | Lists the synced apps. Hides an app permanently. Allows a hidden app again. Deletes every winlink menu file. |
| `winlink windows [--json \| --diff]` | Shows the link table. `--diff` prints both sides' rectangles and states (useful for calibration). |
| `winlink desktop [-y]` | Opens the full Windows desktop, for installing or administering. It needs a fresh session, so open apps are closed after you confirm. Closing the window signs that desktop session out. |
| `winlink session start \| stop [--force] [--vm] \| status [--json]` | Starts, ends (signs out) or shows the RemoteApp session. `--force` also signs out when apps are open. `--vm` also shuts the VM down. |
| `winlink daemon [--foreground \| --stop]` | Starts or stops the background daemon. It starts automatically when needed. `--stop` only disconnects RDP: the apps keep running and come back on the next start. |
| `winlink audio [list \| mute NAME \| unmute NAME \| volume NAME PCT]` | Shows or changes the volume control of one Windows app or of the Windows system sounds (`system`). The same controls are in the KDE volume applet and on the task-manager entries; see [Sound](#sound). |
| `winlink notifications [list \| block NAME \| unblock NAME]` | Lists the senders of Windows notifications, blocks one or allows it again. A right click on a notification does the same; see [Notifications](#notifications). |
| `winlink agent-update [--exe F] [--put F]` | Pushes `guest/build/winlink-agent.exe` and `apps.ps1` into the guest. The agent replaces itself and the session stays up. |
| `winlink exec CMD...` | Runs a command line in the guest and prints its output (for diagnostics). |
| `winlink doctor` | Checks kvm, qemu, xfreerdp (and which one is in use), the display and scale, the VM, the RDP server, the agent, the daemon, the link table and the menu. |
| `winlink build-freerdp [--prefix DIR]` | Downloads FreeRDP 3.32.2, applies `host/freerdp/rail-geometry.patch` and installs it into `~/.local/share/winlink/freerdp`. Optional; see [Patched xfreerdp](#patched-xfreerdp). |
| `winlink setup [--iso ISO] [--force]` | Creates and installs the VM (resumable). |
| `winlink vm start\|stop\|kill\|status\|screenshot\|console` | Controls the VM directly. |
| `winlink vm pause\|resume` | Freezes the guest in place, or continues it. The daemon does this by itself around a host sleep (see [Host sleep](#host-sleep)). |
| `winlink vm job SCRIPT.ps1` / `winlink vm push-setup` | Runs a PowerShell script as SYSTEM in the guest and prints its output, or deploys the repo's `guest/unattend/setup.ps1`. Both are HMAC-signed; see [Guest maintenance](#guest-maintenance-signed-system-jobs). Needs a running session (the agent). |

The menu also gets two fixed entries:
- **Windows Desktop (full session)** runs `winlink desktop`.
- **Windows VM: shut down** runs `winlink session stop --force --vm`.

## Configuration

The config file is `~/.config/winlink/config.toml`. It is created on first use
with a random password and agent token, and it is mode 0600.

| key | default | meaning |
|---|---|---|
| `username`, `password`, `agent_token` | generated | Windows account and agent shared secret |
| `rdp_port`, `agent_port` | 33890, 47701 | host ports on 127.0.0.1, forwarded to guest ports 3389 and 47700 |
| `memory_mb`, `cpus`, `disk_gb` | 8192, 8, 128 | VM size. `cpus` is a vCPU count (split into cores × 2 threads) or `"host"` to mirror the host topology (hides the core-count mismatch listed under VM detection, but idles at about 37 % of a host core vs. about 12 % for 8 vCPUs, measured over 60 s on a 16-core/32-thread host). `disk_gb` is a nominal drive size: the image is sized to the exact IDEMA byte count (128 → 128,035,676,160 bytes) to match the SSD model. Raising it grows the image at the next `vm start`, and the guest extends C: at boot. It never shrinks |
| `sensors` | true | Host hardware metrics in the guest: an ACPI SSDT with battery, AC adapter, lid, thermal zone and two fans, kept live by a forwarder (see [Host sensors](#host-sensors-in-the-guest)). False = no SSDT, no forwarder |
| `sensors_battery`, `sensors_lid`, `sensors_thermal`, `sensors_fans` | true | Per-part switches. Battery includes the AC adapter. With thermal off the zone stays and reports a fixed 45 °C |
| `sensors_interval`, `sensors_root` | 2.0, `"/"` | Forwarder poll interval (s), and the root under which `sys/class/...` and `proc/acpi/...` are read (point it at a fake tree for testing) |
| `smbios_laptop` | true | Extra SMBIOS tables: port connectors (8), BIOS language (13), the host battery (22), voltage/temperature/current probes and fans (26–29), onboard devices (41) |
| `usb` | true | NEC/Renesas xHCI controller (PCI 00:03.0). A laptop without USB is a bigger tell than the controller's `1AF4` subsystem ID |
| `guest_key` | generated | HMAC key for signed `setup.ps1` updates and SYSTEM jobs (`winlink vm push-setup`, `winlink vm job`) |
| `idle_minutes` | 30 | Sign out of the session after this long with no Windows windows (0 = never) |
| `idle_shutdown_vm` | false | Also shut the VM down when the session goes idle |
| `scale` | `"auto"` | Windows DPI for app windows. "auto" reads Xft.dpi (KDE at 125% gives `/scale-desktop:125`); or give a percent or factor |
| `cursor_size` | `"auto"` | Windows pointer size (HKCU `CursorBaseSize`), set through the agent when the session connects; xfreerdp draws the pointer bitmaps 1:1 and cannot scale them. "auto" matches the host: Xcursor.size × 32/24 ÷ scale, rounded to 8 (host 30 at 125% → 32). A number sets it directly (32–256); "off" leaves the guest alone |
| `rdp_gfx` | true | RDP graphics pipeline (`/gfx`) |
| `rdp_sync_channels` | true | Handle the graphics channel on FreeRDP's main thread. On its own thread, FreeRDP 3.32 deadlocks when a window is resized or restored while a frame arrives |
| `rdp_hang_seconds` | 5 | Kill and reconnect an `xfreerdp` that has left data from the server unread for this long (0 = never). The apps keep running |
| `rdp_hidef` | true | HiDef RemoteApp. Needed for UWP and packaged apps such as Calculator |
| `rdp_cert` | `"ignore"` | FreeRDP `/cert:` mode. The connection is loopback into our own VM, whose certificate changes on every reinstall; use `"tofu"` to pin it |
| `rdp_share_root` | false | Also share `/` as `\\tsclient\root`. By default only `$HOME` is shared, as `\\tsclient\home` |
| `rdp_binary` | `""` | The `xfreerdp` to run. Empty = `~/.local/share/winlink/freerdp/bin/xfreerdp` if `winlink build-freerdp` has built it, otherwise `xfreerdp` from `PATH`. Any other value is used as given, so `"xfreerdp"` forces the system client |
| `rdp_keep_position` | true | New windows keep the position Windows chose instead of being re-placed by the window manager (which left classic dialogs blank), and the window manager is not given Windows' minimum window size (which made small fixed-size dialogs creep across the screen; see `rdp_keep_min_size`). Preloads a small shim into xfreerdp, built on first use from `host/shim/railpos.c`; needs `cc` and the libX11 headers, and is skipped with a warning in `daemon.log` without them |
| `rdp_keep_min_size` | `"auto"` | Whether that shim leaves the minimum window size in place. `"auto"` = only for the client built by `winlink build-freerdp`, which computes correct size hints itself and relies on minimum = maximum to mark fixed-size windows; stock `xfreerdp` gets the minimum wrong, so it is removed there. Set `true` when `rdp_binary` points at a patched client somewhere else (`build-freerdp --prefix`), `false` to always remove it |
| `rdp_kbd`, `rdp_log_level`, `rdp_extra_args` | `""`, WARN, `""` | Extra FreeRDP options (`rdp_extra_args` uses shell syntax) |
| `rdp_sound` | true | Windows audio playback on the host's default output (FreeRDP `/sound`) |
| `rdp_microphone` | false | The host's default microphone as a Windows recording device (FreeRDP `/microphone`) |
| `audio_per_app` | true | One volume control per Windows app and one for the Windows system sounds on the Linux side (see [Sound](#sound)). Needs `rdp_sound`, `pactl` and libpulse |
| `notifications` | true | Show Windows notification banners while Windows shows them, and open the block menu on a right click (see [Notifications](#notifications)). False = the banner window is left to the ghost clean-up, as before |
| `sleep_pause` | true | Pause the VM while the host sleeps (see [Host sleep](#host-sleep)) |
| `clock_sync`, `clock_tolerance` | true, 5.0 | Set the guest clock from the host's when they differ by more than `clock_tolerance` seconds |
| `link_rect` | `"frame"` | Which Windows rectangle the X window matches. `frame` (DWM bounds) was verified with FreeRDP 3.32 |
| `link_scale`, `link_dx`, `link_dy`, `link_tolerance` | 1.0, 0, 0, 4 | Coordinate mapping from X to Windows (identity was verified) |
| `state_correction`, `geometry_correction` | `"apply"` | `apply`, `log` or `off` |
| `desktop_file_property` | `"apply"` | Set `_KDE_NET_WM_DESKTOP_FILE` and fix skip-taskbar on app windows |
| `apps_include`, `apps_exclude` | `""` | `;`-separated globs on name, AUMID or slug, applied by `apps sync` |
| `stealth`, `secure_boot`, `tpm`, `nested_virt`, `cpu_extra` | see file | VM identity options (see below) |

The VM layer has more keys (`iso`, `image_index`, `display`, `qemu`, and so
on); they are documented in the generated file.

Files:
- `~/.local/share/winlink/` holds the disk, firmware vars, `daemon.log`,
  `xfreerdp.log`, `apps.json` (the app manifest), `audio.json` (wanted mute and
  volume per app), `notifications.json` (blocked senders) and `icons/`.
- `$XDG_RUNTIME_DIR/winlink/` holds the control socket, the locks and the QMP
  socket.
- Menu files live in `~/.local/share/applications/winlink-*.desktop`,
  `~/.local/share/desktop-directories/winlink.directory` and
  `~/.config/menus/applications-merged/winlink.menu`.

### Patched xfreerdp

xfreerdp 3.32.2 shrinks a fixed-size dialog by its invisible border (14x7 px
at 100 % scale) every time it is moved from the Linux side other than by its
title bar, and places it 7 px off; the loss adds up from move to move
(FreeRDP pull request #13963, not yet merged). `winlink build-freerdp` builds
a client with that patch. It reduces the problem but does not remove it:

- The dialog still shrinks once, by the same amount, on its first such move,
  because the client only learns the invisible frame from the server's answer
  to that move. Later moves keep the size and land exactly. The content stays
  drawn; the padding at the right and bottom edge is lost. Closing and
  reopening the dialog restores it.
- Rarely, if a fixed-size dialog is resized from the Windows side after that,
  the next Linux-side move can change its size once more, because the frame
  is not learned again.

```sh
winlink build-freerdp
winlink daemon --stop && winlink session start   # a running session keeps the old client until it reconnects
```

It runs `host/freerdp/build.sh`, which downloads the FreeRDP 3.32.2 source,
applies `host/freerdp/rail-geometry.patch` and installs into
`~/.local/share/winlink/freerdp`. Nothing outside that directory is touched,
and the system `xfreerdp` stays installed and is still required as the
fallback. The build needs bash, gcc, cmake, ninja, about 1 GB of temporary
space and the `-devel` packages of FreeRDP's dependencies; it takes under a
minute on a fast machine, a few minutes on a slow one. If anything is
missing the script stops before downloading and prints the
`sudo dnf install ...` line for exactly the missing packages (Fedora
package names).

winlink uses the built client whenever
`~/.local/share/winlink/freerdp/bin/xfreerdp` exists; `winlink doctor` and
`daemon.log` (`using xfreerdp: ...`) show which one is in use. To go back to
the system client, delete `~/.local/share/winlink/freerdp` or set
`rdp_binary = "xfreerdp"`. `--prefix DIR` installs somewhere else; set
`rdp_binary` to `DIR/bin/xfreerdp` to use that one.

## Installing Windows software

- `winlink run ~/Downloads/setup.exe` runs an installer straight from your
  home directory (through `\\tsclient\home`). UAC prompts appear as normal
  Linux windows. Afterwards run `winlink apps sync` to add the new app to the
  menu.
- Or use `winlink desktop` for a full Windows desktop (Store, Settings,
  drivers, reboots). Close its window when you are done.

## Sound

Windows audio plays on the host: the RDP connection carries it, and FreeRDP
hands it to PulseAudio/PipeWire as one stream named "Windows (all sound)".
The VM has no sound card; Windows shows the device as "Remote Audio". The
output device is chosen on the Linux side, like for any other app.

### One volume control per app

That one stream is everything mixed. Windows itself keeps a separate audio
session per app, and one for its system sounds, each with its own mute switch
and volume. With `audio_per_app = true` (the default) the daemon shows each of
them on the Linux side:

- **KDE volume applet.** "Windows system sounds" is always listed while the
  session runs. Each Windows app that has opened an audio session is listed
  under its own name and icon.
- **Task manager.** While an app plays, its taskbar entry shows the speaker
  button, as for a Linux app. Clicking it mutes that app only.
- **Command line.** `winlink audio` lists them; `winlink audio mute system`,
  `winlink audio unmute notepad`, `winlink audio volume notepad 40`.

How it works:
1. Every second the agent reports the Windows audio sessions (`audio`:
   process, playing or not, mute, volume, system-sounds flag).
2. The daemon groups them by app and keeps one *control stream* per group on
   the host's sound server. A control stream carries silence. It exists so
   that there is something to mute:
   - its client has the app's name and icon and the property
     `pipewire.access.portal.app_id` = the app's desktop-file id
     (`winlink-<slug>`), which is what Plasma's task manager matches;
   - it is corked unless the app is playing, so the speaker button comes and
     goes with the sound.
3. Mute and volume are kept the same on both sides. A change in KDE is
   applied to the app's Windows sessions (`audioset`); a change made in the
   Windows mixer is applied to the control stream. Either takes 1–2 s.
4. The wanted state is saved in `audio.json`. It is applied again when the
   app next opens an audio session, also to new processes of a muted app.
5. FreeRDP's own stream gets the app id `winlink-session`, which matches no
   window. Without that, Plasma would put its speaker button on every Windows
   window, because they all belong to the one `xfreerdp` process.

Limits:
- The sound still flows through "Windows (all sound)". Muting or lowering
  that stream affects everything; the level meters of the control streams
  show nothing.
- Windows drops an app's audio session some time after the app stops playing.
  Its control then disappears until it plays again; the saved state still
  applies. `winlink audio mute NAME` works at any time.
- An app that is not in the menu (`winlink apps sync`) is listed under its
  exe name and has no task-manager button.
- Only the agent can see the sessions, so none of this exists in a
  `winlink desktop` session.
- Checked live: the streams and their properties, mute and volume in both
  directions, and that Plasma 6.7 matches streams by that property (read from
  its task-manager plugin). The speaker button itself was not looked at.

### Microphone

`rdp_microphone = true` adds the host's default microphone as a second
"Remote Audio" device for recording. It is off by default so that Windows
software cannot listen without you asking for it. `rdp_sound`,
`rdp_microphone` and `audio_per_app` apply to the app session from the next
daemon start (`winlink daemon --stop`); the first two also apply to
`winlink desktop`.

## Notifications

Windows shows its notification banners in one window of
`ShellExperienceHost`. RAIL presents it as a borderless Linux window at the
bottom right of the screen. With `notifications = true` (the default):

- **Banners are shown while Windows shows them.** Every second the agent
  reports what the banner window contains (`toasts`, read through UI
  Automation). The daemon maps the Linux window while there is a banner and
  unmaps it otherwise.
- **A right click on a banner opens a Linux menu:**
  - *Block notifications from <app>*, for the banner's sender and for other
    senders of the last 10 minutes;
  - *Dismiss*, which removes the banner.
- **Blocked senders stay blocked.** They are saved in `notifications.json`.
  A banner of a blocked sender is not shown, and the daemon removes it from
  Windows (banner and notification centre) about 3 s after it appears.
- **Command line.** `winlink notifications` lists every sender Windows knows
  with the time of its last notification; `winlink notifications block
  onedrive` and `winlink notifications unblock onedrive` change the list.

Details:
- The banner window is in a window band that the agent's `list` cannot
  enumerate. Before, the daemon took its Linux window for a leftover and hid
  it 2 s after it first appeared, and later banners of the same connection
  never showed.
- The banner's sender is the one with the newest
  `LastNotificationAddedTime` below
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Notifications\Settings`.
- The first banner of a new banner window arrives in FreeRDP with a size of
  1x1. The daemon makes the window one pixel taller in Windows and normal
  again, which makes RAIL send the size (about 1.5 s).
- The menu is drawn with Tk (`python3-tkinter`), an X11 toolkit, so that it
  can open at the pointer under XWayland. Without it, a `kdialog` list is
  used.

Limits:
- Blocking is by sender (app), as in Windows' own settings, not by text.
- The notification sound of a blocked sender still plays. Mute "Windows
  system sounds" if that matters.
- Windows' own switch for the sender (Settings > System > Notifications) is
  not changed. Writing its registry value (`Enabled`) turned a sender off in
  a test but could not turn it on again: Windows copies the value into its
  notification database and not back.
- With several banners on screen, a right click offers the newest sender
  first, whichever banner was clicked.
- The menu closes when an entry is chosen, on Escape, on a click in another
  X11 window, or after 20 s. A click in a Wayland-native window does not
  close it.
- Checked live: showing and hiding, the 1x1 fix, blocking and removal, and
  the menu's appearance. The right click itself (the button grab on the
  banner) was not exercised: that needs a real pointer.
- Tray (notification-area) balloons are not banners and are not forwarded.

## Host sleep

The guest never sleeps or shuts down by itself (see
[Guest power policy](#host-sensors-in-the-guest)). When the host suspends or
hibernates, the daemon:

1. holds a logind *delay* lock (`systemd-inhibit --list` shows it as
   `winlink`), so the host waits for step 2;
2. pauses the VM (QMP `stop`) when logind announces the sleep, then releases
   the lock;
3. continues the VM (QMP `cont`) when the host wakes up;
4. compares the guest clock with the host's and, if they differ by more than
   `clock_tolerance`, sets the guest clock with a signed SYSTEM job. The same
   check runs every minute and whenever the agent connects.

Windows is not told about any of this. Open apps and the RDP session stay as
they were.

Notes:
- The clock check needs agent 1.3 or newer, per-app volume and notifications 1.4 (`winlink agent-update`; `winlink
  doctor` warns when the guest runs an older agent than the repo has).
- If the daemon is not running, nothing pauses the VM: the kernel freezes
  QEMU together with every other process, which also works. The clock is
  then corrected when the daemon next connects to the agent.
- A VM that was left paused (the daemon died during a sleep) is continued by
  the next daemon start, `winlink vm start` or `winlink vm resume`.
- It uses `gdbus` (glib2) and `systemd-inhibit`; without them the hook is
  off and `winlink doctor` says so.
- Tested: pausing and continuing under a live session, and correcting a
  clock that was set 5 minutes back (about 3 s). A real suspend of the host
  has not been tested.

## Limits

- **Session.** There is one Windows session. `winlink desktop` and the app
  windows cannot be used at the same time.
- **Tray and taskbar.**
  - Windows tray (notification-area) icons are not forwarded. FreeRDP has not
    implemented that.
  - The Windows taskbar and Start menu are not shown. The Linux menu replaces
    them.
- **Window synchronisation.**
  - Windows that change very quickly can be briefly out of sync for 1–6 s
    until the reconciler acts. One example is an app restoring itself from
    minimized.
  - A FreeRDP race needs a workaround here: on de-iconify it can read a stale
    `WM_STATE` and minimize the window again. The reconciler minimizes Windows
    first and then de-iconifies X.
- **Not tested.**
  - Multi-monitor setups. The calibration was done on one 2560x1600 output
    at 125% scale.
  - Mixed per-monitor scale factors are likely to need `link_scale` or
    `scale` changes.
- **Packaged apps.** Some, such as Notepad and Calculator, start only through
  their `shell:AppsFolder\<AUMID>`. The menu entries already do that.
  `C:\Windows\System32\notepad.exe` is only a stub.
- **Documents.** They are passed as `\\tsclient\home\...` paths. Packaged apps
  get them via the AUMID launch: verified with Notepad. Classic Win32 apps get
  their exe started with the path.
- **Activation.** Windows is not activated (generic key). Hosting RDP needs
  the Pro edition, which `setup` installs.

## Troubleshooting

- **Overview.** Run `winlink doctor`. Then look at
  `~/.local/share/winlink/daemon.log`. Every reconcile action is logged as
  `link: ...`.
- **A window does not appear.**
  - Run `winlink windows`: an `issues` column showing `no-x-window` means
    RAIL did not present the window. winlink re-announces it 3 times.
  - Check that `rdp_hidef` is true (UWP apps need it).
  - If it still does not appear, `winlink daemon --stop && winlink session
    start` reconnects. The apps keep running.
- **A window is frozen.** It does not repaint and does not close.
  - The daemon notices this within `rdp_hang_seconds`, kills `xfreerdp` and
    reconnects. The windows come back with their content; `daemon.log` has a
    line `xfreerdp (pid N) is hung`.
  - Killing the client also releases any input it held, so a frozen window
    cannot keep the pointer or keyboard from other programs.
  - A window that was minimized at that moment is restored, because a new
    connection does not present minimized windows.
  - If it happens often, keep `rdp_sync_channels = true`, or set
    `rdp_gfx = false`.
- **Wrong window positions.** Run `winlink windows --diff` and compare
  `windows frame` with `x raw`. Adjust the `link_*` keys, or set
  `geometry_correction = "log"`.
- **"session failed: RDP login rejected".** The password in the config does
  not match the Windows account.
- **"full-desktop session".** A desktop session from `winlink desktop` is
  still signed in. Run `winlink desktop` again to save your work, or
  `winlink session stop --force`.
- **Errors from menu launches.** They show up as desktop notifications.
- **Logs.** FreeRDP output is in `~/.local/share/winlink/xfreerdp.log`.
  - Harmless noise: `TODO: implement` (language bar, notify icons, desktop
    z-order) and `xf_Pointer: Invalid appWindow`.
  - Also harmless: the Kerberos "default realm" errors.

## Host sensors in the guest

With `sensors = true` (the default), Windows sees the host laptop's battery, AC
adapter, lid, CPU temperature and fans as its own ACPI devices. The values are
the host's, updated live.

How it works:
1. **SSDT.** At every `vm start`, `winlink.aml` / `winlink.sensors` build a
   small ACPI table in pure Python and pass it with `-acpitable`. It is
   written to `~/.local/share/winlink/ssdt-sensors.aml`. Its OEM IDs are
   `LENOVO` / `CB-01`. It defines:
   - `\_SB.BAT0`: a `PNP0C0A` control-method battery with `_BIX`, `_BIF`,
     `_BST`, `_STA` and `_PCL`;
   - `\_SB.ADP0`: an `ACPI0003` AC adapter with `_PSR`;
   - `\_SB.LID0`: a `PNP0C0D` lid with `_LID`;
   - `\_SB.FAN0` / `FAN1`: ACPI 4.0 `PNP0C0B` fans with `_FIF`, `_FPS`,
     `_FSL` and `_FST`;
   - `\_TZ.THM0`: a thermal zone with `_TMP` and `_CRT` = 110 °C. It also
     has a passive trip point (see Change notification below).

   The host readings at start time are baked in as defaults. The battery's
   static identity (model, serial, maker, chemistry) always comes from the
   host battery.
2. **Shared page.** The SSDT reads its live values from a SystemMemory
   OperationRegion at guest-physical `0xDF000`, the last page of QEMU's
   `pc.rom` option-ROM area.
   - The guest can only read that page: it is ROM, and it lies outside the
     RAM map Windows gets, so Windows never allocates or writes it. Firmware
     cannot scribble on it.
   - The host writes it through `/proc/<qemu-pid>/mem`, at the address that
     QMP `gpa2hva` reports. That works unprivileged, from the same user, with
     `ptrace_scope` ≤ 1. No memory backend changes are needed.
   - The layout is a header (magic `WLSN`, version, sequence, flags) followed
     by 15 little-endian u32 fields.
   - Writes use a seqlock: the sequence is odd while the body changes. The
     AML only takes a snapshot whose sequence is even and unchanged across
     the copy.
   - If the magic is missing (no forwarder, or the forwarder exited and
     cleared it), the AML falls back to its baked-in defaults.
3. **Forwarder.** `python3 -m winlink.sensors forward` is started by
   `vm start`, detached, with a pidfile in `$XDG_RUNTIME_DIR/winlink` and a
   log in `sensors.log`.
   - Every `sensors_interval` seconds it reads
     `sys/class/power_supply`, `proc/acpi/button/lid` and `sys/class/hwmon`.
   - It converts units: µWh→mWh (or µAh × design voltage), µW→mW (or
     µA × V), µV→mV, and m°C→0.1 K. The temperature is clamped to 20–98 °C,
     so the 110 °C `_CRT` can never trigger a guest shutdown.
   - It rewrites the page only when something changed.
   - It exits when QEMU exits, and `vm stop` / `vm kill` stop it.
   - It is its own process rather than part of the session daemon, because
     the VM also runs without a session (`vm start`, idle sessions).
4. **Change notification.** QEMU has no GPE that the host can raise from
   outside without patches, so the AML notifies Windows itself. `\_SB.WLNT`
   refreshes the snapshot and then:
   - raises `Notify(BAT0, 0x80)` when the battery state or remaining capacity
     changed;
   - raises `Notify(BAT0, 0x81)` when the static information changed (design
     or full capacity, cycles, presence);
   - raises `Notify(ADP0, 0x80)` when AC changed;
   - raises `Notify(LID0, 0x80)` when the lid changed.

   It runs from every `_BST`, `_PSR`, `_LID` and `_TMP` call. What actually
   calls those was measured by having the AML write marker bytes to a debug
   I/O port:
   - **Windows ignores `_TZP`.** A zone with only `_CRT`, or with
     `_AC0`/`_AL0`, had `_TMP` evaluated only at power-source changes.
   - **Battery polling is slow.** Windows polls `_BST`/`_PSR` every 30 s, and
     only after the first AC→DC change. Before that it went more than 3 min
     without polling.
   - **What works:** Windows samples a zone in passive-cooling mode every
     `_TSP`. So THM0 has `_PSV` = 0 °C, which the reported temperature (never
     below 20 °C) always exceeds. It also has an empty `_PSL` and
     `_TC1` = `_TC2` = 0, so nothing is ever throttled, and `_TSP` = 2 s.
     Windows runs `_TMP` (and so `WLNT`) every 2 s, about 0.5 AML calls per
     second.

   After a notify, Windows re-reads `_BST` / `_PSR` at once. That updates the
   tray icon, `GetSystemPowerStatus`, `Win32_Battery` and the power source.
5. **Guest power policy.** `setup.ps1` sets the following in every power
   scheme, on AC and DC, so a forwarded low battery or closed lid never makes
   the VM sleep, hibernate or shut down:
   - critical and low battery actions: do nothing;
   - low-battery warnings: off;
   - battery saver threshold: 0;
   - lid action: do nothing;
   - power button: shut down; sleep button: do nothing.

   The power-button setting matters because a battery makes Windows treat
   the VM as a mobile PC, where the default action is sleep. The VM has no
   S3, so the ACPI shutdown from `vm stop` was ignored and escalated to a
   hard power-off after 90 s. With the setting, `vm stop` takes about 7 s.
   The boot task is allowed to start on battery power.

Configuration keys: `sensors` (master switch), `sensors_battery`,
`sensors_lid`, `sensors_thermal` (false = fixed 45 °C), `sensors_fans`,
`sensors_interval` (seconds between host reads, default 2) and `sensors_root`
(sysfs root, `/`; point it at a fake tree for testing). `python3 -m
winlink.sensors show` prints what would be forwarded, and `peek` decodes the
page as the guest sees it.

Latency was measured with a fake sysfs root, `sensors_interval = 2`, and a
guest loop polling `root/wmi BatteryStatus` and `Win32_Battery` every 0.25 s.
Host and guest clocks agreed to within about 0.1 s. In three changes (AC→DC
with 81→40 Wh, DC→AC with 40→60 Wh, 60→64 Wh) the guest showed the new
values 0.2 s, 0.7–1.0 s and 0.5 s after the host file was written. A WMI or
`GetSystemPowerStatus` query evaluates `_BST` at once, so the worst case is
one `sensors_interval`. Pushed updates (tray icon, power-source change
events) come from the `_TMP` notifier every 2 s, so their worst case is about
`sensors_interval` + 2 s. The thermal zone followed a fake 60→80 °C change
(`MSAcpi_ThermalZoneTemperature` 3332→3532). A forwarded critical battery
(3 %, `Critical = True`) on DC with the lid closed left the guest running; it
did not sleep, hibernate or shut down. Firmware that reports a nonsense
`power_now` for an idle battery (1.1 kW at "Full" on the test laptop) is
handled: the rate is 0 unless the battery is charging or discharging, and it
is capped at 250 W.

Limits:
- Only the first host battery and the first AC adapter are used.
- With no host battery, the guest gets a plausible full battery on AC (80 Wh,
  "L24B4PC0"). Use `sensors_battery = false` to have no battery at all.
- Fan RPMs come from the hwmon device with the most `fanN_input` files.
  `_FSL` (set fan speed) does nothing.
- The temperature is the host CPU package sensor (`k10temp` Tctl,
  `coretemp`, and so on), not a skin or EC sensor.
- Running guests do not see changes to the battery's identity (a different
  battery model) until the next `vm start`. Capacity and cycle changes are
  forwarded.
- `root/wmi BatteryStaticData` fails with "Generic failure". The other
  battery classes work.

## Guest maintenance (signed SYSTEM jobs)

The agent runs unelevated in the user's session, and `C:\ProgramData\winlink`
is user-writable because the agent self-updates there. So anything that runs
as SYSTEM is protected one of two ways:
- **ACLs.** `setup.ps1` and `setup.cmd` are Administrators/SYSTEM-owned and
  read-only for Users. `update.key` can be read only by SYSTEM and
  Administrators.
- **Signatures.** Everything else is HMAC-SHA256-signed with `guest_key`.

Two commands use this:
- `winlink vm job script.ps1` puts `job-*.ps1` plus a `.sig`, then writes
  Application event 4711 (source `winlink`). That event triggers the SYSTEM
  task `\winlink\jobs`. The output comes back as `job-*.out` (about 7 s round
  trip).
- `winlink vm push-setup` stages a signed `setup.ps1.new`, which the job task
  installs and runs. Unsigned or badly signed files are deleted and logged in
  `setup.log`.

Installs made before this existed need one
`winlink vm push-setup --bootstrap` (a plain copy while the folder is still
user-writable), then a VM restart.

## VM detection: what is hidden and what is not

These findings were checked from inside the guest.

**Hidden**
- The hypervisor CPUID bit and the KVM CPUID leaves (Windows reports
  `HypervisorPresent = False`).
- SMBIOS is cloned from the host, a Lenovo Legion Pro 5:
  - serials are generated;
  - the "virtual machine" bit is cleared;
  - there are no QEMU, Bochs or EDK strings;
  - the CPU, cache and DIMM tables are realistic.
- The disk reads as a Samsung SATA SSD with a plausible serial, firmware and
  WWN.
- The NIC is an Intel model with an Intel OUI MAC address.
- The ACPI OEM IDs are `LENOVO`.
- There is no virtio, QXL or SPICE device and there are no guest tools.
- There is no video device at all (output goes over RDP).
- Secure Boot is on.
- Laptop hardware (with `sensors = true`):
  - an ACPI control-method battery, AC adapter, lid, thermal zone and two ACPI
    fans, all live copies of the host's;
  - `Win32_Battery`, `Win32_PortableBattery`, `Win32_Fan`,
    `Win32_TemperatureProbe`, `MSAcpi_ThermalZoneTemperature`, root/wmi
    `BatteryStatus` / `BatteryFullChargedCapacity` / `BatteryCycleCount`, the
    tray battery icon and `powercfg /batteryreport` all report them;
  - SMBIOS port connectors, onboard devices, battery, probes and fans;
  - an xHCI USB controller with a root hub.
- The disk size matches the SSD model (IDEMA size for 128 GB).

**Still detectable** (without a patched QEMU/EDK2):
- **ACPI.**
  - The ACPI creator ID is `BXPC`.
  - There is a `WAET` table.
  - The `WSMT` OEM string is `INTEL EDK2`.
- **Devices and chipset.**
  - The `ACPI\QEMU0002` fw_cfg device shows as an unknown device in Device
    Manager.
  - There are QEMU-specific `PNP0A06` resource device names.
  - The Q35/ICH9 PCI devices and the NEC xHCI have subsystem `1AF4:1100`, and
    a 2007 Intel chipset sits under a Zen 5 CPU.
- **Firmware.** `SystemBiosVersion` contains "EDK II".
- **CPU.**
  - The topology is 4 cores / 8 threads while the brand string says
    "16-Core". Setting `cpus = "host"` makes them consistent, at about three
    times the idle host CPU cost (see Configuration).
  - `rdtsc` and `cpuid` timing differ from bare metal.
  - The host's `kvm ignore_msrs` cannot be set without root.
- **Missing laptop hardware.** No sound card (audio is the RDP "Remote
  Audio" device), GPU, webcam, Wi-Fi, Bluetooth or touchpad.
- **Sensor emulation traces** (with `sensors = true`):
  - A second SSDT, creator `INTL` 2025-04-04, holding the battery, lid, fan
    and thermal objects. Real Lenovo firmware puts these in the DSDT and
    drives them from the embedded controller; here there is no EC device.
  - A 4 KiB guest-physical page at `0xDF000` (the top of the option-ROM
    area) that starts with the magic `WLSN`.
  - The thermal zone's passive trip point is 0 °C
    (`MSAcpi_ThermalZoneTemperature.PassiveTripPoint` = 2732), and it has an
    empty `_PSL`. This keeps Windows sampling it every 2 s.
  - The fans report RPM only, through `_FST`. Fan control `_FSL` is accepted
    and ignored.
  - `root/wmi BatteryStaticData` fails with "Generic failure". This also
    happens on some real laptops.
- **Guest power settings** that winlink forces: critical and low battery
  actions are "do nothing", and the lid action is "do nothing".
- **Network.** The slirp gateway MAC `52:55:0A:00:02:02` appears in the ARP
  table.
- **Disk.** The disk `InterfaceType` is IDE.
- **The RDP session.** `SM_REMOTESESSION`, `rdpshell.exe` and the Microsoft
  Remote Display Adapter are visible.
- **winlink's own traces.** `C:\ProgramData\winlink`, the scheduled tasks
  `\winlink\setup` and `\winlink\jobs`, the `winlink` Application event-log
  source, a Run key value and firewall rules.
- **TPM.** There is none. Enabling `tpm` would use swtpm, which identifies
  itself as an IBM software TPM.

So it gets past casual checks and naive "am I in a VM" libraries. It will not
stop anti-cheat or DRM that looks at ACPI tables, the PCI topology or timing.

## Development

```sh
python3 -m unittest discover host/tests     # 150 tests: mock agent, fake xfreerdp, live X11
make -C guest/agent && winlink agent-update  # rebuild and push the guest agent (mingw-w64)
```

Layout:
- `host/winlink/`
  - `cli.py`: the commands.
  - `session.py`: the daemon.
  - `rdpwatch.py`: detects a hung `xfreerdp`.
  - `power.py`: the host sleep hook (logind).
  - `linker.py`: the pure reconcile core.
  - `x11.py`: ctypes Xlib.
  - `agentclient.py`: the agent client.
  - `apps.py`: the menu.
  - `config.py`, `vm.py`, `identity.py`, `install.py`, `vmcli.py`: the VM layer.
  - `sensors.py`, `aml.py`: the host sensors (forwarder and SSDT).
  - `guest.py`: signed setup updates and SYSTEM jobs.
  - `audio.py`: per-app volume control (control streams, libpulse via ctypes).
  - `notify.py`: notification banners, the block list and its menu.
- `guest/agent/agent.c`: the agent (C, mingw-w64).
- `guest/apps.ps1`: app enumeration.
- `guest/unattend/`: unattended setup.

## License

MIT. See [LICENSE](LICENSE).
