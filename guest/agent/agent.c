/* winlink guest agent: line-based TCP control server running in the user's session. */
#define COBJMACROS
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <wtsapi32.h>
#include <shellapi.h>
#include <dwmapi.h>
#include <objbase.h>
#include <oleauto.h>
#include <shlwapi.h>
#include <initguid.h>
#include <mmdeviceapi.h>
#include <audiopolicy.h>
#include <uiautomationclient.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <stdint.h>
#include <wchar.h>

#define AGENT_VERSION "1.6"
#ifndef DWMWA_EXTENDED_FRAME_BOUNDS
#define DWMWA_EXTENDED_FRAME_BOUNDS 9
#endif
#ifndef DWMWA_CLOAKED
#define DWMWA_CLOAKED 13
#endif

#define MAX_LINE (768u * 1024u * 1024u)

/* ------------------------------------------------------------ globals */
static wchar_t g_exe[MAX_PATH * 2];
static wchar_t g_dir[MAX_PATH * 2]; /* no trailing backslash */
static int g_port = 47700;
static SOCKET g_listen = INVALID_SOCKET;
static HANDLE g_mutex = NULL;
static CRITICAL_SECTION g_logcs;

/* ------------------------------------------------------------ logging */
static void logf_(const char *fmt, ...)
{
    wchar_t path[MAX_PATH * 2 + 32];
    char msg[1024];
    va_list ap;
    SYSTEMTIME st;
    FILE *f;
    long sz;

    va_start(ap, fmt);
    vsnprintf(msg, sizeof msg, fmt, ap);
    va_end(ap);
    GetLocalTime(&st);
    EnterCriticalSection(&g_logcs);
    _snwprintf(path, sizeof path / sizeof path[0], L"%ls\\agent.log", g_dir);
    f = _wfopen(path, L"ab");
    if (f) {
        fseek(f, 0, SEEK_END);
        sz = ftell(f);
        if (sz > 1024 * 1024) {
            fclose(f);
            f = _wfopen(path, L"wb");
        }
    }
    if (f) {
        fprintf(f, "%04d-%02d-%02d %02d:%02d:%02d [%lu] %s\r\n", st.wYear, st.wMonth, st.wDay,
                st.wHour, st.wMinute, st.wSecond, GetCurrentThreadId(), msg);
        fclose(f);
    }
    LeaveCriticalSection(&g_logcs);
}
#define LOG(...) logf_(__VA_ARGS__)

/* ------------------------------------------------------------ buffer */
typedef struct { char *p; size_t n, cap; } Buf;

static int b_reserve(Buf *b, size_t extra)
{
    if (b->n + extra + 1 > b->cap) {
        size_t nc = b->cap ? b->cap : 256;
        char *np;
        while (nc < b->n + extra + 1) nc *= 2;
        np = (char *)realloc(b->p, nc);
        if (!np) return 0;
        b->p = np;
        b->cap = nc;
    }
    return 1;
}
static void b_add(Buf *b, const char *s, size_t len)
{
    if (!b_reserve(b, len)) return;
    memcpy(b->p + b->n, s, len);
    b->n += len;
    b->p[b->n] = 0;
}
static void b_cat(Buf *b, const char *s) { b_add(b, s, strlen(s)); }
static void b_printf(Buf *b, const char *fmt, ...)
{
    char tmp[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(tmp, sizeof tmp, fmt, ap);
    va_end(ap);
    b_cat(b, tmp);
}
/* append JSON string literal from UTF-8 bytes */
static void b_jutf8(Buf *b, const char *s, size_t len)
{
    size_t i;
    b_add(b, "\"", 1);
    for (i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"') b_add(b, "\\\"", 2);
        else if (c == '\\') b_add(b, "\\\\", 2);
        else if (c == '\n') b_add(b, "\\n", 2);
        else if (c == '\r') b_add(b, "\\r", 2);
        else if (c == '\t') b_add(b, "\\t", 2);
        else if (c < 0x20 || c == 0x7f) {
            char t[8];
            snprintf(t, sizeof t, "\\u%04x", c);
            b_add(b, t, 6);
        } else b_add(b, (const char *)&c, 1);
    }
    b_add(b, "\"", 1);
}
/* append JSON string from UTF-16 (len in wchar_t, or -1 for NUL-terminated) */
static void b_jw(Buf *b, const wchar_t *w, int len)
{
    int n;
    char *u;
    if (!w) w = L"";
    if (len < 0) len = (int)wcslen(w);
    if (len == 0) { b_cat(b, "\"\""); return; }
    n = WideCharToMultiByte(CP_UTF8, 0, w, len, NULL, 0, NULL, NULL);
    if (n <= 0) { b_cat(b, "\"\""); return; }
    u = (char *)malloc((size_t)n);
    if (!u) { b_cat(b, "\"\""); return; }
    WideCharToMultiByte(CP_UTF8, 0, w, len, u, n, NULL, NULL);
    b_jutf8(b, u, (size_t)n);
    free(u);
}

/* ------------------------------------------------------------ utils */
static wchar_t *utf8_to_w(const char *s)
{
    int n = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
    wchar_t *w;
    if (n <= 0) return (wchar_t *)calloc(1, sizeof(wchar_t));
    w = (wchar_t *)malloc((size_t)n * sizeof(wchar_t));
    if (!w) return NULL;
    MultiByteToWideChar(CP_UTF8, 0, s, -1, w, n);
    return w;
}

static int b64val(int c)
{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+' || c == '-') return 62;
    if (c == '/' || c == '_') return 63;
    return -1;
}
/* returns malloc'd bytes, *outlen set; NULL on invalid */
static unsigned char *b64dec(const char *s, size_t *outlen)
{
    size_t len = strlen(s), i, o = 0;
    unsigned char *out = (unsigned char *)malloc(len / 4 * 3 + 4);
    unsigned acc = 0;
    int bits = 0;
    if (!out) return NULL;
    for (i = 0; i < len; i++) {
        int v;
        if (s[i] == '=' || s[i] == '\r' || s[i] == '\n' || s[i] == ' ') continue;
        v = b64val((unsigned char)s[i]);
        if (v < 0) { free(out); return NULL; }
        acc = (acc << 6) | (unsigned)v;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out[o++] = (unsigned char)((acc >> bits) & 0xff);
        }
    }
    *outlen = o;
    return out;
}

static void trim_ascii(char *s)
{
    size_t n = strlen(s), a = 0;
    while (n > 0 && (unsigned char)s[n - 1] <= ' ') s[--n] = 0;
    while (s[a] && (unsigned char)s[a] <= ' ') a++;
    if (a) memmove(s, s + a, strlen(s + a) + 1);
}

static int load_token(char *out, size_t cap)
{
    wchar_t path[MAX_PATH * 2 + 16];
    FILE *f;
    size_t n;
    _snwprintf(path, sizeof path / sizeof path[0], L"%ls\\token", g_dir);
    f = _wfopen(path, L"rb");
    if (!f) return 0;
    n = fread(out, 1, cap - 1, f);
    fclose(f);
    out[n] = 0;
    if (n >= 3 && (unsigned char)out[0] == 0xEF && (unsigned char)out[1] == 0xBB && (unsigned char)out[2] == 0xBF)
        memmove(out, out + 3, strlen(out + 3) + 1);
    trim_ascii(out);
    return out[0] != 0;
}

static int write_file(const wchar_t *path, const void *data, size_t len)
{
    HANDLE h = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    const char *p = (const char *)data;
    if (h == INVALID_HANDLE_VALUE) return 0;
    while (len) {
        DWORD chunk = len > (1u << 24) ? (1u << 24) : (DWORD)len, w = 0;
        if (!WriteFile(h, p, chunk, &w, NULL) || w == 0) { CloseHandle(h); return 0; }
        p += w;
        len -= w;
    }
    CloseHandle(h);
    return 1;
}

/* ------------------------------------------------------------ HWND helpers */
static HWND parse_hwnd(const char *s)
{
    unsigned long v = strtoul(s, NULL, 10);
    return (HWND)(LONG_PTR)(LONG)(unsigned)v;
}
static unsigned hwnd_u(HWND h) { return (unsigned)(ULONG_PTR)h; }

typedef LONG (WINAPI *PFN_GetAUMID)(HANDLE, UINT32 *, PWSTR);
static PFN_GetAUMID p_GetAUMID;

static int proc_exe(DWORD pid, wchar_t *out, DWORD cap)
{
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    DWORD n = cap;
    BOOL ok;
    out[0] = 0;
    if (!h) return 0;
    ok = QueryFullProcessImageNameW(h, 0, out, &n);
    CloseHandle(h);
    if (!ok) out[0] = 0;
    return ok;
}
static void proc_aumid(DWORD pid, wchar_t *out, UINT32 cap)
{
    HANDLE h;
    UINT32 n = cap;
    out[0] = 0;
    if (!p_GetAUMID) return;
    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return;
    if (p_GetAUMID(h, &n, out) != ERROR_SUCCESS) out[0] = 0;
    CloseHandle(h);
}

typedef struct { HWND host; DWORD hostpid; DWORD found; } ChildSearch;
static BOOL CALLBACK child_cb(HWND h, LPARAM lp)
{
    ChildSearch *cs = (ChildSearch *)lp;
    DWORD pid = 0;
    GetWindowThreadProcessId(h, &pid);
    if (pid && pid != cs->hostpid) { cs->found = pid; return FALSE; }
    return TRUE;
}

typedef struct { Buf *b; int count; } EnumCtx;

static void emit_window(Buf *b, HWND h)
{
    wchar_t exe[MAX_PATH * 2], title[1024], cls[256], aumid[512], hostexe[MAX_PATH * 2];
    DWORD pid = 0;
    RECT r, fr;
    int state;
    DWORD cloaked = 0;
    HWND owner;
    const wchar_t *base;

    GetWindowThreadProcessId(h, &pid);
    GetWindowRect(h, &r);
    if (FAILED(DwmGetWindowAttribute(h, DWMWA_EXTENDED_FRAME_BOUNDS, &fr, sizeof fr))) fr = r;
    DwmGetWindowAttribute(h, DWMWA_CLOAKED, &cloaked, sizeof cloaked);
    title[0] = 0;
    GetWindowTextW(h, title, 1024);
    cls[0] = 0;
    GetClassNameW(h, cls, 256);
    proc_exe(pid, exe, MAX_PATH * 2);

    base = wcsrchr(exe, L'\\');
    base = base ? base + 1 : exe;
    if (_wcsicmp(base, L"ApplicationFrameHost.exe") == 0) {
        ChildSearch cs;
        cs.host = h; cs.hostpid = pid; cs.found = 0;
        EnumChildWindows(h, child_cb, (LPARAM)&cs);
        if (cs.found) {
            pid = cs.found;
            proc_exe(pid, hostexe, MAX_PATH * 2);
            wcscpy(exe, hostexe);
        }
    }
    proc_aumid(pid, aumid, 512);

    if (IsIconic(h)) state = 1;
    else if (IsZoomed(h)) state = 2;
    else state = 0;
    owner = GetWindow(h, GW_OWNER);

    b_printf(b, "{\"hwnd\":%u,\"pid\":%lu,\"exe\":", hwnd_u(h), (unsigned long)pid);
    b_jw(b, exe, -1);
    b_cat(b, ",\"title\":"); b_jw(b, title, -1);
    b_cat(b, ",\"class\":"); b_jw(b, cls, -1);
    b_printf(b, ",\"x\":%ld,\"y\":%ld,\"w\":%ld,\"h\":%ld", r.left, r.top, r.right - r.left, r.bottom - r.top);
    b_printf(b, ",\"fx\":%ld,\"fy\":%ld,\"fw\":%ld,\"fh\":%ld", fr.left, fr.top, fr.right - fr.left, fr.bottom - fr.top);
    b_printf(b, ",\"state\":\"%s\"", state == 1 ? "minimized" : state == 2 ? "maximized" : "normal");
    b_printf(b, ",\"style\":%lu,\"exstyle\":%lu,\"owner\":%u,\"cloaked\":%s,\"aumid\":",
             (unsigned long)GetWindowLongW(h, GWL_STYLE), (unsigned long)GetWindowLongW(h, GWL_EXSTYLE),
             hwnd_u(owner), cloaked ? "true" : "false");
    b_jw(b, aumid, -1);
    b_cat(b, "}");
}

static BOOL CALLBACK enum_cb(HWND h, LPARAM lp)
{
    EnumCtx *c = (EnumCtx *)lp;
    if (!IsWindowVisible(h)) return TRUE;
    if (c->count++) b_cat(c->b, ",");
    emit_window(c->b, h);
    return TRUE;
}

/* ------------------------------------------------------------ process capture */
/* Runs cmdline hidden, captures stdout+stderr into out. Returns 1 on success (started). */
static int run_capture(const wchar_t *cmdline, DWORD timeout_ms, Buf *out, DWORD *code, int *timedout)
{
    SECURITY_ATTRIBUTES sa;
    HANDLE rd = NULL, wr = NULL, nul;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    wchar_t *cl;
    DWORD start = GetTickCount();
    BOOL ok;
    char tmp[16384];

    *code = (DWORD)-1;
    *timedout = 0;
    memset(&sa, 0, sizeof sa);
    sa.nLength = sizeof sa;
    sa.bInheritHandle = TRUE;
    if (!CreatePipe(&rd, &wr, &sa, 0)) return 0;
    SetHandleInformation(rd, HANDLE_FLAG_INHERIT, 0);
    nul = CreateFileW(L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, 0, NULL);

    memset(&si, 0, sizeof si);
    si.cb = sizeof si;
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    si.hStdInput = nul != INVALID_HANDLE_VALUE ? nul : NULL;
    si.hStdOutput = wr;
    si.hStdError = wr;
    memset(&pi, 0, sizeof pi);

    cl = _wcsdup(cmdline);
    if (!cl) { CloseHandle(rd); CloseHandle(wr); if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul); return 0; }
    ok = CreateProcessW(NULL, cl, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi);
    free(cl);
    CloseHandle(wr);
    if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);
    if (!ok) { CloseHandle(rd); return 0; }
    CloseHandle(pi.hThread);

    for (;;) {
        DWORD avail = 0, got = 0;
        int exited = (WaitForSingleObject(pi.hProcess, 0) == WAIT_OBJECT_0);
        /* drain */
        while (PeekNamedPipe(rd, NULL, 0, NULL, &avail, NULL) && avail > 0) {
            if (!ReadFile(rd, tmp, sizeof tmp, &got, NULL) || got == 0) break;
            b_add(out, tmp, got);
        }
        if (exited) break;
        if (GetTickCount() - start > timeout_ms) {
            TerminateProcess(pi.hProcess, 1);
            *timedout = 1;
            WaitForSingleObject(pi.hProcess, 5000);
            break;
        }
        Sleep(15);
    }
    GetExitCodeProcess(pi.hProcess, code);
    CloseHandle(pi.hProcess);
    CloseHandle(rd);
    return 1;
}

/* ------------------------------------------------------------ replies */
static int send_all(SOCKET s, const char *p, size_t len)
{
    while (len) {
        int chunk = len > (1u << 20) ? (1 << 20) : (int)len;
        int n = send(s, p, chunk, 0);
        if (n <= 0) return 0;
        p += n;
        len -= (size_t)n;
    }
    return 1;
}
static int reply_buf(SOCKET s, Buf *b)
{
    b_add(b, "\n", 1);
    return send_all(s, b->p, b->n);
}
static int reply_err(SOCKET s, const char *msg)
{
    Buf b = {0};
    int r;
    b_cat(&b, "{\"ok\":false,\"error\":");
    b_jutf8(&b, msg, strlen(msg));
    b_cat(&b, "}");
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}
static int reply_lit(SOCKET s, const char *lit)
{
    Buf b = {0};
    int r;
    b_cat(&b, lit);
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

/* ------------------------------------------------------------ self update / restart */
static void release_for_restart(void)
{
    if (g_listen != INVALID_SOCKET) { closesocket(g_listen); g_listen = INVALID_SOCKET; }
    if (g_mutex) { CloseHandle(g_mutex); g_mutex = NULL; }
}

static int cmd_selfupdate(SOCKET s, char **f, int nf)
{
    unsigned char *data;
    size_t len = 0;
    wchar_t pn[MAX_PATH * 2 + 32], po[MAX_PATH * 2 + 32], pe[MAX_PATH * 2 + 32];
    wchar_t cl[MAX_PATH * 2 + 64];
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;

    if (nf < 3) return reply_err(s, "args");
    data = b64dec(f[2], &len);
    if (!data || len < 1024) { free(data); return reply_err(s, "badpayload"); }
    _snwprintf(pn, sizeof pn / sizeof pn[0], L"%ls\\winlink-agent.new", g_dir);
    _snwprintf(po, sizeof po / sizeof po[0], L"%ls\\winlink-agent.old", g_dir);
    wcscpy(pe, g_exe);
    if (!write_file(pn, data, len)) { free(data); return reply_err(s, "write"); }
    free(data);
    DeleteFileW(po);
    if (!MoveFileExW(pe, po, MOVEFILE_REPLACE_EXISTING)) {
        DeleteFileW(pn);
        return reply_err(s, "rename-old");
    }
    if (!MoveFileExW(pn, pe, MOVEFILE_REPLACE_EXISTING)) {
        MoveFileExW(po, pe, MOVEFILE_REPLACE_EXISTING); /* roll back */
        return reply_err(s, "rename-new");
    }
    reply_lit(s, "{\"ok\":true}");
    LOG("selfupdate: restarting");
    release_for_restart();
    _snwprintf(cl, sizeof cl / sizeof cl[0], L"\"%ls\" --port %d --restart", pe, g_port);
    memset(&si, 0, sizeof si);
    si.cb = sizeof si;
    memset(&pi, 0, sizeof pi);
    if (CreateProcessW(pe, cl, NULL, NULL, FALSE, 0, NULL, g_dir, &si, &pi)) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
    } else LOG("selfupdate: spawn failed %lu", GetLastError());
    ExitProcess(0);
    return 0;
}

/* ------------------------------------------------------------ commands */
static int cmd_ping(SOCKET s)
{
    Buf b = {0};
    wchar_t user[256];
    DWORD un = 256, sid = 0;
    FILETIME ft;
    unsigned long long ms;
    int r;
    /* UTC clock in ms since 1970: the host compares it with its own after a sleep */
    GetSystemTimeAsFileTime(&ft);
    ms = ((((unsigned long long)ft.dwHighDateTime << 32) | ft.dwLowDateTime) - 116444736000000000ULL) / 10000ULL;
    if (!GetUserNameW(user, &un)) user[0] = 0;
    ProcessIdToSessionId(GetCurrentProcessId(), &sid);
    b_printf(&b, "{\"ok\":true,\"version\":\"%s\",\"pid\":%lu,\"session\":%lu,\"user\":", AGENT_VERSION,
             (unsigned long)GetCurrentProcessId(), (unsigned long)sid);
    b_jw(&b, user, -1);
    b_printf(&b, ",\"remote\":%s,\"time\":%llu}", GetSystemMetrics(SM_REMOTESESSION) ? "true" : "false", ms);
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

static int cmd_list(SOCKET s)
{
    Buf b = {0};
    EnumCtx c;
    int r;
    b_printf(&b, "{\"ok\":true,\"foreground\":%u,\"windows\":[", hwnd_u(GetForegroundWindow()));
    c.b = &b; c.count = 0;
    EnumWindows(enum_cb, (LPARAM)&c);
    b_cat(&b, "]}");
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

static int cmd_launch(SOCKET s, char **f, int nf)
{
    SHELLEXECUTEINFOW sei;
    wchar_t *target, *args = NULL, *cwd = NULL;
    Buf b = {0};
    int r;
    DWORD pid = 0;
    if (nf < 3 || !f[2][0]) return reply_err(s, "args");
    target = utf8_to_w(f[2]);
    if (nf > 3 && f[3][0]) args = utf8_to_w(f[3]);
    if (nf > 4 && f[4][0]) cwd = utf8_to_w(f[4]);
    memset(&sei, 0, sizeof sei);
    sei.cbSize = sizeof sei;
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_FLAG_NO_UI | SEE_MASK_NOASYNC;
    sei.lpFile = target;
    sei.lpParameters = args;
    sei.lpDirectory = cwd;
    sei.nShow = SW_SHOWNORMAL;
    if (!ShellExecuteExW(&sei)) {
        char m[64];
        snprintf(m, sizeof m, "launch failed (%lu)", GetLastError());
        free(target); free(args); free(cwd);
        return reply_err(s, m);
    }
    if (sei.hProcess) { pid = GetProcessId(sei.hProcess); CloseHandle(sei.hProcess); }
    free(target); free(args); free(cwd);
    b_printf(&b, "{\"ok\":true,\"pid\":%lu}", (unsigned long)pid);
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

static int cmd_move(SOCKET s, HWND h, char **f, int nf)
{
    int x, y, w, ht;
    if (nf < 7) return reply_err(s, "args");
    x = atoi(f[3]); y = atoi(f[4]); w = atoi(f[5]); ht = atoi(f[6]);
    if (IsIconic(h) || IsZoomed(h)) ShowWindow(h, SW_RESTORE);
    if (!SetWindowPos(h, NULL, x, y, w, ht, SWP_NOZORDER | SWP_NOACTIVATE)) {
        char m[64];
        snprintf(m, sizeof m, "setwindowpos failed (%lu)", GetLastError());
        return reply_err(s, m);
    }
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_show(SOCKET s, HWND h, char **f, int nf)
{
    int sw;
    if (nf < 4) return reply_err(s, "args");
    if (!strcmp(f[3], "minimize")) sw = SW_MINIMIZE;
    else if (!strcmp(f[3], "restore")) sw = SW_RESTORE;
    else if (!strcmp(f[3], "maximize")) sw = SW_MAXIMIZE;
    else if (!strcmp(f[3], "hide")) sw = SW_HIDE;
    else if (!strcmp(f[3], "show")) sw = SW_SHOW;
    else return reply_err(s, "badaction");
    ShowWindowAsync(h, sw);
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_activate(SOCKET s, HWND h)
{
    HWND fg = GetForegroundWindow();
    DWORD fgt = fg ? GetWindowThreadProcessId(fg, NULL) : 0;
    DWORD me = GetCurrentThreadId();
    DWORD tgt = GetWindowThreadProcessId(h, NULL);
    BOOL ok;
    int attached = 0, attached2 = 0;
    if (IsIconic(h)) ShowWindow(h, SW_RESTORE);
    if (fgt && fgt != me) attached = AttachThreadInput(me, fgt, TRUE);
    if (tgt && tgt != me && tgt != fgt) attached2 = AttachThreadInput(me, tgt, TRUE);
    keybd_event(0, 0, 0, 0); /* harmless input event helps foreground permission */
    BringWindowToTop(h);
    ok = SetForegroundWindow(h);
    if (attached) AttachThreadInput(me, fgt, FALSE);
    if (attached2) AttachThreadInput(me, tgt, FALSE);
    if (!ok && GetForegroundWindow() != h) return reply_err(s, "activate failed");
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_refresh(SOCKET s, HWND h)
{
    int sw = SW_SHOWNA;
    if (IsIconic(h)) sw = SW_SHOWMINNOACTIVE;
    else if (IsZoomed(h)) sw = SW_SHOWMAXIMIZED;
    ShowWindow(h, SW_HIDE);
    Sleep(150);
    if (IsWindow(h)) {
        ShowWindow(h, sw);
        RedrawWindow(h, NULL, NULL, RDW_INVALIDATE | RDW_FRAME | RDW_ALLCHILDREN);
    }
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_relayout(SOCKET s, HWND h)
{
    if (!SetWindowPos(h, 0, 0, 0, 0, 0,
                      SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)) {
        LOG("relayout: SetWindowPos failed %lu", GetLastError());
        return reply_err(s, "setwindowpos");
    }
    RedrawWindow(h, NULL, NULL, RDW_INVALIDATE | RDW_FRAME | RDW_ERASE | RDW_ALLCHILDREN);
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_settitle(SOCKET s, HWND h, char **f, int nf)
{
    wchar_t *t;
    if (nf < 4) return reply_err(s, "args");
    t = utf8_to_w(f[3]);
    SetWindowTextW(h, t ? t : L"");
    free(t);
    return reply_lit(s, "{\"ok\":true}");
}

static int cmd_apps(SOCKET s)
{
    wchar_t cl[MAX_PATH * 2 + 200];
    Buf out = {0}, b = {0};
    DWORD code;
    int to, r;
    char *p;
    size_t n;
    _snwprintf(cl, sizeof cl / sizeof cl[0],
               L"powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"%ls\\apps.ps1\"", g_dir);
    if (!run_capture(cl, 120000, &out, &code, &to)) { free(out.p); return reply_err(s, "powershell start failed"); }
    if (to) { free(out.p); return reply_err(s, "apps timeout"); }
    p = out.p ? out.p : (char *)"";
    n = out.n;
    if (n >= 3 && (unsigned char)p[0] == 0xEF && (unsigned char)p[1] == 0xBB && (unsigned char)p[2] == 0xBF) { p += 3; n -= 3; }
    while (n && (unsigned char)p[n - 1] <= ' ') n--;
    while (n && (unsigned char)*p <= ' ') { p++; n--; }
    if (n == 0 || *p != '[') {
        LOG("apps: bad output (code %lu, %lu bytes)", (unsigned long)code, (unsigned long)n);
        free(out.p);
        return reply_err(s, "apps script failed");
    }
    b_cat(&b, "{\"ok\":true,\"apps\":");
    b_add(&b, p, n);
    b_cat(&b, "}");
    free(out.p);
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

static int cmd_put(SOCKET s, char **f, int nf)
{
    unsigned char *data;
    size_t len = 0;
    wchar_t *name, path[MAX_PATH * 2 + 300];
    int ok;
    if (nf < 4) return reply_err(s, "args");
    if (!f[2][0] || strpbrk(f[2], "\\/:") || strstr(f[2], "..") || strlen(f[2]) > 200) return reply_err(s, "badname");
    data = b64dec(f[3], &len);
    if (!data) return reply_err(s, "badpayload");
    name = utf8_to_w(f[2]);
    _snwprintf(path, sizeof path / sizeof path[0], L"%ls\\%ls", g_dir, name);
    free(name);
    ok = write_file(path, data, len);
    free(data);
    return ok ? reply_lit(s, "{\"ok\":true}") : reply_err(s, "write");
}

static int is_valid_utf8(const char *p, size_t n)
{
    return n == 0 || MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, p, (int)n, NULL, 0) > 0;
}

static int cmd_exec(SOCKET s, char **f, int nf)
{
    wchar_t *cl, *w;
    Buf out = {0}, b = {0};
    DWORD code;
    int to, r, n;
    UINT cp;
    if (nf < 3 || !f[2][0]) return reply_err(s, "args");
    cl = utf8_to_w(f[2]);
    if (!run_capture(cl, 60000, &out, &code, &to)) {
        char m[64];
        snprintf(m, sizeof m, "createprocess failed (%lu)", GetLastError());
        free(cl); free(out.p);
        return reply_err(s, m);
    }
    free(cl);
    cp = is_valid_utf8(out.p ? out.p : "", out.n) ? CP_UTF8 : CP_OEMCP;
    n = out.n ? MultiByteToWideChar(cp, 0, out.p, (int)out.n, NULL, 0) : 0;
    w = (wchar_t *)calloc((size_t)n + 1, sizeof(wchar_t));
    if (w && n > 0) MultiByteToWideChar(cp, 0, out.p, (int)out.n, w, n);
    b_printf(&b, "{\"ok\":true,\"code\":%ld,\"timeout\":%s,\"output\":", (long)code, to ? "true" : "false");
    b_jw(&b, w ? w : L"", n);
    b_cat(&b, "}");
    r = reply_buf(s, &b);
    free(w); free(out.p); free(b.p);
    return r;
}

/* ------------------------------------------------------------ audio sessions */
/* Walks every audio session of every active playback device.  With b: appends one JSON object
   per session.  With set: applies mute (0/1, -1 = keep) and volume (0..100, -1 = keep) to the
   sessions of process setpid (0 = the system sounds session).  Returns the sessions changed. */
static int audio_walk(Buf *b, int set, DWORD setpid, int mute, int volume)
{
    IMMDeviceEnumerator *en = NULL;
    IMMDeviceCollection *col = NULL;
    UINT ndev = 0, d;
    int count = 0, changed = 0;

    if (FAILED(CoCreateInstance(&CLSID_MMDeviceEnumerator, NULL, CLSCTX_ALL, &IID_IMMDeviceEnumerator, (void **)&en)))
        return -1;
    if (FAILED(IMMDeviceEnumerator_EnumAudioEndpoints(en, eRender, DEVICE_STATE_ACTIVE, &col))) {
        IMMDeviceEnumerator_Release(en);
        return -1;
    }
    IMMDeviceCollection_GetCount(col, &ndev);
    for (d = 0; d < ndev; d++) {
        IMMDevice *dev = NULL;
        IAudioSessionManager2 *mgr = NULL;
        IAudioSessionEnumerator *se = NULL;
        int nses = 0, i;
        if (FAILED(IMMDeviceCollection_Item(col, d, &dev))) continue;
        if (SUCCEEDED(IMMDevice_Activate(dev, &IID_IAudioSessionManager2, CLSCTX_ALL, NULL, (void **)&mgr))
            && SUCCEEDED(IAudioSessionManager2_GetSessionEnumerator(mgr, &se))) {
            IAudioSessionEnumerator_GetCount(se, &nses);
            for (i = 0; i < nses; i++) {
                IAudioSessionControl *ctl = NULL;
                IAudioSessionControl2 *c2 = NULL;
                ISimpleAudioVolume *vol = NULL;
                if (FAILED(IAudioSessionEnumerator_GetSession(se, i, &ctl))) continue;
                if (SUCCEEDED(IAudioSessionControl_QueryInterface(ctl, &IID_IAudioSessionControl2, (void **)&c2))
                    && SUCCEEDED(IAudioSessionControl_QueryInterface(ctl, &IID_ISimpleAudioVolume, (void **)&vol))) {
                    AudioSessionState st = AudioSessionStateInactive;
                    DWORD pid = 0;
                    BOOL m = FALSE;
                    float v = 1.0f;
                    int sys = IAudioSessionControl2_IsSystemSoundsSession(c2) == S_OK;
                    IAudioSessionControl_GetState(ctl, &st);
                    IAudioSessionControl2_GetProcessId(c2, &pid);
                    if (set && ((sys && setpid == 0) || (!sys && setpid != 0 && pid == setpid))) {
                        if (mute >= 0) ISimpleAudioVolume_SetMute(vol, mute ? TRUE : FALSE, NULL);
                        if (volume >= 0) ISimpleAudioVolume_SetMasterVolume(vol, (float)volume / 100.0f, NULL);
                        changed++;
                    }
                    ISimpleAudioVolume_GetMute(vol, &m);
                    ISimpleAudioVolume_GetMasterVolume(vol, &v);
                    if (b) {
                        wchar_t exe[MAX_PATH * 2], aumid[512];
                        exe[0] = 0; aumid[0] = 0;
                        if (!sys && pid) { proc_exe(pid, exe, MAX_PATH * 2); proc_aumid(pid, aumid, 512); }
                        if (count++) b_cat(b, ",");
                        b_printf(b, "{\"pid\":%lu,\"system\":%s,\"state\":%d,\"mute\":%s,\"volume\":%d,\"exe\":",
                                 (unsigned long)pid, sys ? "true" : "false", (int)st, m ? "true" : "false",
                                 (int)(v * 100.0f + 0.5f));
                        b_jw(b, exe, -1);
                        b_cat(b, ",\"aumid\":");
                        b_jw(b, aumid, -1);
                        b_cat(b, "}");
                    }
                }
                if (vol) ISimpleAudioVolume_Release(vol);
                if (c2) IAudioSessionControl2_Release(c2);
                IAudioSessionControl_Release(ctl);
            }
        }
        if (se) IAudioSessionEnumerator_Release(se);
        if (mgr) IAudioSessionManager2_Release(mgr);
        IMMDevice_Release(dev);
    }
    IMMDeviceCollection_Release(col);
    IMMDeviceEnumerator_Release(en);
    return changed;
}

static int cmd_audio(SOCKET s)
{
    Buf b = {0};
    int r;
    b_cat(&b, "{\"ok\":true,\"sessions\":[");
    if (audio_walk(&b, 0, 0, -1, -1) < 0) { free(b.p); return reply_err(s, "no audio device enumerator"); }
    b_cat(&b, "]}");
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

/* audioset <pid, 0 = system sounds> <mute 0|1|-1> <volume 0..100|-1> */
static int cmd_audioset(SOCKET s, char **f, int nf)
{
    Buf b = {0};
    int r, n, mute, volume;
    if (nf < 5) return reply_err(s, "args");
    mute = atoi(f[3]);
    volume = atoi(f[4]);
    if (volume > 100) volume = 100;
    n = audio_walk(NULL, 1, (DWORD)strtoul(f[2], NULL, 10), mute, volume);
    if (n < 0) return reply_err(s, "no audio device enumerator");
    b_printf(&b, "{\"ok\":true,\"changed\":%d}", n);
    r = reply_buf(s, &b);
    free(b.p);
    return r;
}

/* ------------------------------------------------------------ toast notifications */
#define NOTIFY_SETTINGS L"Software\\Microsoft\\Windows\\CurrentVersion\\Notifications\\Settings"

/* The window that hosts toast banners: a CoreWindow of ShellExperienceHost in the immersive
   notification band (4).  EnumWindows does not see that band; FindWindowEx does. */
static HWND find_toast_window(void)
{
    typedef BOOL (WINAPI *PFN_GetWindowBand)(HWND, DWORD *);
    static PFN_GetWindowBand p_band;
    static int looked;
    HWND h = NULL;
    if (!looked) {
        p_band = (PFN_GetWindowBand)GetProcAddress(GetModuleHandleW(L"user32.dll"), "GetWindowBand");
        looked = 1;
    }
    while ((h = FindWindowExW(NULL, h, L"Windows.UI.Core.CoreWindow", NULL)) != NULL) {
        wchar_t exe[MAX_PATH * 2];
        const wchar_t *base;
        DWORD pid = 0, band = 0;
        GetWindowThreadProcessId(h, &pid);
        proc_exe(pid, exe, MAX_PATH * 2);
        base = wcsrchr(exe, L'\\');
        base = base ? base + 1 : exe;
        if (_wcsicmp(base, L"ShellExperienceHost.exe") != 0) continue;
        if (p_band) {
            if (p_band(h, &band) && band == 4) return h;
        } else {
            wchar_t t[64];
            t[0] = 0;
            GetWindowTextW(h, t, 64);
            if (!wcscmp(t, L"New notification")) return h;
        }
    }
    return NULL;
}

/* Accessible names inside the toast window (app name, title, text, buttons): none = no banner
   on screen.  Returns the number of UI elements, -1 if UI Automation is unavailable. */
static int toast_texts(HWND h, Buf *b)
{
    IUIAutomation *ua = NULL;
    IUIAutomationElement *el = NULL;
    IUIAutomationCondition *cond = NULL;
    IUIAutomationElementArray *arr = NULL;
    int n = 0, i, out = 0;
    if (FAILED(CoCreateInstance(&CLSID_CUIAutomation, NULL, CLSCTX_INPROC_SERVER, &IID_IUIAutomation, (void **)&ua)))
        return -1;
    if (SUCCEEDED(IUIAutomation_ElementFromHandle(ua, h, &el)) && el
        && SUCCEEDED(IUIAutomation_CreateTrueCondition(ua, &cond))
        && SUCCEEDED(IUIAutomationElement_FindAll(el, TreeScope_Descendants, cond, &arr)) && arr) {
        IUIAutomationElementArray_get_Length(arr, &n);
        for (i = 0; i < n && out < 24; i++) {
            IUIAutomationElement *e = NULL;
            BSTR name = NULL;
            if (FAILED(IUIAutomationElementArray_GetElement(arr, i, &e)) || !e) continue;
            if (SUCCEEDED(IUIAutomationElement_get_CurrentName(e, &name)) && name && name[0]) {
                if (out++) b_cat(b, ",");
                b_jw(b, name, (int)SysStringLen(name) > 300 ? 300 : (int)SysStringLen(name));
            }
            if (name) SysFreeString(name);
            IUIAutomationElement_Release(e);
        }
    }
    if (arr) IUIAutomationElementArray_Release(arr);
    if (cond) IUIAutomationCondition_Release(cond);
    if (el) IUIAutomationElement_Release(el);
    IUIAutomation_Release(ua);
    return n;
}

/* One JSON object per notification sender below HKCU\...\Notifications\Settings.  A sender id
   (AUMID) that contains backslashes is stored as nested keys. */
static void toast_senders(HKEY key, const wchar_t *path, int depth, Buf *b, int *count)
{
    DWORD i;
    ULONGLONG last = 0;
    DWORD enabled = 1, sz, type;
    int have = 0;

    sz = sizeof last;
    if (RegQueryValueExW(key, L"LastNotificationAddedTime", NULL, &type, (BYTE *)&last, &sz) == ERROR_SUCCESS
        && type == REG_QWORD) have = 1; else last = 0;
    sz = sizeof enabled;
    if (RegQueryValueExW(key, L"Enabled", NULL, &type, (BYTE *)&enabled, &sz) == ERROR_SUCCESS
        && type == REG_DWORD) have = 1; else enabled = 1;
    if (have && path[0]) {
        wchar_t name[512], reg[1024], res[512];
        DWORD nsz = sizeof name;
        name[0] = 0;
        _snwprintf(reg, sizeof reg / sizeof reg[0], L"AppUserModelId\\%ls", path);
        if (RegGetValueW(HKEY_CLASSES_ROOT, reg, L"DisplayName", RRF_RT_REG_SZ, NULL, name, &nsz) != ERROR_SUCCESS)
            name[0] = 0;
        if (name[0] == L'@' && SUCCEEDED(SHLoadIndirectString(name, res, 512, NULL))) wcscpy(name, res);
        if (name[0] == L'@') name[0] = 0;
        if ((*count)++) b_cat(b, ",");
        b_cat(b, "{\"aumid\":");
        b_jw(b, path, -1);
        b_cat(b, ",\"name\":");
        b_jw(b, name, -1);
        /* FILETIME -> ms since 1970 */
        b_printf(b, ",\"enabled\":%s,\"last\":%llu}", enabled ? "true" : "false",
                 last > 116444736000000000ULL ? (last - 116444736000000000ULL) / 10000ULL : 0ULL);
    }
    if (depth >= 8) return;
    for (i = 0;; i++) {
        wchar_t sub[256], full[1024];
        DWORD n = 256;
        HKEY k;
        if (RegEnumKeyExW(key, i, sub, &n, NULL, NULL, NULL, NULL) != ERROR_SUCCESS) break;
        if (RegOpenKeyExW(key, sub, 0, KEY_READ, &k) != ERROR_SUCCESS) continue;
        _snwprintf(full, sizeof full / sizeof full[0], path[0] ? L"%ls\\%ls" : L"%ls%ls", path, sub);
        full[1023] = 0;
        toast_senders(k, full, depth + 1, b, count);
        RegCloseKey(k);
    }
}

static int cmd_toasts(SOCKET s)
{
    Buf b = {0};
    HWND h = find_toast_window();
    HKEY key;
    int rc, n = 0, count = 0;
    RECT r = {0, 0, 0, 0};
    if (h) GetWindowRect(h, &r);
    b_printf(&b, "{\"ok\":true,\"hwnd\":%u,\"x\":%ld,\"y\":%ld,\"w\":%ld,\"h\":%ld,\"texts\":[", hwnd_u(h),
             r.left, r.top, r.right - r.left, r.bottom - r.top);
    if (h && IsWindowVisible(h)) n = toast_texts(h, &b);
    b_printf(&b, "],\"elements\":%d,\"senders\":[", n);
    if (RegOpenKeyExW(HKEY_CURRENT_USER, NOTIFY_SETTINGS, 0, KEY_READ, &key) == ERROR_SUCCESS) {
        toast_senders(key, L"", 0, &b, &count);
        RegCloseKey(key);
    }
    b_cat(&b, "]}");
    rc = reply_buf(s, &b);
    free(b.p);
    return rc;
}

/* returns 0 to close connection */
static int dispatch(SOCKET s, char **f, int nf)
{
    const char *cmd = f[1];
    HWND h = NULL;
    static const char *hcmds[] = { "move", "show", "activate", "close", "refresh", "relayout", "settitle", NULL };
    int i, needh = 0;

    for (i = 0; hcmds[i]; i++) if (!strcmp(cmd, hcmds[i])) needh = 1;
    if (needh) {
        if (nf < 3) return reply_err(s, "args");
        h = parse_hwnd(f[2]);
        if (!h || !IsWindow(h)) return reply_err(s, "nohwnd");
    }

    if (!strcmp(cmd, "ping")) return cmd_ping(s);
    if (!strcmp(cmd, "list")) return cmd_list(s);
    if (!strcmp(cmd, "launch")) return cmd_launch(s, f, nf);
    if (!strcmp(cmd, "move")) return cmd_move(s, h, f, nf);
    if (!strcmp(cmd, "show")) return cmd_show(s, h, f, nf);
    if (!strcmp(cmd, "activate")) return cmd_activate(s, h);
    if (!strcmp(cmd, "close")) { PostMessageW(h, WM_CLOSE, 0, 0); return reply_lit(s, "{\"ok\":true}"); }
    if (!strcmp(cmd, "refresh")) return cmd_refresh(s, h);
    if (!strcmp(cmd, "relayout")) return cmd_relayout(s, h);
    if (!strcmp(cmd, "settitle")) return cmd_settitle(s, h, f, nf);
    if (!strcmp(cmd, "apps")) return cmd_apps(s);
    if (!strcmp(cmd, "put")) return cmd_put(s, f, nf);
    if (!strcmp(cmd, "selfupdate")) return cmd_selfupdate(s, f, nf);
    if (!strcmp(cmd, "exec")) return cmd_exec(s, f, nf);
    if (!strcmp(cmd, "audio")) return cmd_audio(s);
    if (!strcmp(cmd, "audioset")) return cmd_audioset(s, f, nf);
    if (!strcmp(cmd, "toasts")) return cmd_toasts(s);
    if (!strcmp(cmd, "quit")) {
        reply_lit(s, "{\"ok\":true}");
        LOG("quit requested");
        ExitProcess(0);
    }
    if (!strcmp(cmd, "logoff")) {
        reply_lit(s, "{\"ok\":true}");
        LOG("logoff requested");
        /* Forced: in a disconnected session nobody could answer "save changes?" prompts. */
        if (!WTSLogoffSession(WTS_CURRENT_SERVER_HANDLE, WTS_CURRENT_SESSION, FALSE))
            ExitWindowsEx(EWX_LOGOFF | EWX_FORCE, 0);
        return 1;
    }
    return reply_err(s, "unknown command");
}

/* ------------------------------------------------------------ connection thread */
static DWORD WINAPI conn_thread(LPVOID arg)
{
    SOCKET s = (SOCKET)(ULONG_PTR)arg;
    char *buf = NULL;
    size_t len = 0, cap = 0, scan = 0;

    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    for (;;) {
        char *nl = NULL;
        /* find newline */
        while (scan < len) {
            if (buf[scan] == '\n') { nl = buf + scan; break; }
            scan++;
        }
        if (!nl) {
            int n;
            if (cap - len < 65536) {
                size_t nc = cap ? cap * 2 : 131072;
                char *nb;
                if (nc > MAX_LINE) { reply_err(s, "line too long"); break; }
                nb = (char *)realloc(buf, nc);
                if (!nb) { reply_err(s, "oom"); break; }
                buf = nb; cap = nc;
            }
            n = recv(s, buf + len, (int)(cap - len > (1u << 20) ? (1u << 20) : cap - len), 0);
            if (n <= 0) break;
            len += (size_t)n;
            continue;
        } else {
            size_t linelen = (size_t)(nl - buf), consumed = linelen + 1;
            char *fields[32];
            int nf = 0;
            char *p = buf, tok[512];
            *nl = 0;
            if (linelen && buf[linelen - 1] == '\r') buf[linelen - 1] = 0;
            fields[nf++] = p;
            while (*p && nf < 31) {
                if (*p == '\t') { *p = 0; fields[nf++] = p + 1; }
                p++;
            }
            if (nf >= 2) {
                /* extra tabs beyond 31 fields are left in the last field */
            }
            if (!load_token(tok, sizeof tok) || strcmp(fields[0], tok) != 0) {
                reply_err(s, "auth");
                break;
            }
            if (nf < 2 || !fields[1][0]) {
                if (!reply_err(s, "nocmd")) break;
            } else if (!dispatch(s, fields, nf)) break;
            memmove(buf, buf + consumed, len - consumed);
            len -= consumed;
            scan = 0;
            if (cap > 8u * 1024 * 1024 && len < 65536) { /* shrink after big uploads */
                char *nb = (char *)realloc(buf, 131072);
                if (nb) { buf = nb; cap = 131072; }
            }
        }
    }
    free(buf);
    closesocket(s);
    CoUninitialize();
    return 0;
}

static DWORD WINAPI accept_thread(LPVOID arg)
{
    (void)arg;
    for (;;) {
        SOCKET c;
        HANDLE t;
        if (g_listen == INVALID_SOCKET) { Sleep(100); continue; }
        c = accept(g_listen, NULL, NULL);
        if (c == INVALID_SOCKET) {
            if (g_listen == INVALID_SOCKET) { Sleep(100); continue; }
            Sleep(50);
            continue;
        }
        {
            BOOL nd = TRUE;
            setsockopt(c, IPPROTO_TCP, TCP_NODELAY, (const char *)&nd, sizeof nd);
        }
        t = CreateThread(NULL, 0, conn_thread, (LPVOID)(ULONG_PTR)c, 0, NULL);
        if (t) CloseHandle(t); else closesocket(c);
    }
    return 0;
}

static int start_listen(int retry_secs)
{
    DWORD deadline = GetTickCount() + (DWORD)retry_secs * 1000;
    for (;;) {
        SOCKET ls = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        struct sockaddr_in a;
        memset(&a, 0, sizeof a);
        a.sin_family = AF_INET;
        a.sin_addr.s_addr = htonl(INADDR_ANY);
        a.sin_port = htons((u_short)g_port);
        if (ls != INVALID_SOCKET && bind(ls, (struct sockaddr *)&a, sizeof a) == 0 && listen(ls, 16) == 0) {
            g_listen = ls;
            return 1;
        }
        LOG("bind/listen failed: %d", WSAGetLastError());
        if (ls != INVALID_SOCKET) closesocket(ls);
        if ((long)(GetTickCount() - deadline) >= 0) return 0;
        Sleep(500);
    }
}

/* Turn off Windows' own window snapping for this user. During a title-bar drag Windows 11
   shows its snap-layouts bar at the top of the screen; RAIL forwards that shell window, so it
   appeared as a bar at the top of the Linux screen. The Linux window manager does the tiling. */
static void disable_snap(void)
{
    static const wchar_t *adv = L"Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\Advanced";
    static const wchar_t *names[] = { L"EnableSnapBar", L"EnableSnapAssistFlyout", L"SnapAssist" };
    DWORD zero = 0;
    int i;
    for (i = 0; i < 3; i++)
        RegSetKeyValueW(HKEY_CURRENT_USER, adv, names[i], REG_DWORD, &zero, sizeof zero);
    /* WindowArrangementActive=0, applied now and broadcast (also stops drag-to-edge snapping) */
    if (!SystemParametersInfoW(SPI_SETWINARRANGING, FALSE, NULL, SPIF_UPDATEINIFILE | SPIF_SENDCHANGE))
        LOG("SPI_SETWINARRANGING failed: %lu", GetLastError());
}

static LRESULT CALLBACK wndproc(HWND h, UINT m, WPARAM w, LPARAM l)
{
    return DefWindowProcW(h, m, w, l);
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR cmdline, int show)
{
    int argc, i, restart = 0;
    wchar_t **argv;
    WSADATA wsa;
    WNDCLASSW wc;
    HWND mw;
    MSG msg;
    wchar_t *sl;
    (void)prev; (void)cmdline; (void)show;

    InitializeCriticalSection(&g_logcs);
    /* Per-monitor DPI awareness: GetWindowRect/SetWindowPos then use physical pixels,
       the same space as DWM frame bounds and the RAIL window orders (no virtualization). */
    {
        typedef BOOL (WINAPI *PFN_SetDpiCtx)(HANDLE);
        PFN_SetDpiCtx p = (PFN_SetDpiCtx)GetProcAddress(GetModuleHandleW(L"user32.dll"),
                                                         "SetProcessDpiAwarenessContext");
        if (p) p((HANDLE)(LONG_PTR)-4); /* DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 */
    }
    GetModuleFileNameW(NULL, g_exe, MAX_PATH * 2);
    wcscpy(g_dir, g_exe);
    sl = wcsrchr(g_dir, L'\\');
    if (sl) *sl = 0;

    argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    for (i = 1; argv && i < argc; i++) {
        if (!wcscmp(argv[i], L"--port") && i + 1 < argc) g_port = _wtoi(argv[++i]);
        else if (!wcscmp(argv[i], L"--restart")) restart = 1;
        else if (!wcscmp(argv[i], L"--wait-pid") && i + 1 < argc) { restart = 1; i++; }
    }
    if (g_port <= 0 || g_port > 65535) g_port = 47700;

    /* single instance per session: the named mutex object's existence is the lock */
    {
        int tries = restart ? 60 : 1;
        for (;;) {
            g_mutex = CreateMutexW(NULL, FALSE, L"Local\\winlink-agent-singleton");
            if (g_mutex && GetLastError() != ERROR_ALREADY_EXISTS) break;
            if (g_mutex) { CloseHandle(g_mutex); g_mutex = NULL; }
            if (--tries <= 0) return 0;
            Sleep(250);
        }
    }

    LOG("agent %s starting, exe=%ls port=%d", AGENT_VERSION, g_exe, g_port);
    p_GetAUMID = (PFN_GetAUMID)GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "GetApplicationUserModelId");
    disable_snap();

    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) { LOG("WSAStartup failed"); return 1; }
    if (!start_listen(restart ? 15 : 10)) { LOG("cannot listen on port %d", g_port); return 1; }
    CloseHandle(CreateThread(NULL, 0, accept_thread, NULL, 0, NULL));

    memset(&wc, 0, sizeof wc);
    wc.lpfnWndProc = wndproc;
    wc.hInstance = inst;
    wc.lpszClassName = L"WinlinkAgentMsg";
    RegisterClassW(&wc);
    mw = CreateWindowExW(0, wc.lpszClassName, L"winlink-agent", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, inst, NULL);
    (void)mw;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    return 0;
}
