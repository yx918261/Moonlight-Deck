"""
DeckBridge-Host for Moonlight-Deck
Windows companion service providing:
1. Real-time Desktop vs. Game state detection -> UDP push to Moonlight-Deck
2. UU-style Privacy Screen (WDA_EXCLUDEFROMCAPTURE + click-through overlay:
   physical monitor sees black / fake Windows Update, while Apollo/Sunshine stream stays crystal clear!)
3. Auto-Lock Windows on stream disconnect (optional)
4. Remote quick actions from Steam Deck (Win+D, Alt+Tab, Task Manager, Privacy Screen)
5. One-click Windows startup registration (HKCU Run) + clean tray/control panel
"""

import ctypes
from ctypes import wintypes
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox

try:
    import winreg
except ImportError:
    winreg = None

APP_NAME = "DeckBridge-Host"
APP_VERSION = "1.0.0"
DEFAULT_PORT = 47995
MAX_CLIENTS = 16
SINGLE_INSTANCE_MUTEX = "Local\\MoonlightDeckBridgeHostSingleInstance"
ERROR_ALREADY_EXISTS = 183
SIO_UDP_CONNRESET = 0x9800000C
ALLOWED_REMOTE_ACTIONS = frozenset({"toggle_privacy", "show_desktop", "alt_tab", "task_manager"})

# Win32 Constants
CURSOR_SHOWING = 0x00000001
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GWL_EXSTYLE = -20
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
LWA_ALPHA = 0x00000002
MONITOR_DEFAULTTONEAREST = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = -1
SW_SHOWNOACTIVATE = 4

# Virtual Key codes for SendInput
VK_LWIN = 0x5B
VK_MENU = 0x12
VK_TAB = 0x09
VK_D = 0x44
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_P = 0x50
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1

# Processes always treated as Desktop / UI even when fullscreen
DEFAULT_DESKTOP_PROCS = {
    "explorer.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "applicationframehost.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "epicgameslauncher.exe",
    "wegame.exe",
    "tgp_daemon.exe",
    "battle.net.exe",
    "eadesktop.exe",
    "upc.exe",
    "playnite.desktopapp.exe",
    "playnite.fullscreenapp.exe",
    "taskmgr.exe",
    "notepad.exe",
    "code.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "windowsterminal.exe",
    "mstsc.exe",
    "apollo.exe",
    "sunshine.exe",
    "wechat.exe",
    "qq.exe",
    "discord.exe",
    "potplayermini64.exe",
    "vlc.exe",
    "obs64.exe",
    "deckbridge-host.exe",
    "python.exe",
    "pythonw.exe",
}


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", POINT),
    ]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# Explicit 64-bit-safe Win32 signatures to prevent HANDLE/HWND truncation
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
user32.SetWindowLongW.restype = wintypes.LONG
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD]
user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.LockWorkStation.argtypes = []
user32.LockWorkStation.restype = wintypes.BOOL

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

try:
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    try:
        user32.SetProcessDPIAware.argtypes = []
        user32.SetProcessDPIAware.restype = wintypes.BOOL
        user32.SetProcessDPIAware()
    except Exception:
        pass


def get_config_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "MoonlightDeck")
    os.makedirs(path, exist_ok=True)
    return path


CONFIG_PATH = os.path.join(get_config_dir(), "deckbridge_config.json")

DEFAULT_CONFIG = {
    "port": DEFAULT_PORT,
    "auto_lock_on_disconnect": False,
    "privacy_style": "black",  # "black" or "windows_update"
    "cursor_idle_to_game_sec": 1.8,
    "force_desktop_procs": [],
    "force_game_procs": [],
    "start_minimized": False,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    else:
        save_config(cfg)
    try:
        raw_port = int(cfg.get("port", DEFAULT_PORT))
        cfg["port"] = raw_port if 1 <= raw_port <= 65535 else DEFAULT_PORT
    except (TypeError, ValueError):
        cfg["port"] = DEFAULT_PORT
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def is_autostart_enabled():
    if not winreg:
        return False
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        )
        try:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(val)
        except FileNotFoundError:
            return False
        finally:
            winreg.CloseKey(key)
    except Exception:
        return False


def set_autostart(enabled: bool):
    if not winreg:
        return False
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        )
        try:
            if enabled:
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}" --minimized'
                else:
                    cmd = f'"{sys.executable}" "{os.path.abspath(__file__)}" --minimized'
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
            return True
        finally:
            winreg.CloseKey(key)
    except Exception:
        return False


def send_key_combo(vk_list):
    """Send a chord of virtual keys using Win32 SendInput."""
    inputs = []
    for vk in vk_list:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(vk, 0, 0, 0, 0)
        inputs.append(inp)
    for vk in reversed(vk_list):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0)
        inputs.append(inp)
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def get_process_name_from_hwnd(hwnd):
    if not hwnd:
        return ""
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    finally:
        kernel32.CloseHandle(hproc)
    return ""


def is_window_fullscreen(hwnd):
    if not hwnd:
        return False
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return False

    hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return False
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return False

    mw = mi.rcMonitor.right - mi.rcMonitor.left
    mh = mi.rcMonitor.bottom - mi.rcMonitor.top
    if mw <= 0 or mh <= 0:
        return False

    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    has_caption = bool(style & WS_CAPTION)
    covers_screen = (w >= mw * 0.98) and (h >= mh * 0.98)
    return covers_screen and not has_caption


class WindowsStateDetector:
    """Detects whether the host is currently in Desktop (mouse/menu) or Game (gamepad) state."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._last_cursor_pos = (0, 0)
        self._last_cursor_move_ts = time.monotonic()
        self._raw_mode = "desktop"
        self._candidate_mode = "desktop"
        self._candidate_since = time.monotonic()
        self.current_mode = "desktop"
        self.current_app = ""
        self.cursor_visible = True

    def poll(self):
        now = time.monotonic()
        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        cursor_visible = True
        pos = self._last_cursor_pos
        if user32.GetCursorInfo(ctypes.byref(ci)):
            cursor_visible = bool(ci.flags & CURSOR_SHOWING)
            pos = (ci.ptScreenPos.x, ci.ptScreenPos.y)

        if pos != self._last_cursor_pos:
            self._last_cursor_pos = pos
            self._last_cursor_move_ts = now

        hwnd = user32.GetForegroundWindow()
        proc = get_process_name_from_hwnd(hwnd)
        self.current_app = proc
        self.cursor_visible = cursor_visible

        desktop_set = set(DEFAULT_DESKTOP_PROCS)
        raw_desktop = self.cfg.get("force_desktop_procs", [])
        if isinstance(raw_desktop, list):
            desktop_set.update(p.strip().lower() for p in raw_desktop if isinstance(p, str) and p.strip())
        raw_game = self.cfg.get("force_game_procs", [])
        game_set = {p.strip().lower() for p in raw_game if isinstance(p, str) and p.strip()} if isinstance(raw_game, list) else set()

        try:
            idle_sec = max(0.0, float(self.cfg.get("cursor_idle_to_game_sec", 1.8)))
        except (TypeError, ValueError):
            idle_sec = 1.8

        if not hwnd:
            detected = "desktop"
        elif proc in game_set:
            detected = "game"
        elif proc and proc in desktop_set:
            detected = "desktop"
        elif not cursor_visible:
            # Also handles admin/anti-cheat PPL games where OpenProcess returns NULL (proc == "")
            detected = "game"
        else:
            # Cursor is visible inside a non-desktop app:
            # If it's a borderless fullscreen game and user hasn't moved the cursor recently,
            # assume gamepad play; touching trackpad immediately gives desktop clicks back!
            if is_window_fullscreen(hwnd) and (now - self._last_cursor_move_ts) >= idle_sec:
                detected = "game"
            else:
                detected = "desktop"

        # 180ms debounce to avoid flicker during scene/window transitions
        if detected != self._candidate_mode:
            self._candidate_mode = detected
            self._candidate_since = now
        elif (now - self._candidate_since) >= 0.18:
            self.current_mode = detected

        return self.current_mode, cursor_visible, proc


class PrivacyOverlay:
    """
    UU-style Privacy Screen:
    - Covers all physical monitors with pure black or fake Windows Update screen.
    - Uses WDA_EXCLUDEFROMCAPTURE (Win10 2004+/Win11) so Apollo/Sunshine streams
      continue capturing your real desktop & games unobstructed!
    - Uses WS_EX_TRANSPARENT | WS_EX_NOACTIVATE so mouse/keyboard clicks pass right through!
    """

    def __init__(self, root: tk.Tk, get_style_fn):
        self.root = root
        self.get_style_fn = get_style_fn
        self.win = None
        self.active = False

    def toggle(self):
        if self.active:
            self.hide()
        else:
            self.show()
        return self.active

    def show(self):
        if self.active:
            return
        style = self.get_style_fn()
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.geometry(f"{vw}x{vh}{vx:+d}{vy:+d}")
        win.attributes("-topmost", True)

        if style == "windows_update":
            bg = "#0067B8"
            win.configure(bg=bg)
            frame = tk.Frame(win, bg=bg)
            frame.place(relx=0.5, rely=0.48, anchor="center")
            tk.Label(
                frame,
                text="正在处理更新  37%",
                fg="white",
                bg=bg,
                font=("Microsoft YaHei UI", 26),
            ).pack(pady=(0, 12))
            tk.Label(
                frame,
                text="请不要关闭电脑。这可能需要一些时间。",
                fg="#E6F2FA",
                bg=bg,
                font=("Microsoft YaHei UI", 14),
            ).pack()
            tk.Label(
                frame,
                text="电脑将重启几次  (本机按 Ctrl+Alt+Shift+P 退出隐私屏)",
                fg="#A8D4F5",
                bg=bg,
                font=("Microsoft YaHei UI", 10),
            ).pack(pady=(28, 0))
        else:
            win.configure(bg="#000000")
            tk.Label(
                win,
                text="隐私防窥屏已开启  (本机按 Ctrl+Alt+Shift+P 退出)",
                fg="#222222",
                bg="#000000",
                font=("Microsoft YaHei UI", 10),
            ).place(relx=0.5, rely=0.97, anchor="center")

        win.update_idletasks()
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()

        # Make window click-through, non-activating, topmost tool window
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_ex = (
            ex_style
            | WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
        user32.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)

        # Exclude from screen capture (DXGI/Apollo/Sunshine sees real desktop underneath!)
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)

        # Show without stealing focus from any running fullscreen game
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.SetWindowPos(
            hwnd,
            wintypes.HWND(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

        self.win = win
        self.active = True

    def hide(self):
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None
        self.active = False


class DeckBridgeServer:
    """UDP JSON protocol server on port 47995."""

    def __init__(self, cfg, detector: WindowsStateDetector, on_action, on_status_change):
        self.cfg = cfg
        self.detector = detector
        self.on_action = on_action
        self.on_status_change = on_status_change
        try:
            raw_port = int(cfg.get("port", DEFAULT_PORT))
            self.port = raw_port if 1 <= raw_port <= 65535 else DEFAULT_PORT
        except (TypeError, ValueError):
            self.port = DEFAULT_PORT
        self.running = False
        self.sock = None
        self.clients = {}  # addr -> last_seen monotonic ts
        self.privacy_active = False
        self._last_sent_mode = None
        self._last_sent_privacy = None
        self._had_active_session = False

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Prevent ICMP Port Unreachable from triggering WinError 10054 on recvfrom()
        try:
            ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
            ws2.WSAIoctl.argtypes = [
                ctypes.c_size_t,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                wintypes.LPVOID,
                wintypes.LPVOID,
            ]
            ws2.WSAIoctl.restype = ctypes.c_int
            flag = wintypes.BOOL(False)
            ret_bytes = wintypes.DWORD(0)
            ws2.WSAIoctl(
                self.sock.fileno(),
                SIO_UDP_CONNRESET,
                ctypes.byref(flag),
                ctypes.sizeof(flag),
                None,
                0,
                ctypes.byref(ret_bytes),
                None,
                None,
            )
        except Exception:
            pass
        try:
            self.sock.bind(("0.0.0.0", self.port))
        except OSError:
            self.sock.close()
            self.sock = None
            raise
        self.sock.setblocking(False)
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass

    def _send_state(self, addr, mode, cursor_visible, app):
        payload = json.dumps(
            {
                "type": "state",
                "mode": mode,
                "cursor_visible": cursor_visible,
                "privacy": self.privacy_active,
                "app": app,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            self.sock.sendto(payload, addr)
        except Exception:
            pass

    def _loop(self):
        last_broadcast = 0.0
        while self.running:
            try:
                now = time.monotonic()

                # 1. Receive packets from Moonlight-Deck
                while True:
                    try:
                        data, addr = self.sock.recvfrom(4096)
                    except BlockingIOError:
                        break
                    except Exception:
                        break

                    try:
                        msg = json.loads(data.decode("utf-8", errors="ignore"))
                    except Exception:
                        continue
                    if not isinstance(msg, dict):
                        continue

                    mtype = msg.get("type")
                    if mtype == "hello":
                        if addr in self.clients or len(self.clients) < MAX_CLIENTS:
                            self.clients[addr] = now
                            self._had_active_session = True
                            mode, cur, app = self.detector.poll()
                            self._send_state(addr, mode, cur, app)
                    elif mtype == "bye":
                        existed = self.clients.pop(addr, None) is not None
                        if existed and not self.clients:
                            self._had_active_session = False
                            self.on_action("session_disconnect")
                    elif mtype == "action":
                        act = msg.get("action")
                        if addr in self.clients and isinstance(act, str) and act in ALLOWED_REMOTE_ACTIONS:
                            self.clients[addr] = now
                            self.on_action(act)

                # 2. Prune stale clients (> 8s without hello heartbeat)
                stale = [a for a, ts in self.clients.items() if (now - ts) > 8.0]
                for a in stale:
                    self.clients.pop(a, None)
                if stale and not self.clients and self._had_active_session:
                    self._had_active_session = False
                    self.on_action("session_timeout")

                # 3. Poll Windows Desktop/Game state
                mode, cur, app = self.detector.poll()
                changed = (mode != self._last_sent_mode) or (self.privacy_active != self._last_sent_privacy)

                # Push immediately on change, or every 250ms as keepalive
                if self.clients and (changed or (now - last_broadcast) >= 0.25):
                    for addr in list(self.clients.keys()):
                        self._send_state(addr, mode, cur, app)
                    last_broadcast = now

                if changed:
                    self._last_sent_mode = mode
                    self._last_sent_privacy = self.privacy_active

                self.on_status_change(mode, app, len(self.clients), self.privacy_active)
            except Exception:
                pass
            time.sleep(0.05)


class DeckBridgeApp:
    def __init__(self, start_minimized=False):
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} v{APP_VERSION} (Moonlight-Deck PC助手)")
        self.root.geometry("460x420")
        self.root.resizable(False, False)
        self.root.configure(bg="#181A20")

        self.detector = WindowsStateDetector(self.cfg)
        self.privacy = PrivacyOverlay(self.root, lambda: self.cfg.get("privacy_style", "black"))

        self.var_mode = tk.StringVar(value="检测中...")
        self.var_app = tk.StringVar(value="-")
        self.var_deck = tk.StringVar(value="等待 Steam Deck 连接...")
        self.var_privacy = tk.StringVar(value="关闭")
        self.var_autolock = tk.BooleanVar(value=bool(self.cfg.get("auto_lock_on_disconnect", False)))
        self.var_autostart = tk.BooleanVar(value=is_autostart_enabled())
        self.var_pstyle = tk.StringVar(value=self.cfg.get("privacy_style", "black"))

        self._build_ui()

        self._action_queue = queue.Queue()
        self._status_lock = threading.Lock()
        self._latest_status = ("desktop", "-", 0, False)

        self.server = DeckBridgeServer(
            self.cfg,
            self.detector,
            on_action=self._enqueue_action,
            on_status_change=self._store_status,
        )
        try:
            self.server.start()
        except OSError as e:
            messagebox.showerror(APP_NAME, f"端口 {self.cfg.get('port', DEFAULT_PORT)} 被占用，可能已运行了一个实例。\n\n{e}")
            self.root.destroy()
            sys.exit(1)

        # Global emergency hotkey poller + main-thread UI/action dispatcher (100% Tkinter thread-safe)
        self._closing = False
        self._last_hotkey_ts = 0.0
        self._ui_after_id = self.root.after(80, self._ui_tick)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if start_minimized or self.cfg.get("start_minimized", False):
            self.root.iconify()

    def _build_ui(self):
        fg = "#EAECEF"
        sub = "#9AA4B2"
        card = "#222630"
        accent = "#3B82F6"

        header = tk.Frame(self.root, bg="#181A20")
        header.pack(fill="x", padx=18, pady=(16, 8))
        tk.Label(
            header,
            text="Moonlight-Deck PC 伴生助手",
            fg=fg,
            bg="#181A20",
            font=("Microsoft YaHei UI", 14, "bold"),
        ).pack(anchor="w")
        tk.Label(
            header,
            text=f"本机 IP: {get_local_ip()}   |   UDP 端口: {self.cfg.get('port', DEFAULT_PORT)}   (无需手动配 IP)",
            fg=sub,
            bg="#181A20",
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))

        # Status card
        scard = tk.Frame(self.root, bg=card, bd=0, highlightthickness=1, highlightbackground="#2E3442")
        scard.pack(fill="x", padx=18, pady=8)

        rows = [
            ("当前识别状态：", self.var_mode, "#4ADE80"),
            ("当前前台程序：", self.var_app, fg),
            ("Steam Deck 连接：", self.var_deck, "#60A5FA"),
            ("物理屏防窥遮罩：", self.var_privacy, "#FBBF24"),
        ]
        for idx, (label, var, color) in enumerate(rows):
            r = tk.Frame(scard, bg=card)
            r.pack(fill="x", padx=12, pady=(8 if idx == 0 else 4, 8 if idx == len(rows) - 1 else 4))
            tk.Label(r, text=label, fg=sub, bg=card, font=("Microsoft YaHei UI", 9), width=16, anchor="w").pack(side="left")
            tk.Label(r, textvariable=var, fg=color, bg=card, font=("Microsoft YaHei UI", 9, "bold"), anchor="w").pack(side="left")

        # Options card
        ocard = tk.Frame(self.root, bg=card, bd=0, highlightthickness=1, highlightbackground="#2E3442")
        ocard.pack(fill="x", padx=18, pady=8)

        tk.Checkbutton(
            ocard,
            text="断开串流时自动锁定 Windows 屏幕（UU同款防窥）",
            variable=self.var_autolock,
            command=self._save_prefs,
            fg=fg,
            bg=card,
            selectcolor="#181A20",
            activebackground=card,
            activeforeground=fg,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", padx=12, pady=(10, 4))

        tk.Checkbutton(
            ocard,
            text="随 Windows 开机自动启动（最小化运行）",
            variable=self.var_autostart,
            command=self._toggle_autostart,
            fg=fg,
            bg=card,
            selectcolor="#181A20",
            activebackground=card,
            activeforeground=fg,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", padx=12, pady=4)

        pframe = tk.Frame(ocard, bg=card)
        pframe.pack(fill="x", padx=12, pady=(4, 10))
        tk.Label(pframe, text="隐私防窥屏样式：", fg=sub, bg=card, font=("Microsoft YaHei UI", 9)).pack(side="left")
        tk.Radiobutton(
            pframe,
            text="纯黑屏",
            variable=self.var_pstyle,
            value="black",
            command=self._save_prefs,
            fg=fg,
            bg=card,
            selectcolor="#181A20",
            activebackground=card,
            activeforeground=fg,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(6, 12))
        tk.Radiobutton(
            pframe,
            text="伪装 Windows 更新中",
            variable=self.var_pstyle,
            value="windows_update",
            command=self._save_prefs,
            fg=fg,
            bg=card,
            selectcolor="#181A20",
            activebackground=card,
            activeforeground=fg,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")

        # Buttons
        bframe = tk.Frame(self.root, bg="#181A20")
        bframe.pack(fill="x", padx=18, pady=(8, 4))

        tk.Button(
            bframe,
            text="开关防窥隐私屏 (Ctrl+Alt+Shift+P退出)",
            command=self._toggle_privacy,
            bg=accent,
            fg="white",
            activebackground="#2563EB",
            activeforeground="white",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=7,
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(0, 8))

        tk.Button(
            bframe,
            text="打开配置目录",
            command=lambda: os.startfile(get_config_dir()),
            bg="#2E3442",
            fg=fg,
            activebackground="#3C4456",
            activeforeground="white",
            relief="flat",
            font=("Microsoft YaHei UI", 9),
            padx=10,
            pady=7,
            cursor="hand2",
        ).pack(side="left")

        tk.Label(
            self.root,
            text="提示：保持本程序与 Apollo 同时运行即可。隐私屏对串流画面完全透明！",
            fg=sub,
            bg="#181A20",
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", padx=18, pady=(6, 0))

    def _save_prefs(self):
        old_style = self.cfg.get("privacy_style", "black")
        new_style = self.var_pstyle.get()
        self.cfg["auto_lock_on_disconnect"] = bool(self.var_autolock.get())
        self.cfg["privacy_style"] = new_style
        save_config(self.cfg)
        if self.privacy.active and old_style != new_style:
            self.privacy.hide()
            self.privacy.show()

    def _toggle_autostart(self):
        ok = set_autostart(bool(self.var_autostart.get()))
        if not ok:
            messagebox.showwarning(APP_NAME, "设置开机自启失败，请检查安全软件拦截。")
            self.var_autostart.set(is_autostart_enabled())

    def _toggle_privacy(self):
        active = self.privacy.toggle()
        self.server.privacy_active = active
        self.var_privacy.set("已开启 (仅遮挡物理屏)" if active else "关闭")

    def _enqueue_action(self, act: str):
        self._action_queue.put(act)

    def _store_status(self, mode: str, app: str, client_count: int, privacy: bool):
        with self._status_lock:
            self._latest_status = (mode, app, client_count, privacy)

    def _ui_tick(self):
        if self._closing:
            return
        # 1. Drain any remote actions safely on the main Tkinter thread
        while True:
            try:
                act = self._action_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_action(act)

        # 2. Refresh status labels from latest worker snapshot
        with self._status_lock:
            mode, app, client_count, privacy = self._latest_status
        self._update_ui_status(mode, app, client_count, privacy)

        # 3. Check Ctrl + Alt + Shift + P globally to dismiss Privacy Screen
        if self.privacy.active:
            ctrl = user32.GetAsyncKeyState(VK_CONTROL) & 0x8000
            alt = user32.GetAsyncKeyState(VK_MENU) & 0x8000
            shift = user32.GetAsyncKeyState(VK_SHIFT) & 0x8000
            key_p = user32.GetAsyncKeyState(VK_P) & 0x8000
            now = time.monotonic()
            if ctrl and alt and shift and key_p and (now - self._last_hotkey_ts) > 0.6:
                self._last_hotkey_ts = now
                self._toggle_privacy()

        if not self._closing:
            self._ui_after_id = self.root.after(80, self._ui_tick)

    def _handle_action(self, act: str):
        if act == "toggle_privacy":
            self._toggle_privacy()
        elif act == "show_desktop":
            send_key_combo([VK_LWIN, VK_D])
        elif act == "alt_tab":
            send_key_combo([VK_MENU, VK_TAB])
        elif act == "task_manager":
            try:
                subprocess.Popen(["taskmgr.exe"], shell=False)
            except Exception:
                pass
        elif act in ("session_disconnect", "session_timeout"):
            if self.privacy.active:
                self._toggle_privacy()
            if self.cfg.get("auto_lock_on_disconnect", False):
                user32.LockWorkStation()

    def _update_ui_status(self, mode: str, app: str, client_count: int, privacy: bool):
        self.var_mode.set("桌面操控 (RT左键 / LT右键)" if mode == "desktop" else "游戏手柄 (原生线性扳机)")
        self.var_app.set(app or "-")
        self.var_deck.set(f"已连接 ({client_count} 台掌机)" if client_count > 0 else "等待 Steam Deck 连接...")
        self.var_privacy.set("已开启 (仅遮挡物理屏)" if privacy else "关闭")

    def _on_close(self):
        self._closing = True
        if getattr(self, "_ui_after_id", None) is not None:
            try:
                self.root.after_cancel(self._ui_after_id)
            except Exception:
                pass
            self._ui_after_id = None
        self.privacy.hide()
        self.server.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def acquire_single_instance_mutex():
    """Return mutex handle if this is the first instance, or None if already running."""
    handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX)
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


if __name__ == "__main__":
    mutex_handle = acquire_single_instance_mutex()
    if not mutex_handle:
        tmp = tk.Tk()
        tmp.withdraw()
        messagebox.showinfo(APP_NAME, "DeckBridge-Host 已在运行中，请直接查看任务栏。")
        tmp.destroy()
        sys.exit(0)
    try:
        minimized = "--minimized" in sys.argv
        app = DeckBridgeApp(start_minimized=minimized)
        app.run()
    finally:
        kernel32.CloseHandle(mutex_handle)
