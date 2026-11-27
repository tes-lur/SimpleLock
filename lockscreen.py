#!/usr/bin/env python3
"""
SimpleLock v2 - Windows lock screen with optional live-peek region.

DESIGN NOTES
MD3 token -> usage:
  primary / on_primary       -> filled action background / label
  primary_container / on_primary_container -> lock badge / glyph
  secondary                  -> derived secondary tonal role
  surface                    -> backdrop behind the desktop snapshot
  surface_container_low      -> snapshot fallback
  surface_container          -> card and dialog surfaces
  surface_container_high     -> reset-dialog surface
  surface_variant            -> filled password fields
  on_surface                 -> titles and field text
  on_surface_variant         -> subtitles and hints
  outline                    -> card borders and unfocused field underline
  error / on_error           -> validation text / contrast on error surfaces
  scrim                      -> 32% overlay on the blurred snapshot only

The seed's hue and saturation are mapped through a pure-Python HSL tonal
curve; neutral roles use low chroma, and the error role uses a fixed red hue.
HSL tones approximate MD3 HCT tones without adding a package dependency.
High-contrast mode adjusts foreground and field tones while retaining the seed.
Intentional Tkinter deviations: no ripple, elevation shadows, or Material
motion curves; the selector remains a plain system-tool overlay. Button
radius is clamped to half its 40 px height to preserve a true pill silhouette.
"""
import colorsys
import sys
if sys.platform != "win32":
    sys.exit("SimpleLock currently targets Windows.")

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import queue
import secrets
import subprocess
import threading

import tkinter as tk
import tkinter.font as tkfont
from tkinter import colorchooser, messagebox, simpledialog
import winreg

try:
    from PIL import Image, ImageFilter, ImageGrab, ImageTk
except ImportError:
    sys.exit("Pillow is required:  pip install pillow")

try:
    LANCZOS  = Image.Resampling.LANCZOS
    BILINEAR = Image.Resampling.BILINEAR
except AttributeError:
    LANCZOS  = Image.LANCZOS
    BILINEAR = Image.BILINEAR


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
APP_NAME     = "SimpleLock"
CONFIG_DIR   = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
CONFIG_PATH  = os.path.join(CONFIG_DIR, "config.json")

DIM_STRENGTH    = 0.55
BLUR_STRENGTH   = 10
EMERGENCY_VK    = 0x51                # Ctrl+Alt+Shift+Q
PBKDF2_ROUNDS   = 260_000
DEFAULT_SEED_COLOR = "#6750A4"

# A color that will almost certainly never appear in real content. Anything
# the app paints this exact color becomes both invisible and click-through.
MAGIC_COLOR     = "#fe01fe"


def _rgb_to_hsl(color):
    if (not isinstance(color, str) or len(color) != 7 or color[0] != "#"):
        raise ValueError("seed_color must be a #RRGGBB color")
    try:
        rgb = tuple(int(color[index:index + 2], 16) / 255 for index in (1, 3, 5))
    except ValueError as exc:
        raise ValueError("seed_color must be a #RRGGBB color") from exc
    return colorsys.rgb_to_hls(*rgb)


def _hsl_tone(hue, saturation, tone):
    rgb = colorsys.hls_to_rgb(hue % 1.0, tone / 100.0, saturation)
    return "#%02x%02x%02x" % tuple(round(channel * 255) for channel in rgb)


def md3_tokens(seed_color, high_contrast=False):
    hue, _, seed_saturation = _rgb_to_hsl(seed_color)
    primary_saturation = min(0.85, max(0.18, seed_saturation))
    secondary_hue = (hue + 30 / 360) % 1.0
    secondary_saturation = min(0.32, max(0.08, primary_saturation * 0.45))
    neutral_saturation = min(0.08, primary_saturation * 0.16)
    variant_saturation = min(0.18, max(0.08, primary_saturation * 0.35))

    tokens = {
        "primary": _hsl_tone(hue, primary_saturation, 80),
        "on_primary": _hsl_tone(hue, primary_saturation, 20),
        "primary_container": _hsl_tone(hue, primary_saturation, 30),
        "on_primary_container": _hsl_tone(hue, primary_saturation, 90),
        "secondary": _hsl_tone(secondary_hue, secondary_saturation, 80),
        "surface": _hsl_tone(hue, neutral_saturation, 6),
        "surface_container_low": _hsl_tone(hue, neutral_saturation, 10),
        "surface_container": _hsl_tone(hue, neutral_saturation, 12),
        "surface_container_high": _hsl_tone(hue, neutral_saturation, 17),
        "surface_variant": _hsl_tone(hue, variant_saturation, 30),
        "on_surface": _hsl_tone(hue, neutral_saturation, 90),
        "on_surface_variant": _hsl_tone(hue, variant_saturation, 80),
        "outline": _hsl_tone(hue, variant_saturation, 60),
        "error": _hsl_tone(0.02, 0.65, 80),
        "on_error": _hsl_tone(0.02, 0.65, 20),
        "scrim": _hsl_tone(hue, 0, 0),
    }
    if high_contrast:
        tokens.update({
            "primary": _hsl_tone(hue, primary_saturation, 86),
            "on_primary": _hsl_tone(hue, primary_saturation, 12),
            "on_primary_container": _hsl_tone(hue, primary_saturation, 96),
            "surface_variant": _hsl_tone(hue, variant_saturation, 24),
            "on_surface": _hsl_tone(hue, neutral_saturation, 98),
            "on_surface_variant": _hsl_tone(hue, variant_saturation, 94),
            "outline": _hsl_tone(hue, variant_saturation, 74),
            "error": _hsl_tone(0.02, 0.65, 86),
        })
    return tokens


def startup_command():
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable])
    executable = sys.executable
    pythonw = os.path.join(os.path.dirname(executable), "pythonw.exe")
    if os.path.isfile(pythonw):
        executable = pythonw
    return subprocess.list2cmdline([executable, os.path.abspath(__file__)])


def set_startup_enabled(enabled):
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def _blend_hex(background, foreground, alpha):
    bg = tuple(int(background[index:index + 2], 16) for index in (1, 3, 5))
    fg = tuple(int(foreground[index:index + 2], 16) for index in (1, 3, 5))
    rgb = tuple(round(base * (1 - alpha) + overlay * alpha)
                for base, overlay in zip(bg, fg))
    return "#%02x%02x%02x" % rgb


def state_layer(widget, color, alpha):
    """Return a state-layer blend over a widget's unmodified MD3 base color."""
    background = getattr(widget, "_md3_base_color", widget.cget("bg"))
    return _blend_hex(background, color, alpha)


def rounded_rect(canvas, x0, y0, x1, y1, r, **opts):
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    items = []
    corners = (
        (x0, y0, x0 + 2 * r, y0 + 2 * r, 90),
        (x1 - 2 * r, y0, x1, y0 + 2 * r, 0),
        (x1 - 2 * r, y1 - 2 * r, x1, y1, 270),
        (x0, y1 - 2 * r, x0 + 2 * r, y1, 180),
    )
    for left, top, right, bottom, start in corners:
        items.append(canvas.create_arc(left, top, right, bottom, start=start,
                                       extent=90, style=tk.PIESLICE, **opts))
    items.append(canvas.create_rectangle(x0 + r, y0, x1 - r, y1, **opts))
    items.append(canvas.create_rectangle(x0, y0 + r, x1, y1 - r, **opts))
    return items


def font_family(root):
    try:
        available = set(tkfont.families(root))
        if "Segoe UI Variable" in available:
            return "Segoe UI Variable"
    except tk.TclError:
        pass
    return "Segoe UI"


# --------------------------------------------------------------------------- #
# Win32 plumbing
# --------------------------------------------------------------------------- #
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT  = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD)
user32.SetWindowsHookExW.restype  = wt.HHOOK
user32.CallNextHookEx.argtypes    = (wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.restype     = LRESULT
user32.UnhookWindowsHookEx.argtypes = (wt.HHOOK,)
user32.UnhookWindowsHookEx.restype  = wt.BOOL
user32.GetMessageW.argtypes = (ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
user32.GetMessageW.restype  = wt.BOOL
user32.TranslateMessage.argtypes = (ctypes.POINTER(wt.MSG),)
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wt.MSG),)
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
user32.GetAsyncKeyState.restype  = ctypes.c_short
user32.PostThreadMessageW.argtypes = (wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.PostThreadMessageW.restype  = wt.BOOL
user32.GetLastInputInfo.restype = wt.BOOL
kernel32.GetTickCount.restype = wt.DWORD
kernel32.GetCurrentThreadId.restype = wt.DWORD

WH_KEYBOARD_LL              = 13
WM_KEYDOWN, WM_KEYUP        = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP  = 0x0104, 0x0105
WM_QUIT                     = 0x0012


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


user32.GetLastInputInfo.argtypes = (ctypes.POINTER(LASTINPUTINFO),)


def idle_seconds():
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    elapsed_ms = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000


class KeyboardLock:
    CTRL_VKS  = (0x11, 0xA2, 0xA3)
    ALT_VKS   = (0x12, 0xA4, 0xA5)
    SHIFT_VKS = (0x10, 0xA0, 0xA1)
    WIN_VKS   = (0x5B, 0x5C)

    def __init__(self, on_emergency):
        self.on_emergency = on_emergency
        self.mods = {"ctrl": False, "alt": False, "shift": False, "win": False}
        self._hook = None
        self._proc = None
        self._thread = None
        self._thread_id = None

    def _callback(self, n_code, w_param, l_param):
        if n_code == 0:
            kb   = ctypes.cast(ctypes.c_void_p(l_param),
                               ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            vk   = kb.vkCode
            down = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
            self._track(vk, down)
            if down:
                if (self.mods["ctrl"] and self.mods["alt"]
                        and self.mods["shift"] and vk == EMERGENCY_VK):
                    self.on_emergency(); return 1
                if self.mods["win"] or self.mods["alt"] or self.mods["ctrl"]:
                    return 1
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _track(self, vk, down):
        if   vk in self.CTRL_VKS:  self.mods["ctrl"]  = down
        elif vk in self.ALT_VKS:   self.mods["alt"]   = down
        elif vk in self.SHIFT_VKS: self.mods["shift"] = down
        elif vk in self.WIN_VKS:   self.mods["win"]   = down

    def _sync_mods(self):
        g = user32.GetAsyncKeyState
        self.mods["ctrl"]  = bool(g(0x11) & 0x8000)
        self.mods["alt"]   = bool(g(0x12) & 0x8000)
        self.mods["shift"] = bool(g(0x10) & 0x8000)
        self.mods["win"]   = bool(g(0x5B) & 0x8000)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._proc = HOOKPROC(self._callback)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self._sync_mods()
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
        if not self._hook:
            print("WARNING: keyboard hook failed", file=sys.stderr)
            self._thread_id = None
            return
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        self._thread_id = None

    def stop(self):
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        if self._thread_id:
            if not user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0):
                print("WARNING: could not stop keyboard hook message loop",
                      file=sys.stderr)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=1)


# --------------------------------------------------------------------------- #
# Password storage
# --------------------------------------------------------------------------- #
def hash_password(password, iterations=PBKDF2_ROUNDS):
    salt = secrets.token_bytes(16)
    dk   = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return {"salt": salt.hex(), "hash": dk.hex(), "iterations": iterations}


def verify_password(password, rec):
    try:
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 bytes.fromhex(rec["salt"]), int(rec["iterations"]))
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(dk.hex(), rec.get("hash", ""))


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh: return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh: json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_PATH)


# --------------------------------------------------------------------------- #
# Screen helpers
# --------------------------------------------------------------------------- #
def enable_dpi_awareness():
    try: ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try: user32.SetProcessDPIAware()
        except Exception: pass


def ui_scale():
    try: return max(1.0, user32.GetDpiForSystem() / 96.0)
    except Exception: return 1.0


def virtual_screen():
    return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
            user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))


def capture_desktop(size, dim=DIM_STRENGTH, blur=BLUR_STRENGTH,
                    scrim_color=None, scrim_strength=0):
    try:
        img = ImageGrab.grab(all_screens=True).convert("RGB")
    except Exception:
        return None
    if img.size != size:
        img = img.resize(size, LANCZOS)
    if blur > 0:
        small = img.resize((max(1, img.width // 8), max(1, img.height // 8)), BILINEAR)
        small = small.filter(ImageFilter.GaussianBlur(blur / 8))
        img   = small.resize(img.size, BILINEAR)
    if dim > 0:
        img = Image.blend(img, Image.new("RGB", img.size, (0, 0, 0)), dim)
    if scrim_color and scrim_strength > 0:
        scrim_rgb = tuple(int(scrim_color[index:index + 2], 16)
                          for index in (1, 3, 5))
        img = Image.blend(img, Image.new("RGB", img.size, scrim_rgb),
                          scrim_strength)
    return img


# --------------------------------------------------------------------------- #
# Snipping-tool-style region picker
# --------------------------------------------------------------------------- #
class RegionSelector:
    def __init__(self, parent, screen_rect):
        self.x, self.y, self.w, self.h = screen_rect
        self.result = None
        self._start = None
        self._current = None

        self.top = tk.Toplevel(parent)
        self.top.overrideredirect(True)
        self.top.geometry(f"{self.w}x{self.h}+{self.x}+{self.y}")
        self.top.attributes("-topmost", True)
        self.top.attributes("-transparentcolor", MAGIC_COLOR)
        self.top.configure(bg=MAGIC_COLOR)

        # Light dimming (no blur) so the user can see what they're selecting
        snap = capture_desktop((self.w, self.h), dim=0.35, blur=0)
        if snap is None:
            snap = Image.new("RGB", (self.w, self.h), (10, 10, 20))
        self._photo = ImageTk.PhotoImage(snap)

        self.canvas = tk.Canvas(self.top, bg=MAGIC_COLOR, highlightthickness=0,
                                cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")

        # Hole (magic-colored) follows the drag; the live desktop shows through
        self._hole   = self.canvas.create_rectangle(0, 0, 0, 0,
                                                    fill=MAGIC_COLOR, outline="")
        self._border = self.canvas.create_rectangle(0, 0, 0, 0,
                                                    outline="#ffffff",
                                                    width=2, dash=(6, 4))

        self.canvas.create_text(
            self.w // 2, 40,
            text="Drag to select the area that stays visible   "
                 "\u2022   Enter = save   \u2022   Esc = skip",
            fill="#ffffff", font=("Segoe UI", 16, "bold"),
        )

        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.top.bind("<Return>", lambda e: self._finish(True))
        self.top.bind("<Escape>", lambda e: self._finish(False))
        self.top.after(80, self.top.focus_force)

    def _press(self, ev):
        self._start = (ev.x, ev.y)
        self.canvas.coords(self._hole, ev.x, ev.y, ev.x, ev.y)
        self.canvas.coords(self._border, ev.x, ev.y, ev.x, ev.y)

    def _drag(self, ev):
        if not self._start: return
        x0, y0 = self._start
        self.canvas.coords(self._hole, x0, y0, ev.x, ev.y)
        self.canvas.coords(self._border, x0, y0, ev.x, ev.y)

    def _release(self, ev):
        if not self._start: return
        x0, y0 = self._start; self._start = None
        x1, y1 = min(x0, ev.x), min(y0, ev.y)
        x2, y2 = max(x0, ev.x), max(y0, ev.y)
        if (x2 - x1) < 20 or (y2 - y1) < 20:
            self._current = None
            self.canvas.coords(self._hole, 0, 0, 0, 0)
            self.canvas.coords(self._border, 0, 0, 0, 0)
            return
        self._current = (x1, y1, x2 - x1, y2 - y1)

    def _finish(self, confirm):
        if confirm and self._current:
            rx, ry, rw, rh = self._current
            self.result = (rx + self.x, ry + self.y, rw, rh)
        self.top.destroy()

    def show(self):
        self.top.wait_window()
        return self.result


# --------------------------------------------------------------------------- #
# The lock screen
# --------------------------------------------------------------------------- #
class LockScreen:
    def __init__(self):
        self.cfg       = load_config()
        defaults = {
            "seed_color": DEFAULT_SEED_COLOR,
            "idle_timeout_minutes": 10,
            "start_with_windows": True,
            "show_password": False,
            "large_text": False,
            "high_contrast": False,
            "require_recovery_pin": False,
            "region_presets": [],
        }
        config_changed = False
        for key, value in defaults.items():
            if key not in self.cfg:
                self.cfg[key] = value
                config_changed = True
        for key in ("start_with_windows", "show_password", "large_text",
                    "high_contrast", "require_recovery_pin"):
            if not isinstance(self.cfg[key], bool):
                raise ValueError(f"{key} must be a boolean")
        if not isinstance(self.cfg["region_presets"], list):
            raise ValueError("region_presets must be a list")
        timeout_value = self.cfg["idle_timeout_minutes"]
        try:
            normalized_timeout = max(0, min(1440, int(timeout_value)))
        except (TypeError, ValueError) as exc:
            raise ValueError("idle_timeout_minutes must be an integer from 0 to 1440") from exc
        if normalized_timeout != timeout_value:
            config_changed = True
        self.cfg["idle_timeout_minutes"] = normalized_timeout
        if self.cfg["require_recovery_pin"] and "recovery_pin" not in self.cfg:
            raise ValueError("recovery_pin is required when PIN protection is enabled")
        if config_changed:
            save_config(self.cfg)
        self.first_run = "password" not in self.cfg
        self.seed_color = self.cfg.get("seed_color", DEFAULT_SEED_COLOR)
        self.tokens    = md3_tokens(
            self.seed_color, high_contrast=self.cfg["high_contrast"]
        )
        self.events    = queue.Queue()
        self.scale     = ui_scale()
        self._entries  = []
        self._focus_order = []
        self._bg       = None
        self._canvas   = None
        self.reset_dialog = None
        self.locked = True
        self._idle_after_id = None
        self._idle_suspend_count = 0
        self.startup_error = None
        self._error_hide_id = None
        self._title_animation_id = None
        self._transition_to_locked = False
        try:
            set_startup_enabled(self.cfg["start_with_windows"])
        except OSError as exc:
            self.startup_error = str(exc)
            print(f"Could not update Windows startup setting: {exc}", file=sys.stderr)

        self.hook = KeyboardLock(lambda: self.events.put("emergency"))

        self.x, self.y, self.w, self.h = virtual_screen()

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.geometry(f"{self.w}x{self.h}+{self.x}+{self.y}")
        self.root.attributes("-transparentcolor", MAGIC_COLOR)  # <-- KEY
        self.root.configure(bg=MAGIC_COLOR)
        self.font = font_family(self.root)

        self._build_ui()

    # -- UI ---------------------------------------------------------------- #
    def _build_ui(self):
        S  = self.scale
        C = self.tokens
        self._canvas = tk.Canvas(self.root, bg=MAGIC_COLOR, highlightthickness=0,
                                 bd=0)
        self._canvas.pack(fill="both", expand=True)
        self._canvas.create_rectangle(
            0, 0, self.w, self.h, fill=C["surface"], outline=""
        )

        img = capture_desktop(
            (self.w, self.h), dim=0, scrim_color=C["scrim"], scrim_strength=0.32
        )
        if img is not None:
            self._bg = ImageTk.PhotoImage(img)
            self._canvas.create_image(0, 0, image=self._bg, anchor="nw")
        else:
            self._canvas.create_rectangle(0, 0, self.w, self.h,
                                          fill=C["surface_container_low"], outline="")

        live = self.cfg.get("live_region")
        if isinstance(live, (list, tuple)) and len(live) == 4:
            gx, gy, gw, gh = live
            lx, ly = gx - self.x, gy - self.y
            if lx < self.w and ly < self.h and gw > 0 and gh > 0:
                self._canvas.create_rectangle(lx, ly, lx + gw, ly + gh,
                                              fill=MAGIC_COLOR, outline="")

        content = tk.Frame(self._canvas, bg=C["surface_container"],
                           padx=int(24 * S), pady=int(24 * S))
        icon = tk.Canvas(content, width=int(56 * S), height=int(56 * S),
                         bg=C["surface_container"], highlightthickness=0, bd=0)
        rounded_rect(icon, 0, 0, 56 * S, 56 * S, 28 * S,
                     fill=C["primary_container"], outline=C["primary_container"])
        icon.create_arc(18 * S, 11 * S, 38 * S, 35 * S, start=0, extent=180,
                        style=tk.ARC, outline=C["on_primary_container"],
                        width=max(1, int(2 * S)))
        rounded_rect(icon, 15 * S, 25 * S, 41 * S, 44 * S, 4 * S,
                     fill=C["on_primary_container"], outline=C["on_primary_container"])
        icon.create_oval(26 * S, 31 * S, 30 * S, 35 * S,
                         fill=C["primary_container"], outline=C["primary_container"])
        icon.create_line(28 * S, 34 * S, 28 * S, 39 * S,
                        fill=C["primary_container"], width=max(1, int(2 * S)))
        icon.pack(pady=(0, int(16 * S)))

        title = "Set a password" if self.first_run else "Screen Locked"
        self._title_target = title
        display_title = "Set a password" if self._transition_to_locked else title
        self._title_label = tk.Label(
            content, text=display_title, font=self._font(24, "normal"),
            bg=C["surface_container"], fg=C["on_surface"],
        )
        self._title_label.pack()

        subtitle = ("You'll need this every time you unlock" if self.first_run
                    else "Enter your password to continue")
        tk.Label(content, text=subtitle, font=self._font(14),
                 bg=C["surface_container"], fg=C["on_surface_variant"]).pack(
                     pady=(int(8 * S), int(20 * S)))

        field, self.entry = self._make_field(
            content, "New password" if self.first_run else "Password"
        )
        field.pack(fill="x")
        self._entries.append(self.entry)

        self.confirm = None
        if self.first_run:
            confirm_field, self.confirm = self._make_field(content, "Confirm password")
            confirm_field.pack(fill="x", pady=(int(12 * S), 0))
            self._entries.append(self.confirm)

        self.error, self._error_text_item = self._make_error_row(content)
        self.error.pack(fill="x", pady=(int(8 * S), 0))

        self._focus_order = list(self._entries)
        primary_label = "Set password" if self.first_run else "Unlock"
        self.primary_button = self._make_button(
            content, primary_label, self._submit, primary=True
        )
        self.primary_button.pack(pady=(int(12 * S), int(4 * S)))
        self._focus_order.append(self.primary_button)

        if not self.first_run:
            secondary_row = tk.Frame(content, bg=C["surface_container"])
            secondary_row.pack(pady=(int(2 * S), 0))
            self.reset_button = self._make_button(
                secondary_row, "Reset password", self._begin_password_reset,
                width=int(154 * S),
            )
            self.reset_button.pack(side="left", padx=(0, int(4 * S)))
            self.reselect_button = self._make_button(
                secondary_row, "Reselect visible region", self._reselect_region,
                width=int(174 * S),
            )
            self.reselect_button.pack(side="left", padx=(int(4 * S), 0))
            self._focus_order.extend((self.reset_button, self.reselect_button))

        hint = ("Choose a visible region next" if self.first_run
                else "Enter password to unlock · Ctrl+MWESIGWA X﹏X exits")
        tk.Label(
            content, text=hint, font=self._font(12), wraplength=int(336 * S),
            justify="center", bg=C["surface_container"],
            fg=C["on_surface_variant"],
        ).pack(pady=(int(12 * S), 0))
        if not self.first_run:
            tk.Label(
                content, text="SimpleLock is an app overlay, not the Windows lock screen.",
                font=self._font(10), wraplength=int(336 * S), justify="center",
                bg=C["surface_container"], fg=C["on_surface_variant"],
            ).pack(pady=(int(6 * S), 0))

        content.update_idletasks()
        self._canvas.update_idletasks()
        self._draw_card(content)
        self._canvas.create_window(self.w // 2, self.h // 2,
                                   window=content, anchor="center")
        self._bind_focus_order(self._focus_order)
        for entry in self._entries:
            entry.bind("<Return>", self._submit)
        self.entry.focus_force()

    def _font(self, px, weight="normal"):
        accessibility_scale = 1.25 if self.cfg.get("large_text") else 1.0
        return (
            self.font,
            -max(1, int(round(px * self.scale * accessibility_scale))),
            weight,
        )

    def _make_field(self, parent, label):
        S = self.scale
        C = self.tokens
        width, height = int(336 * S), int(56 * S)
        wrapper = tk.Frame(parent, bg=parent.cget("bg"))
        tk.Label(wrapper, text=label, anchor="w", font=self._font(12),
                 bg=parent.cget("bg"), fg=C["on_surface_variant"]).pack(
                     fill="x", pady=(0, int(4 * S)))
        field = tk.Canvas(wrapper, width=width, height=height,
                          bg=parent.cget("bg"), highlightthickness=0, bd=0)
        field.pack(fill="x")
        rounded_rect(field, 0, 0, width, height, 4 * S,
                     fill=C["surface_variant"], outline=C["surface_variant"])
        field.create_rectangle(0, 4 * S, width, height,
                               fill=C["surface_variant"], outline=C["surface_variant"])
        entry = tk.Entry(
            field, show="" if self.cfg.get("show_password") else "\u2022",
            font=self._font(16),
            bg=C["surface_variant"], fg=C["on_surface"],
            insertbackground=C["primary"], relief="flat", bd=0,
            highlightthickness=0,
        )
        field.create_window(16 * S, height / 2, anchor="w", window=entry,
                            width=width - 32 * S, height=30 * S)
        underline = field.create_line(
            0, height - 1 * S, width, height - 1 * S,
            fill=C["outline"], width=max(1, int(S)),
        )
        entry.bind("<FocusIn>", lambda _: field.itemconfigure(
            underline, fill=C["primary"], width=max(2, int(2 * S))))
        entry.bind("<FocusOut>", lambda _: field.itemconfigure(
            underline, fill=C["outline"], width=max(1, int(S))))
        return wrapper, entry

    def _make_error_row(self, parent):
        S = self.scale
        row = tk.Canvas(parent, height=int(20 * S), bg=parent.cget("bg"),
                        highlightthickness=0, bd=0)
        text_item = row.create_text(
            0, 10 * S, anchor="w", text="", font=self._font(12),
            fill=parent.cget("bg"),
        )
        return row, text_item

    def _make_button(self, parent, text, command, primary=False, width=None):
        S = self.scale
        C = self.tokens
        height = int(40 * S)
        width = width or int(336 * S)
        base = C["primary"] if primary else parent.cget("bg")
        text_color = C["on_primary"] if primary else C["primary"]
        overlay = C["on_primary"] if primary else C["primary"]
        button = tk.Canvas(
            parent, width=width, height=height, bg=parent.cget("bg"),
            highlightthickness=0, bd=0, takefocus=1,
        )
        button._md3_base_color = base
        shape = rounded_rect(
            button, 0, 0, width, height, 28 * S,
            fill=base, outline=base,
        )
        button.create_text(
            width / 2, height / 2, text=text, font=self._font(14, "bold"),
            fill=text_color,
        )
        hover = [False]
        pressed = [False]
        focused = [False]

        def update_state(_=None):
            alpha = 0.12 if pressed[0] else 0.08 if hover[0] or focused[0] else 0
            fill = state_layer(button, overlay, alpha)
            for item in shape:
                button.itemconfigure(item, fill=fill, outline=fill)

        def activate(_=None):
            if command is not None:
                command()
            return "break"

        button.bind("<Enter>", lambda _: (hover.__setitem__(0, True), update_state()))
        button.bind("<Leave>", lambda _: (hover.__setitem__(0, False),
                                                pressed.__setitem__(0, False),
                                                update_state()))
        button.bind("<ButtonPress-1>", lambda _: (
            pressed.__setitem__(0, True), button.focus_set(), update_state()))
        button.bind("<ButtonRelease-1>", lambda event: (
            pressed.__setitem__(0, False), update_state(),
            activate() if 0 <= event.x <= width and 0 <= event.y <= height else None))
        button.bind("<FocusIn>", lambda _: (
            focused.__setitem__(0, True), update_state()))
        button.bind("<FocusOut>", lambda _: (
            focused.__setitem__(0, False), update_state()))
        button.bind("<Return>", activate)
        button.bind("<space>", activate)
        button._md3_command = command
        return button

    def _draw_card(self, content):
        S = self.scale
        content_width = content.winfo_reqwidth()
        content_height = content.winfo_reqheight()
        radius = 28 * S
        width, height = content_width + 2 * radius, content_height + 2 * radius
        x0, y0 = (self.w - width) / 2, (self.h - height) / 2
        C = self.tokens
        rounded_rect(self._canvas, x0, y0, x0 + width, y0 + height, radius,
                     fill=C["outline"], outline=C["outline"])
        border = max(1, int(S))
        rounded_rect(self._canvas, x0 + border, y0 + border,
                     x0 + width - border, y0 + height - border,
                     radius - border, fill=C["surface_container"],
                     outline=C["surface_container"])

    def _bind_focus_order(self, widgets):
        if not widgets:
            return
        for index, widget in enumerate(widgets):
            widget.bind("<Tab>", lambda _, i=index:
                        self._cycle_focus(widgets, (i + 1) % len(widgets)))
            widget.bind("<Shift-Tab>", lambda _, i=index:
                        self._cycle_focus(widgets, (i - 1) % len(widgets)))

    @staticmethod
    def _cycle_focus(widgets, index):
        widgets[index].focus_set()
        return "break"

    # -- actions ----------------------------------------------------------- #
    def _submit(self, _event=None):
        pw = self.entry.get()
        if self.first_run:
            if len(pw) < 4:
                return self._error("Use at least 4 characters")
            if pw != self.confirm.get():
                self.confirm.delete(0, "end")
                return self._error("Passwords don't match")
            self.cfg["password"] = hash_password(pw)
            save_config(self.cfg)
            self._after_password_set()
        else:
            if verify_password(pw, self.cfg.get("password", {})):
                self._unlock()
            else:
                self.entry.delete(0, "end")
                self._error("Incorrect password")

    def _after_password_set(self):
        self.root.withdraw()
        try:
            sel = RegionSelector(self.root, (self.x, self.y, self.w, self.h))
            region = sel.show()
            if region:
                self.cfg["live_region"] = list(region)
                save_config(self.cfg)
        except Exception as e:
            print(f"Region selector error: {e}", file=sys.stderr)

        self.first_run = False
        self._rebuild_ui()

    def _begin_password_reset(self):
        self.root.withdraw()
        dialog = tk.Toplevel(self.root)
        self.reset_dialog = dialog
        dialog.overrideredirect(True)
        dialog.attributes("-topmost", True)
        dialog.attributes("-transparentcolor", MAGIC_COLOR)
        dialog.configure(bg=MAGIC_COLOR)

        canvas = tk.Canvas(dialog, bg=MAGIC_COLOR, highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)
        content = tk.Frame(canvas, bg=self.tokens["surface_container_high"],
                           padx=int(24 * self.scale), pady=int(24 * self.scale))
        S = self.scale
        C = self.tokens

        tk.Label(content, text="Reset password", font=self._font(24),
                 bg=C["surface_container_high"], fg=C["on_surface"]).pack(anchor="w")
        reset_message = (
            "Enter the recovery PIN to set a new password."
            if self.cfg["require_recovery_pin"]
            else "Anyone at this PC can set a new password."
        )
        tk.Label(
            content, text=reset_message,
            font=self._font(14), wraplength=int(336 * S), justify="left",
            bg=C["surface_container_high"], fg=C["on_surface_variant"],
        ).pack(anchor="w", pady=(int(8 * S), int(16 * S)))

        recovery_entry = None
        if self.cfg["require_recovery_pin"]:
            recovery_field, recovery_entry = self._make_field(content, "Recovery PIN")
            recovery_field.pack(fill="x", pady=(0, int(12 * S)))
        new_field, new_entry = self._make_field(content, "New password")
        new_field.pack(fill="x")
        confirm_field, confirm_entry = self._make_field(content, "Confirm password")
        confirm_field.pack(fill="x", pady=(int(12 * S), 0))
        error_row, error_item = self._make_error_row(content)
        error_row.pack(fill="x", pady=(int(8 * S), 0))

        actions = tk.Frame(content, bg=C["surface_container"])
        actions.pack(fill="x", pady=(int(12 * S), 0))
        save_button = self._make_button(
            actions, "Save", None, primary=True, width=int(104 * S)
        )
        save_button.pack(side="left")
        cancel_button = self._make_button(
            actions, "Cancel", None, width=int(104 * S)
        )
        cancel_button.pack(side="right")

        def close_dialog():
            animation_id = getattr(error_row, "_md3_animation_id", None)
            if animation_id:
                try:
                    error_row.after_cancel(animation_id)
                except tk.TclError:
                    pass
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            try:
                dialog.destroy()
            except tk.TclError:
                pass
            self.reset_dialog = None
            self.root.deiconify()
            self.entry.delete(0, "end")
            self.entry.focus_force()

        def report_error(message):
            self._fade_error(error_row, error_item, message, True)

        def save_new_password():
            if recovery_entry is not None and not verify_password(
                    recovery_entry.get(), self.cfg.get("recovery_pin", {})):
                recovery_entry.delete(0, "end")
                report_error("Incorrect recovery PIN")
                return
            password = new_entry.get()
            if len(password) < 4:
                report_error("Use at least 4 characters")
                return
            if password != confirm_entry.get():
                confirm_entry.delete(0, "end")
                report_error("Passwords don't match")
                return
            previous_password = self.cfg.get("password")
            self.cfg["password"] = hash_password(password)
            try:
                save_config(self.cfg)
            except OSError as exc:
                if previous_password is None:
                    self.cfg.pop("password", None)
                else:
                    self.cfg["password"] = previous_password
                report_error(f"Could not save password: {exc}")
                return
            close_dialog()

        save_button._md3_command = save_new_password
        cancel_button._md3_command = close_dialog
        save_button.bind("<ButtonRelease-1>", lambda event: (
            save_new_password() if 0 <= event.x <= save_button.winfo_width()
            and 0 <= event.y <= save_button.winfo_height() else None))
        cancel_button.bind("<ButtonRelease-1>", lambda event: (
            close_dialog() if 0 <= event.x <= cancel_button.winfo_width()
            and 0 <= event.y <= cancel_button.winfo_height() else None))
        save_button.bind("<Return>", lambda _: save_new_password())
        save_button.bind("<space>", lambda _: save_new_password())
        cancel_button.bind("<Return>", lambda _: close_dialog())
        cancel_button.bind("<space>", lambda _: close_dialog())
        dialog_entries = [new_entry, confirm_entry]
        if recovery_entry is not None:
            dialog_entries.insert(0, recovery_entry)
        for entry in dialog_entries:
            entry.bind("<Return>", lambda _: save_new_password())
        dialog.bind("<Escape>", lambda _: close_dialog())

        content.update_idletasks()
        width, height = self._draw_dialog_card(canvas, content)
        center_x = self.x + (self.w - width) // 2
        center_y = self.y + (self.h - height) // 2
        canvas.configure(width=width, height=height)
        dialog.geometry(f"{width}x{height}+{center_x}+{center_y}")
        focus_order = dialog_entries + [save_button, cancel_button]
        self._bind_focus_order(focus_order)
        dialog.protocol("WM_DELETE_WINDOW", close_dialog)
        dialog.grab_set()
        dialog.after_idle(new_entry.focus_force)

    def _reselect_region(self):
        self.root.withdraw()
        try:
            selector = RegionSelector(self.root, (self.x, self.y, self.w, self.h))
            region = selector.show()
        except Exception as e:
            print(f"Region selector error: {e}", file=sys.stderr)
            self.root.deiconify()
            self.entry.focus_force()
            return

        if region:
            previous = self.cfg.get("live_region")
            self.cfg["live_region"] = list(region)
            try:
                save_config(self.cfg)
            except OSError as e:
                if previous is None:
                    self.cfg.pop("live_region", None)
                else:
                    self.cfg["live_region"] = previous
                print(f"Could not save visible region: {e}", file=sys.stderr)
                self.root.deiconify()
                self.entry.focus_force()
                return
            self._rebuild_ui()
            return

        self.root.deiconify()
        self.entry.focus_force()

    def _rebuild_ui(self):
        crossfade = (
            not self.first_run
            and not self._transition_to_locked
            and getattr(self, "_title_label", None) is not None
            and self._title_label.cget("text") == "Set a password"
        )
        self._transition_to_locked = crossfade
        if self._error_hide_id:
            try:
                self.root.after_cancel(self._error_hide_id)
            except tk.TclError:
                pass
            self._error_hide_id = None
        error_animation_id = getattr(self.error, "_md3_animation_id", None)
        if error_animation_id:
            try:
                self.error.after_cancel(error_animation_id)
            except tk.TclError:
                pass
            self.error._md3_animation_id = None
        if self._title_animation_id:
            try:
                self.root.after_cancel(self._title_animation_id)
            except tk.TclError:
                pass
            self._title_animation_id = None
        self._canvas.destroy()
        self._entries = []
        self._focus_order = []
        self._build_ui()
        self.root.deiconify()
        self.entry.focus_force()
        if crossfade:
            self._animate_title_transition()

    def _error(self, text):
        if self._error_hide_id:
            self.root.after_cancel(self._error_hide_id)
        self._fade_error(self.error, self._error_text_item, text, True)
        self._error_hide_id = self.root.after(
            2500, lambda: self._fade_error(
                self.error, self._error_text_item, None, False
            )
        )

    def _fade_error(self, canvas, item, text, visible, step=0):
        animation_id = getattr(canvas, "_md3_animation_id", None)
        if animation_id:
            try:
                canvas.after_cancel(animation_id)
            except tk.TclError:
                pass
        if text is not None:
            canvas.itemconfigure(item, text=text)
        steps = 4
        alpha = step / steps if visible else 1 - step / steps
        color = _blend_hex(canvas.cget("bg"), self.tokens["error"], alpha)
        canvas.itemconfigure(item, fill=color)
        if step < steps:
            canvas._md3_animation_id = canvas.after(
                30, lambda: self._fade_error(
                    canvas, item, None, visible, step + 1
                )
            )
        else:
            canvas._md3_animation_id = None
            if not visible:
                canvas.itemconfigure(item, text="")

    def _animate_title_transition(self, step=0):
        if step <= 3:
            color = _blend_hex(
                self.tokens["on_surface"], self.tokens["surface_container"],
                step / 3,
            )
            self._title_label.configure(fg=color)
            if step == 3:
                self._title_label.configure(text=self._title_target)
        else:
            color = _blend_hex(
                self.tokens["surface_container"], self.tokens["on_surface"],
                (step - 3) / 3,
            )
            self._title_label.configure(fg=color)
        if step < 6:
            self._title_animation_id = self.root.after(
                30, lambda: self._animate_title_transition(step + 1)
            )
        else:
            self._title_animation_id = None
            self._transition_to_locked = False

    def _draw_dialog_card(self, canvas, content):
        S = self.scale
        width = content.winfo_reqwidth() + int(56 * S)
        height = content.winfo_reqheight() + int(56 * S)
        radius = 28 * S
        C = self.tokens
        rounded_rect(canvas, 0, 0, width, height, radius,
                     fill=C["outline"], outline=C["outline"])
        border = max(1, int(S))
        rounded_rect(canvas, border, border, width - border, height - border,
                     radius - border, fill=content.cget("bg"),
                     outline=content.cget("bg"))
        canvas.create_window(width / 2, height / 2, window=content, anchor="center")
        return width, height

    def _unlock(self):
        self.hook.stop()
        self.locked = False
        if self._error_hide_id:
            try:
                self.root.after_cancel(self._error_hide_id)
            except tk.TclError:
                pass
            self._error_hide_id = None
        error_animation_id = getattr(self.error, "_md3_animation_id", None)
        if error_animation_id:
            try:
                self.error.after_cancel(error_animation_id)
            except tk.TclError:
                pass
        if self._title_animation_id:
            try:
                self.root.after_cancel(self._title_animation_id)
            except tk.TclError:
                pass
            self._title_animation_id = None
        self._show_dashboard()
        self.root.protocol("WM_DELETE_WINDOW", self._exit_application)
        self._schedule_idle_check()

    def _show_dashboard(self):
        for child in self.root.winfo_children():
            child.destroy()
        self._canvas = None
        S = self.scale
        C = self.tokens
        self.root.overrideredirect(False)
        self.root.attributes("-topmost", False)
        self.root.configure(bg=C["surface"])
        self.root.title("SimpleLock")
        self.root.resizable(True, True)
        width = min(int(780 * S), max(int(320 * S), self.w - int(48 * S)))
        height = min(int(820 * S), max(int(320 * S), self.h - int(72 * S)))
        self.root.geometry(
            f"{width}x{height}+{self.x + (self.w - width) // 2}+"
            f"{self.y + (self.h - height) // 2}"
        )
        self.root.minsize(min(width, int(520 * S)), min(height, int(440 * S)))
        self.root.protocol("WM_DELETE_WINDOW", self._exit_application)

        shell = tk.Frame(self.root, bg=C["surface"], padx=int(20 * S),
                         pady=int(16 * S))
        shell.pack(fill="both", expand=True)
        tk.Label(shell, text="SimpleLock", font=self._font(24, "bold"),
                 bg=C["surface"], fg=C["on_surface"]).pack(anchor="w")
        self.status_label = tk.Label(
            shell, text="Unlocked", font=self._font(14),
            bg=C["surface"], fg=C["on_surface_variant"],
        )
        self.status_label.pack(anchor="w", pady=(int(4 * S), 0))

        action_row = tk.Frame(shell, bg=C["surface"])
        action_row.pack(fill="x", pady=(int(12 * S), int(8 * S)))
        self._make_button(
            action_row, "Lock now", self._lock_now, primary=True,
            width=int(150 * S),
        ).pack(side="left", padx=(0, int(8 * S)))
        self._make_button(
            action_row, "Exit SimpleLock", self._exit_application,
            width=int(170 * S),
        ).pack(side="left")

        tk.Label(
            shell,
            text=("SimpleLock is an app overlay, not the Windows secure lock screen. "
                  "Use Win+L while unlocked for Windows' built-in lock. "
                  "Emergency exit while locked: Ctrl+MWESIGWA X﹏X."),
            font=self._font(12), wraplength=int(740 * S), justify="left",
            bg=C["surface"], fg=C["on_surface_variant"],
        ).pack(anchor="w", pady=(0, int(10 * S)))

        viewport = tk.Frame(shell, bg=C["surface"])
        viewport.pack(fill="both", expand=True)
        settings_canvas = tk.Canvas(
            viewport, bg=C["surface"], highlightthickness=0, bd=0,
        )
        scrollbar = tk.Scrollbar(
            viewport, orient="vertical", command=settings_canvas.yview,
            bg=C["surface_container_high"], troughcolor=C["surface"],
            activebackground=C["primary"],
        )
        settings_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        settings_canvas.pack(side="left", fill="both", expand=True)
        settings = tk.Frame(settings_canvas, bg=C["surface"])
        settings_window = settings_canvas.create_window(
            0, 0, anchor="nw", window=settings
        )
        settings.bind(
            "<Configure>",
            lambda _: settings_canvas.configure(
                scrollregion=settings_canvas.bbox("all")
            ),
        )
        settings_canvas.bind(
            "<Configure>",
            lambda event: settings_canvas.itemconfigure(
                settings_window, width=event.width
            ),
        )

        self._build_idle_settings(settings)
        self._build_security_settings(settings)
        self._build_appearance_settings(settings)
        self._build_accessibility_settings(settings)
        self._build_region_settings(settings)
        if self.startup_error:
            tk.Label(
                shell, text=f"Windows startup setting error: {self.startup_error}",
                font=self._font(12), bg=C["surface"], fg=C["error"],
                wraplength=int(740 * S), justify="left",
            ).pack(anchor="w", pady=(int(6 * S), 0))
        self._update_palette_preview()
        self._update_idle_status()

    def _panel(self, parent, title):
        panel = tk.Frame(
            parent, bg=self.tokens["surface_container"],
            padx=int(16 * self.scale), pady=int(12 * self.scale),
        )
        panel.pack(fill="x", pady=(0, int(10 * self.scale)))
        tk.Label(
            panel, text=title, font=self._font(16, "bold"),
            bg=self.tokens["surface_container"], fg=self.tokens["on_surface"],
        ).pack(anchor="w", pady=(0, int(8 * self.scale)))
        return panel

    def _checkbutton(self, parent, text, variable, command):
        C = self.tokens
        return tk.Checkbutton(
            parent, text=text, variable=variable, command=command,
            font=self._font(13), anchor="w", bg=parent.cget("bg"),
            fg=C["on_surface"], activebackground=parent.cget("bg"),
            activeforeground=C["on_surface"], selectcolor=C["surface_variant"],
            highlightthickness=0, bd=0,
        )

    def _build_idle_settings(self, parent):
        S = self.scale
        C = self.tokens
        panel = self._panel(parent, "Automatic locking")
        row = tk.Frame(panel, bg=C["surface_container"])
        row.pack(fill="x")
        tk.Label(row, text="Lock after idle", font=self._font(13),
                 bg=C["surface_container"], fg=C["on_surface"]).pack(side="left")
        self.timeout_var = tk.StringVar(
            value=str(self.cfg["idle_timeout_minutes"])
        )
        timeout = tk.Spinbox(
            row, from_=0, to=1440, width=6, textvariable=self.timeout_var,
            font=self._font(13), bg=C["surface_variant"], fg=C["on_surface"],
            insertbackground=C["primary"], buttonbackground=C["surface_variant"],
            relief="flat", bd=0,
        )
        timeout.pack(side="left", padx=(int(10 * S), int(6 * S)))
        tk.Label(row, text="minutes (0 disables)", font=self._font(12),
                 bg=C["surface_container"], fg=C["on_surface_variant"]).pack(side="left")
        self._make_button(
            row, "Apply", self._apply_idle_timeout, width=int(88 * S)
        ).pack(side="left", padx=(int(10 * S), 0))

        self.startup_var = tk.BooleanVar(value=self.cfg["start_with_windows"])
        self._checkbutton(
            panel, "Start SimpleLock with Windows", self.startup_var,
            self._toggle_startup,
        ).pack(anchor="w", pady=(int(8 * S), 0))

    def _build_security_settings(self, parent):
        S = self.scale
        C = self.tokens
        panel = self._panel(parent, "Password recovery")
        self.recovery_var = tk.BooleanVar(
            value=self.cfg["require_recovery_pin"]
        )
        self._checkbutton(
            panel, "Require a recovery PIN to reset the password",
            self.recovery_var, self._toggle_recovery_pin,
        ).pack(anchor="w")
        self._make_button(
            panel, "Set or change recovery PIN", self._prompt_set_recovery_pin,
            width=int(250 * S),
        ).pack(anchor="w", pady=(int(6 * S), 0))
        tk.Label(
            panel,
            text=("Without PIN protection, anyone at this PC can reset the "
                  "password. The PIN is stored as a PBKDF2 hash."),
            font=self._font(12), wraplength=int(700 * S), justify="left",
            bg=C["surface_container"], fg=C["on_surface_variant"],
        ).pack(anchor="w", pady=(int(8 * S), 0))

    def _build_appearance_settings(self, parent):
        S = self.scale
        C = self.tokens
        panel = self._panel(parent, "Palette")
        row = tk.Frame(panel, bg=C["surface_container"])
        row.pack(fill="x")
        self._make_button(
            row, "Choose seed color", self._choose_seed_color,
            width=int(190 * S),
        ).pack(side="left")
        tk.Label(
            row, text=self.seed_color, font=self._font(13),
            bg=C["surface_container"], fg=C["on_surface_variant"],
        ).pack(side="left", padx=(int(10 * S), 0))
        self.palette_preview = tk.Canvas(
            panel, width=int(360 * S), height=int(44 * S),
            bg=C["surface_container"], highlightthickness=0, bd=0,
        )
        self.palette_preview.pack(anchor="w", pady=(int(10 * S), 0))
        tk.Label(
            panel, text="Preview applies to the next lock screen.",
            font=self._font(12), bg=C["surface_container"],
            fg=C["on_surface_variant"],
        ).pack(anchor="w", pady=(int(4 * S), 0))

    def _build_accessibility_settings(self, parent):
        panel = self._panel(parent, "Accessibility")
        settings = (
            ("show_password", "Show password text"),
            ("large_text", "Use larger text"),
            ("high_contrast", "Use high-contrast colors"),
        )
        for key, label in settings:
            variable = tk.BooleanVar(value=self.cfg[key])
            self._checkbutton(
                panel, label, variable,
                lambda key=key, variable=variable:
                    self._save_accessibility_setting(key, variable),
            ).pack(anchor="w")

    def _build_region_settings(self, parent):
        S = self.scale
        C = self.tokens
        panel = self._panel(parent, "Visible region presets")
        self.region_status_label = tk.Label(
            panel, text=self._format_region(self.cfg.get("live_region")),
            font=self._font(12), bg=C["surface_container"],
            fg=C["on_surface_variant"],
        )
        self.region_status_label.pack(anchor="w", pady=(0, int(8 * S)))
        action_row = tk.Frame(panel, bg=C["surface_container"])
        action_row.pack(anchor="w", pady=(0, int(8 * S)))
        self._make_button(
            action_row, "Choose visible region", self._choose_region_from_dashboard,
            width=int(210 * S),
        ).pack(side="left", padx=(0, int(8 * S)))
        self._make_button(
            action_row, "Save current as preset", self._save_region_preset,
            width=int(210 * S),
        ).pack(side="left")
        self.preset_listbox = tk.Listbox(
            panel, height=4, font=self._font(12),
            bg=C["surface_variant"], fg=C["on_surface"],
            selectbackground=C["primary"], selectforeground=C["on_primary"],
            highlightthickness=0, relief="flat", activestyle="none",
        )
        self.preset_listbox.pack(fill="x")
        preset_actions = tk.Frame(panel, bg=C["surface_container"])
        preset_actions.pack(anchor="w", pady=(int(8 * S), 0))
        self._make_button(
            preset_actions, "Apply preset", self._apply_region_preset,
            width=int(150 * S),
        ).pack(side="left", padx=(0, int(8 * S)))
        self._make_button(
            preset_actions, "Remove preset", self._remove_region_preset,
            width=int(160 * S),
        ).pack(side="left")
        self._refresh_preset_list()

    def _update_palette_preview(self):
        canvas = getattr(self, "palette_preview", None)
        if canvas is None or not canvas.winfo_exists():
            return
        canvas.delete("all")
        S = self.scale
        roles = ("primary", "primary_container", "surface_variant", "error")
        swatch_width = 72 * S
        for index, role in enumerate(roles):
            x0 = index * 88 * S
            rounded_rect(
                canvas, x0, 0, x0 + swatch_width, 32 * S, 8 * S,
                fill=self.tokens[role], outline=self.tokens[role],
            )
            canvas.create_text(
                x0 + swatch_width / 2, 39 * S, text=role.replace("_", " "),
                font=self._font(8), fill=self.tokens["on_surface_variant"],
            )

    def _persist_setting(self, key, value):
        previous = self.cfg.get(key)
        self.cfg[key] = value
        try:
            save_config(self.cfg)
        except OSError as exc:
            if previous is None:
                self.cfg.pop(key, None)
            else:
                self.cfg[key] = previous
            messagebox.showerror("SimpleLock", f"Could not save setting: {exc}",
                                 parent=self.root)
            return False
        return True

    def _apply_idle_timeout(self):
        try:
            value = int(self.timeout_var.get())
        except ValueError:
            messagebox.showerror("SimpleLock", "Enter a whole number from 0 to 1440.",
                                 parent=self.root)
            self.timeout_var.set(str(self.cfg["idle_timeout_minutes"]))
            return
        if not 0 <= value <= 1440:
            messagebox.showerror("SimpleLock", "Enter a whole number from 0 to 1440.",
                                 parent=self.root)
            self.timeout_var.set(str(self.cfg["idle_timeout_minutes"]))
            return
        if self._persist_setting("idle_timeout_minutes", value):
            self._update_idle_status()

    def _toggle_startup(self):
        enabled = bool(self.startup_var.get())
        previous = self.cfg["start_with_windows"]
        try:
            set_startup_enabled(enabled)
            self.cfg["start_with_windows"] = enabled
            save_config(self.cfg)
        except OSError as exc:
            self.cfg["start_with_windows"] = previous
            self.startup_var.set(previous)
            self.startup_error = str(exc)
            try:
                set_startup_enabled(previous)
                save_config(self.cfg)
            except OSError as rollback_error:
                print(f"Could not restore startup setting: {rollback_error}",
                      file=sys.stderr)
            messagebox.showerror("SimpleLock", f"Could not update startup: {exc}",
                                 parent=self.root)
            return
        self.startup_error = None
        self._show_dashboard()

    def _toggle_recovery_pin(self):
        enabled = bool(self.recovery_var.get())
        if enabled and not self.cfg.get("recovery_pin"):
            if not self._prompt_set_recovery_pin():
                self.recovery_var.set(False)
                return
        if not self._persist_setting("require_recovery_pin", enabled):
            self.recovery_var.set(not enabled)

    def _prompt_set_recovery_pin(self):
        self._idle_suspend_count += 1
        try:
            return self._prompt_set_recovery_pin_dialog()
        finally:
            self._idle_suspend_count -= 1

    def _prompt_set_recovery_pin_dialog(self):
        pin = simpledialog.askstring(
            "Recovery PIN", "Enter a new recovery PIN (at least 4 characters):",
            show="\u2022", parent=self.root,
        )
        if pin is None:
            return False
        if len(pin) < 4:
            messagebox.showerror("Recovery PIN", "Use at least 4 characters.",
                                 parent=self.root)
            return False
        confirmation = simpledialog.askstring(
            "Recovery PIN", "Confirm the new recovery PIN:",
            show="\u2022", parent=self.root,
        )
        if confirmation is None:
            return False
        if pin != confirmation:
            messagebox.showerror("Recovery PIN", "PINs don't match.",
                                 parent=self.root)
            return False
        previous = self.cfg.get("recovery_pin")
        self.cfg["recovery_pin"] = hash_password(pin)
        try:
            save_config(self.cfg)
        except OSError as exc:
            if previous is None:
                self.cfg.pop("recovery_pin", None)
            else:
                self.cfg["recovery_pin"] = previous
            messagebox.showerror("Recovery PIN", f"Could not save PIN: {exc}",
                                 parent=self.root)
            return False
        return True

    def _save_accessibility_setting(self, key, variable):
        value = bool(variable.get())
        if not self._persist_setting(key, value):
            variable.set(not value)
            return
        if key == "high_contrast":
            self.tokens = md3_tokens(
                self.seed_color, high_contrast=self.cfg["high_contrast"]
            )
        if key in ("high_contrast", "large_text"):
            self._show_dashboard()

    def _choose_seed_color(self):
        self._idle_suspend_count += 1
        try:
            _, selected = colorchooser.askcolor(
                color=self.seed_color, parent=self.root, title="Choose seed color"
            )
        finally:
            self._idle_suspend_count -= 1
        if selected is None:
            return
        previous = self.seed_color
        self.seed_color = selected.upper()
        if not self._persist_setting("seed_color", self.seed_color):
            self.seed_color = previous
            return
        self.tokens = md3_tokens(
            self.seed_color, high_contrast=self.cfg["high_contrast"]
        )
        self._show_dashboard()

    def _region_is_valid(self, region):
        return (
            isinstance(region, (list, tuple)) and len(region) == 4
            and all(isinstance(value, int) for value in region)
            and region[2] > 0 and region[3] > 0
        )

    def _format_region(self, region):
        if not self._region_is_valid(region):
            return "No visible region selected."
        x, y, width, height = region
        return f"Current region: {width} × {height} at ({x}, {y})"

    def _choose_region_from_dashboard(self):
        self.root.withdraw()
        try:
            selector = RegionSelector(self.root, (self.x, self.y, self.w, self.h))
            region = selector.show()
        except Exception as exc:
            self.root.deiconify()
            messagebox.showerror("Visible region", str(exc), parent=self.root)
            return
        if region:
            previous = self.cfg.get("live_region")
            self.cfg["live_region"] = list(region)
            try:
                save_config(self.cfg)
            except OSError as exc:
                if previous is None:
                    self.cfg.pop("live_region", None)
                else:
                    self.cfg["live_region"] = previous
                self.root.deiconify()
                messagebox.showerror("Visible region", f"Could not save: {exc}",
                                     parent=self.root)
                return
        self.root.deiconify()
        self.region_status_label.configure(
            text=self._format_region(self.cfg.get("live_region"))
        )

    def _preset_records(self):
        records = []
        presets = self.cfg.get("region_presets", [])
        if not isinstance(presets, list):
            return records
        for preset in presets:
            if (isinstance(preset, dict) and isinstance(preset.get("name"), str)
                    and preset["name"].strip()
                    and self._region_is_valid(preset.get("region"))):
                records.append(preset)
        return records

    def _refresh_preset_list(self):
        if not hasattr(self, "preset_listbox") or not self.preset_listbox.winfo_exists():
            return
        self._preset_rows = self._preset_records()
        self.preset_listbox.delete(0, "end")
        for preset in self._preset_rows:
            self.preset_listbox.insert("end", preset["name"])

    def _save_region_preset(self):
        region = self.cfg.get("live_region")
        if not self._region_is_valid(region):
            messagebox.showinfo("Visible region", "Choose a visible region first.",
                                parent=self.root)
            return
        self._idle_suspend_count += 1
        try:
            name = simpledialog.askstring(
                "Save region preset", "Preset name:", parent=self.root
            )
        finally:
            self._idle_suspend_count -= 1
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showerror("Visible region", "Enter a preset name.",
                                 parent=self.root)
            return
        presets = self._preset_records()
        if any(preset["name"].casefold() == name.casefold() for preset in presets):
            messagebox.showerror("Visible region", "That preset name already exists.",
                                 parent=self.root)
            return
        new_presets = presets + [
            {"name": name, "region": list(region)}
        ]
        if self._persist_setting("region_presets", new_presets):
            self._refresh_preset_list()

    def _apply_region_preset(self):
        selection = self.preset_listbox.curselection()
        if not selection:
            return
        preset = self._preset_rows[selection[0]]
        previous = self.cfg.get("live_region")
        self.cfg["live_region"] = list(preset["region"])
        try:
            save_config(self.cfg)
        except OSError as exc:
            if previous is None:
                self.cfg.pop("live_region", None)
            else:
                self.cfg["live_region"] = previous
            messagebox.showerror("Visible region", f"Could not apply preset: {exc}",
                                 parent=self.root)
            return
        self.region_status_label.configure(
            text=self._format_region(self.cfg["live_region"])
        )

    def _remove_region_preset(self):
        selection = self.preset_listbox.curselection()
        if not selection:
            return
        presets = list(self._preset_rows)
        presets.pop(selection[0])
        if self._persist_setting("region_presets", presets):
            self._refresh_preset_list()

    def _schedule_idle_check(self):
        if not self.locked and self._idle_after_id is None:
            self._idle_after_id = self.root.after(1000, self._check_idle)

    def _update_idle_status(self):
        if self.locked or not hasattr(self, "status_label"):
            return
        timeout = self.cfg["idle_timeout_minutes"]
        if timeout <= 0:
            self.status_label.configure(text="Unlocked · automatic locking is disabled")
            return
        try:
            seconds_left = max(0, timeout * 60 - int(idle_seconds()))
        except OSError as exc:
            self.status_label.configure(
                text=f"Unlocked · idle monitor error: {exc}", fg=self.tokens["error"]
            )
            return
        minutes, seconds = divmod(seconds_left, 60)
        self.status_label.configure(
            text=f"Unlocked · locks after inactivity in {minutes:02d}:{seconds:02d}",
            fg=self.tokens["on_surface_variant"],
        )

    def _check_idle(self):
        self._idle_after_id = None
        if self.locked:
            return
        if (self._idle_suspend_count or self.root.state() == "withdrawn"
                or self.root.grab_current() is not None):
            self._schedule_idle_check()
            return
        timeout = self.cfg["idle_timeout_minutes"]
        if timeout > 0:
            try:
                if idle_seconds() >= timeout * 60:
                    self._lock_now()
                    return
            except OSError as exc:
                self.status_label.configure(
                    text=f"Idle monitor error: {exc}", fg=self.tokens["error"]
                )
        self._update_idle_status()
        self._schedule_idle_check()

    def _lock_now(self):
        if self.locked:
            return
        if self._idle_after_id:
            try:
                self.root.after_cancel(self._idle_after_id)
            except tk.TclError:
                pass
            self._idle_after_id = None
        self.root.withdraw()
        for child in self.root.winfo_children():
            child.destroy()
        self._canvas = None
        self._entries = []
        self._focus_order = []
        self.locked = True
        self._transition_to_locked = False
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=MAGIC_COLOR)
        self.root.geometry(f"{self.w}x{self.h}+{self.x}+{self.y}")
        self._build_ui()
        self.root.deiconify()
        self.hook.start()

    def _exit_application(self):
        if self._idle_after_id:
            try:
                self.root.after_cancel(self._idle_after_id)
            except tk.TclError:
                pass
            self._idle_after_id = None
        self.hook.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _emergency_exit(self):
        try: self.hook.stop()
        finally: os._exit(0)

    # -- timers ------------------------------------------------------------ #
    def _poll(self):
        try:
            while True:
                if self.events.get_nowait() == "emergency":
                    self._emergency_exit()
        except queue.Empty:
            pass
        try: self.root.after(150, self._poll)
        except tk.TclError: pass

    def _refocus(self):
        try:
            if self.locked and self.root.state() != "withdrawn":
                if self.root.focus_displayof() is None:
                    self.root.focus_force()
                if self.root.focus_get() not in self._focus_order:
                    self._entries[0].focus_set()
        except tk.TclError:
            return
        try: self.root.after(500, self._refocus)
        except tk.TclError: pass

    def _keep_on_top(self):
        try:
            if self.locked:
                self.root.attributes("-topmost", True)
                self.root.lift()
        except tk.TclError:
            return
        try: self.root.after(1000, self._keep_on_top)
        except tk.TclError: pass

    def run(self):
        self.hook.start()
        self.root.after(50,   self._refocus)
        self.root.after(150,  self._poll)
        self.root.after(1000, self._keep_on_top)
        self.root.mainloop()


def main():
    enable_dpi_awareness()
    LockScreen().run()


if __name__ == "__main__":
    main()