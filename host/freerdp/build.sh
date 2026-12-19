#!/usr/bin/env bash
# Build a private xfreerdp 3.32.2 with rail-geometry.patch (FreeRDP PR #13963)
# and install it into a prefix of its own. The system FreeRDP is not touched.
#
#   build.sh [--prefix DIR]
#
# Default prefix: ${XDG_DATA_HOME:-$HOME/.local/share}/winlink/freerdp
# Result:         <prefix>/bin/xfreerdp, using its own libfreerdp/libwinpr from
#                 <prefix>/lib through an $ORIGIN-relative RPATH.
#
# Environment:
#   TMPDIR                    where the build directory is created (needs ~1 GB)
#   JOBS                      parallel build jobs (default: nproc)
#   WINLINK_FREERDP_TARBALL   use this local source tarball instead of
#                             downloading (it is still checksum-verified)
#   Dependencies outside /usr are found through the usual variables:
#   PKG_CONFIG_PATH, CMAKE_PREFIX_PATH, CMAKE_INCLUDE_PATH, CMAKE_LIBRARY_PATH,
#   CPATH / C_INCLUDE_PATH, LIBRARY_PATH, CFLAGS, LDFLAGS.
set -eu

VERSION=3.32.2
TARBALL_URL="https://pub.freerdp.com/releases/freerdp-${VERSION}.tar.gz"
TARBALL_SHA256=e95a505c0057e4d06a3b120477c421028769deba4db9c639ef3465d050f0955c

HERE=$(cd "$(dirname "$0")" && pwd)
PATCH_FILE="$HERE/rail-geometry.patch"
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}/winlink/freerdp"

die() { echo "build.sh: error: $*" >&2; exit 1; }
say() { echo "build.sh: $*"; }

while [ $# -gt 0 ]; do
	case "$1" in
		--prefix)   [ $# -ge 2 ] || die "--prefix needs a directory"; PREFIX=$2; shift 2 ;;
		--prefix=*) PREFIX=${1#--prefix=}; shift ;;
		-h|--help)  sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
		*)          die "unknown argument: $1 (usage: build.sh [--prefix DIR])" ;;
	esac
done
[ -n "$PREFIX" ] || die "empty prefix"
case "$PREFIX" in /*) ;; *) PREFIX="$PWD/$PREFIX" ;; esac
PREFIX=${PREFIX%/}
case "$PREFIX" in ""|/usr|/usr/local|/opt|"$HOME") die "refusing to use '$PREFIX' as prefix: it is replaced as a whole" ;; esac
[ -f "$PATCH_FILE" ] || die "missing $PATCH_FILE"

# ---------------------------------------------------------------- dependencies
MISSING=""
need() { case " $MISSING " in *" $1 "*) ;; *) MISSING="$MISSING $1" ;; esac; }

# tool:package
for tp in gcc:gcc cmake:cmake ninja:ninja-build pkg-config:pkgconf-pkg-config \
          patch:patch curl:curl tar:tar sha256sum:coreutils; do
	command -v "${tp%%:*}" >/dev/null 2>&1 || need "${tp#*:}"
done

if command -v pkg-config >/dev/null 2>&1; then
	# pkg-config module:package
	for mp in \
		openssl:openssl-devel zlib:zlib-devel \
		x11:libX11-devel xext:libXext-devel xcursor:libXcursor-devel xi:libXi-devel \
		xinerama:libXinerama-devel xrandr:libXrandr-devel xrender:libXrender-devel \
		xfixes:libXfixes-devel xv:libXv-devel xkbfile:libxkbfile-devel \
		libpulse:pulseaudio-libs-devel alsa:alsa-lib-devel \
		openh264:openh264-devel cairo:cairo-devel libjpeg:libjpeg-turbo-devel \
		libpng:libpng-devel libwebp:libwebp-devel \
		fdk-aac:fdk-aac-free-devel opus:opus-devel soxr:soxr-devel \
		fuse3:fuse3-devel krb5:krb5-devel json-c:json-c-devel icu-uc:libicu-devel \
		liburiparser:uriparser-devel libpcsclite:pcsc-lite-devel libsystemd:systemd-devel; do
		pkg-config --exists "${mp%%:*}" 2>/dev/null || need "${mp#*:}"
	done
fi

# header:package, for libraries without a pkg-config file
# (looked up where cmake and the compiler will look)
INCDIRS="/usr/include:${CMAKE_INCLUDE_PATH:-}:${CPATH:-}:${C_INCLUDE_PATH:-}"
for d in $(printf %s "${CMAKE_PREFIX_PATH:-}" | tr ':;' '  '); do INCDIRS="$INCDIRS:$d/include"; done
have_header() {
	local d rc=1 IFS=':;'
	for d in $INCDIRS; do
		if [ -n "$d" ] && [ -f "$d/$1" ]; then rc=0; break; fi
	done
	return $rc
}
for hp in gsm/gsm.h:gsm-devel lame/lame.h:lame-devel cups/cups.h:cups-devel; do
	have_header "${hp%%:*}" || need "${hp#*:}"
done

if [ -n "$MISSING" ]; then
	echo "build.sh: error: missing build dependencies. Install them with:" >&2
	echo >&2
	echo "    sudo dnf install$MISSING" >&2
	echo >&2
	exit 1
fi

# ---------------------------------------------------------------------- build
WORK=$(mktemp -d "${TMPDIR:-/tmp}/winlink-freerdp.XXXXXX")
NEW="$PREFIX.new.$$"
OLD="$PREFIX.old.$$"
LOG="${TMPDIR:-/tmp}/winlink-freerdp-build.$$.log"
cleanup() {
	rc=$?
	rm -rf "$WORK" "$NEW"
	# a failed swap must not lose the previous install
	if [ -d "$OLD" ]; then
		if [ -e "$PREFIX" ]; then rm -rf "$OLD"; else mv "$OLD" "$PREFIX"; fi
	fi
	if [ $rc -ne 0 ]; then
		[ -f "$LOG" ] && echo "build.sh: FAILED, log: $LOG" >&2
	else
		rm -f "$LOG"
	fi
	exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
: > "$LOG"

run() { # run quietly, show the tail of the log on failure
	what=$1; shift
	say "$what"
	if ! "$@" >>"$LOG" 2>&1; then
		tail -n 40 "$LOG" >&2
		die "$what failed"
	fi
}

TARBALL="$WORK/freerdp-$VERSION.tar.gz"
if [ -n "${WINLINK_FREERDP_TARBALL:-}" ]; then
	cp "$WINLINK_FREERDP_TARBALL" "$TARBALL"
else
	run "downloading FreeRDP $VERSION" curl -fL --retry 3 -o "$TARBALL" "$TARBALL_URL"
fi
echo "$TARBALL_SHA256  $TARBALL" | sha256sum -c - >>"$LOG" 2>&1 ||
	die "sha256 mismatch for the FreeRDP $VERSION tarball (expected $TARBALL_SHA256)"

mkdir "$WORK/src" "$WORK/build" "$WORK/dest"
run "unpacking" tar -xzf "$TARBALL" -C "$WORK/src" --strip-components=1
run "applying rail-geometry.patch" patch -d "$WORK/src" -p1 --no-backup-if-mismatch -i "$PATCH_FILE"

# Client-only build of the X11 client. Feature switches follow the Fedora
# package (see `xfreerdp --buildconfig`) except for what winlink never uses:
# servers/proxy/shadow, SDL and Wayland clients, tools, tests, man pages,
# USB redirection, AV1 and the Microsoft SSO broker.
run "configuring" cmake -S "$WORK/src" -B "$WORK/build" -G Ninja \
	-DCMAKE_BUILD_TYPE=Release \
	-DCMAKE_C_FLAGS="-O2 -g1 -fno-omit-frame-pointer${CFLAGS:+ $CFLAGS}" \
	-DCMAKE_INSTALL_PREFIX="$PREFIX" \
	-DCMAKE_INSTALL_LIBDIR=lib \
	-DCMAKE_SKIP_RPATH=OFF -DCMAKE_SKIP_INSTALL_RPATH=OFF \
	-DBUILD_TESTING=OFF \
	-DWITH_CCACHE=OFF \
	-DWITH_CLANG_FORMAT=OFF \
	-DWITH_MANPAGES=OFF \
	-DWITH_SAMPLE=OFF \
	-DWITH_SERVER=OFF \
	-DWITH_SHADOW=OFF \
	-DWITH_PROXY=OFF \
	-DWITH_PLATFORM_SERVER=OFF \
	-DWITH_RDTK=OFF \
	-DWITH_WINPR_TOOLS=OFF \
	-DWITH_CLIENT=ON \
	-DWITH_CLIENT_SDL=OFF \
	-DWITH_WAYLAND=OFF \
	-DWITH_X11=ON \
	-DWITH_XCURSOR=ON -DWITH_XEXT=ON -DWITH_XFIXES=ON -DWITH_XI=ON \
	-DWITH_XINERAMA=ON -DWITH_XRANDR=ON -DWITH_XRENDER=ON -DWITH_XV=ON \
	-DWITH_CHANNELS=ON \
	-DWITH_CLIENT_CHANNELS=ON \
	-DCHANNEL_URBDRC=OFF \
	-DWITH_OPENH264=ON \
	-DWITH_GFX_AV1=OFF \
	-DWITH_FFMPEG=OFF -DWITH_DSP_FFMPEG=OFF -DWITH_VIDEO_FFMPEG=OFF -DWITH_SWSCALE=OFF \
	-DWITH_CAIRO=ON \
	-DWITH_JPEG=ON \
	-DWINPR_UTILS_IMAGE_PNG=ON -DWINPR_UTILS_IMAGE_JPEG=ON -DWINPR_UTILS_IMAGE_WEBP=ON \
	-DWITH_PULSE=ON \
	-DWITH_ALSA=ON \
	-DWITH_OSS=ON \
	-DWITH_FDK_AAC=ON -DWITH_OPUS=ON -DWITH_SOXR=ON -DWITH_GSM=ON -DWITH_LAME=ON \
	-DWITH_FUSE=ON \
	-DWITH_CUPS=ON \
	-DWITH_PCSC=ON \
	-DWITH_PKCS11=ON \
	-DWITH_KRB5=ON \
	-DWITH_SYSTEMD=ON \
	-DWITH_URIPARSER=ON \
	-DWITH_JSONC_REQUIRED=ON \
	-DWITH_SSO_MIB=OFF \
	-DWITH_TIMEZONE_ICU=OFF -DWITH_TIMEZONE_COMPILED=OFF \
	-DWITH_VERBOSE_WINPR_ASSERT=OFF \
	-DWITH_KEYBOARD_LAYOUT_FROM_FILE=ON -DWITH_TIMEZONE_FROM_FILE=ON

run "building (${JOBS:-$(nproc)} jobs)" cmake --build "$WORK/build" -j "${JOBS:-$(nproc)}"
run "installing to staging" env DESTDIR="$WORK/dest" cmake --install "$WORK/build"

[ -x "$WORK/dest$PREFIX/bin/xfreerdp" ] || die "the build produced no bin/xfreerdp"

# Stage next to the final location (same filesystem), check, then swap.
mkdir -p "$(dirname "$PREFIX")"
rm -rf "$NEW"
cp -a "$WORK/dest$PREFIX" "$NEW"

"$NEW/bin/xfreerdp" --version >>"$LOG" 2>&1 || { tail -n 5 "$LOG" >&2; die "staged xfreerdp does not run"; }
if env -u LD_LIBRARY_PATH ldd "$NEW/bin/xfreerdp" | tee -a "$LOG" | grep -q 'not found'; then
	env -u LD_LIBRARY_PATH ldd "$NEW/bin/xfreerdp" | grep 'not found' >&2
	die "staged xfreerdp has unresolved libraries"
fi
# ldd shows the RPATH-resolved path unnormalised (<prefix>/bin/../lib/...)
OWN=$(env -u LD_LIBRARY_PATH ldd "$NEW/bin/xfreerdp" | awk '$1 ~ /^libfreerdp3\.so/ { print $3 }')
case "$(realpath -- "${OWN:-/nonexistent}" 2>/dev/null)" in
	"$(realpath -- "$NEW")"/lib/*) ;;
	*) die "staged xfreerdp does not pick up its own libfreerdp (RPATH)" ;;
esac

if [ -e "$PREFIX" ]; then mv "$PREFIX" "$OLD"; fi
mv "$NEW" "$PREFIX"
rm -rf "$OLD"

say "installed: $PREFIX/bin/xfreerdp"
"$PREFIX/bin/xfreerdp" --version
