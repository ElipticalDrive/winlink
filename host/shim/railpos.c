/* railpos.so - LD_PRELOAD shim for xfreerdp in RemoteApp (RAIL) mode.
 *
 * xfreerdp creates each RAIL window at the position Windows gave it, but maps
 * it without a position hint in WM_NORMAL_HINTS, so the window manager places
 * it somewhere else.  xfreerdp then reports that placement back to Windows as
 * a window move - once per ConfigureNotify/FocusIn until the server answers,
 * several identical moves within a few milliseconds of the window's creation.
 * Windows mishandles that burst for classic dialogs (the child controls end up
 * displaced by a multiple of the move and the dialog looks blank), and the
 * dialog is first painted at the Windows position and jumps a moment later.
 *
 * The shim sets the PPosition flag before a top-level window is mapped, which
 * tells the window manager to keep the position the window already has: no
 * re-placement, no move burst.  Windows the user moves later are unaffected.
 *
 * It also removes the minimum size from the hints, which stock xfreerdp gets
 * wrong (see XSetWMNormalHints below).  A patched xfreerdp (FreeRDP PR #13963)
 * computes the size hints correctly and sets minimum == maximum for windows
 * without a sizing border, so that the window manager treats them as fixed
 * size; there the minimum has to stay.  WINLINK_RAILPOS_KEEP_MINSIZE=1 in the
 * environment (read once; unset, empty or 0 = strip) leaves it alone.
 *
 * Build: cc -shared -fPIC -O2 -o railpos.so railpos.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>

/* WINLINK_RAILPOS_KEEP_MINSIZE, read on first use. */
static int keep_min_size(void)
{
	static int keep = -1;

	if (keep < 0) {
		const char *v = getenv("WINLINK_RAILPOS_KEEP_MINSIZE");

		keep = v && *v && !(v[0] == '0' && !v[1]);
	}
	return keep;
}

static void add_position_hint(Display *dpy, Window w)
{
	XSizeHints hints = { 0 };
	long supplied = 0;

	if (!XGetWMNormalHints(dpy, w, &hints, &supplied))
		hints.flags = 0;
	if (hints.flags & (PPosition | USPosition))
		return;
	hints.flags |= PPosition;
	XSetWMNormalHints(dpy, w, &hints);
}

int XMapWindow(Display *dpy, Window w)
{
	static int (*real)(Display *, Window);

	if (!real)
		real = (int (*)(Display *, Window))dlsym(RTLD_NEXT, "XMapWindow");
	add_position_hint(dpy, w);
	return real(dpy, w);
}

/* xfreerdp's xf_ShowWindow maps RAIL windows with XMapRaised, so hook that too. */
int XMapRaised(Display *dpy, Window w)
{
	static int (*real)(Display *, Window);

	if (!real)
		real = (int (*)(Display *, Window))dlsym(RTLD_NEXT, "XMapRaised");
	add_position_hint(dpy, w);
	return real(dpy, w);
}

/* xfreerdp rewrites the hints when Windows sends min/max sizes; keep the flag.
 *
 * Drop the minimum size on the way, unless WINLINK_RAILPOS_KEEP_MINSIZE says the
 * client's size hints are right: stock xfreerdp passes Windows' minimum tracking
 * size on as PMinSize, but a fixed-size dialog can be narrower than that (a
 * MessageBox frame of 122 px against a minimum of 136).  The window manager
 * then holds the X window at the minimum, xfreerdp sees a size that differs
 * from the server's on every ConfigureNotify and re-sends a window move each
 * time, and the dialog creeps across the screen.  Windows enforces its own
 * minimum anyway. */
void XSetWMNormalHints(Display *dpy, Window w, XSizeHints *hints)
{
	static void (*real)(Display *, Window, XSizeHints *);

	if (!real)
		real = (void (*)(Display *, Window, XSizeHints *))dlsym(RTLD_NEXT, "XSetWMNormalHints");
	if (hints && !(hints->flags & USPosition))
		hints->flags |= PPosition;
	if (hints && (hints->flags & PMinSize) && !keep_min_size()) {
		hints->flags &= ~PMinSize;
		hints->min_width = hints->min_height = 0;
	}
	real(dpy, w, hints);
}
