import argparse
import asyncio
import ctypes
import json
import logging
import os
import queue
import re
import shutil
import sys
import threading
import time
import winreg
from ctypes import wintypes

# --- DPI AWARENESS FIX ---
# Verhindert verschwommene Schrift auf hochauflösenden Displays (wie Laptops)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

from bleak import BleakScanner, BleakClient
import keyboard
import pystray
from PIL import Image

# --- MODERNE WIN 11 THEMES ---
try:
    import sv_ttk

    HAS_SV_TTK = True
except ImportError:
    HAS_SV_TTK = False

try:
    import pywinstyles

    HAS_MICA = True
except ImportError:
    HAS_MICA = False

HAS_AI = False
try:
    from google import genai  # type: ignore
    from google.genai import types  # type: ignore

    HAS_AI = True
except ImportError:
    HAS_AI = False

APP_NAME = "Remote-Switch"
MUTEX_NAME = "RemoteSwitchAppMutex"
SERVICE_UUID = "12345678-1234-1234-1234-1234567890ab"
CHAR_BUTTON_UUID = "12345678-1234-1234-1234-1234567890ac"
CHAR_BATTERY_UUID = "12345678-1234-1234-1234-1234567890ad"
CHAR_OTA_DATA_UUID = "12345678-1234-1234-1234-1234567890af"
HOTKEY_MAX_LENGTH = 120
# Erlaubt übliche Tastenkombinationen (z. B. ctrl+shift+s, pagedown, print screen).
HOTKEY_RE = re.compile(r"^[A-Za-z0-9 +_\-*,.]+$")
DEFAULT_CONFIG = {
    "btn1_action": "pagedown",
    "btn1_app": "",
    "btn1_mode": "auto",
    "btn2_action": "pageup",
    "btn2_app": "",
    "btn2_mode": "auto",
    "btn3_action": "print screen",
    "btn3_app": "",
    "btn3_mode": "auto",
}
NO_APP_LABEL = "— Keine (aktives Fenster) —"
MODE_LABELS = {"auto": "Auto", "background": "Hintergrund", "focus": "Fokus"}
APP_ALIASES = {
    "onenote": "ONENOTE.EXE",
    "one note": "ONENOTE.EXE",
    "word": "WINWORD.EXE",
    "microsoft word": "WINWORD.EXE",
    "excel": "EXCEL.EXE",
    "powerpoint": "POWERPNT.EXE",
    "notepad": "NOTEPAD.EXE",
    "editor": "NOTEPAD.EXE",
    "chrome": "CHROME.EXE",
    "google chrome": "CHROME.EXE",
    "edge": "MSEDGE.EXE",
    "microsoft edge": "MSEDGE.EXE",
    "firefox": "FIREFOX.EXE",
}

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MAPVK_VK_TO_VSC = 0

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

try:
    user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
except Exception:
    pass

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR

LEGACY_CONFIG_FILE = os.path.join(APP_DIR, "remote_config.json")
LOG = logging.getLogger(APP_NAME)


def _acquire_single_instance_mutex():
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == 183:
        print("App läuft bereits!")
        sys.exit(0)
    return handle


_MUTEX_HANDLE = _acquire_single_instance_mutex()


def setup_logging():
    log_dir = os.path.join(os.environ.get("LOCALAPPDATA", APP_DIR), APP_NAME)
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "remote-switch.log")
        handlers = [logging.FileHandler(log_file, encoding="utf-8"), logging.StreamHandler()]
    except Exception:
        handlers = [logging.StreamHandler()]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


def resolve_config_file():
    appdata = os.environ.get("APPDATA")
    if appdata:
        preferred_dir = os.path.join(appdata, APP_NAME)
        preferred = os.path.join(preferred_dir, "remote_config.json")
        try:
            os.makedirs(preferred_dir, exist_ok=True)
            if os.path.exists(LEGACY_CONFIG_FILE) and not os.path.exists(preferred):
                shutil.copy2(LEGACY_CONFIG_FILE, preferred)
                LOG.info("Konfiguration nach %%APPDATA%% migriert: %s", preferred)
            return preferred
        except Exception as exc:
            LOG.warning("Konnte %%APPDATA%%-Konfigurationspfad nicht verwenden: %s", exc)
    return LEGACY_CONFIG_FILE


CONFIG_FILE = resolve_config_file()
CREDENTIAL_TARGET = f"{APP_NAME}/GeminiAPIKey"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2


class CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_credential_secret(target=CREDENTIAL_TARGET):
    cred_ptr = ctypes.POINTER(CREDENTIAL)()
    try:
        ok = ctypes.windll.advapi32.CredReadW(wintypes.LPCWSTR(target), CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr))
        if not ok or not cred_ptr:
            return ""
        cred = cred_ptr.contents
        if cred.CredentialBlobSize and cred.CredentialBlob:
            blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return blob.decode("utf-16-le", errors="ignore").rstrip("\x00").strip()
        return ""
    except Exception as exc:
        LOG.info("Credential Manager konnte nicht gelesen werden: %s", exc)
        return ""
    finally:
        try:
            if cred_ptr:
                ctypes.windll.advapi32.CredFree(cred_ptr)
        except Exception:
            pass


def write_credential_secret(secret, target=CREDENTIAL_TARGET):
    secret = str(secret or "")
    blob = secret.encode("utf-16-le")
    blob_buffer = (ctypes.c_byte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIAL()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = None
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(blob_buffer, ctypes.POINTER(ctypes.c_byte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = APP_NAME
    try:
        ok = ctypes.windll.advapi32.CredWriteW(ctypes.byref(cred), 0)
        if not ok:
            raise ctypes.WinError()
        return True
    except Exception as exc:
        LOG.warning("Credential Manager konnte nicht geschrieben werden: %s", exc)
        return False


def delete_credential_secret(target=CREDENTIAL_TARGET):
    try:
        ok = ctypes.windll.advapi32.CredDeleteW(wintypes.LPCWSTR(target), CRED_TYPE_GENERIC, 0)
        if not ok:
            err = ctypes.get_last_error()
            if err != 1168:  # ERROR_NOT_FOUND
                raise ctypes.WinError(err)
        return True
    except Exception as exc:
        LOG.info("Credential Manager-Eintrag konnte nicht gelöscht werden: %s", exc)
        return False


def extract_icon():
    icon_dest = os.path.join(APP_DIR, "icon.ico")
    if os.path.exists(icon_dest):
        return icon_dest
    icon_source = os.path.join(BUNDLE_DIR, "icon.ico")
    if os.path.exists(icon_source):
        try:
            shutil.copy2(icon_source, icon_dest)
            return icon_dest
        except Exception as exc:
            LOG.warning("Icon-Extraktion fehlgeschlagen: %s", exc)
    return icon_dest


ICON_PATH = extract_icon()


def normalize_hotkey(value):
    if value is None:
        return ""
    text = str(value).strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s*\+\s*", "+", text)
    if not text:
        return ""
    if len(text) > HOTKEY_MAX_LENGTH:
        raise ValueError(f"Hotkey ist zu lang (max. {HOTKEY_MAX_LENGTH} Zeichen).")
    if not HOTKEY_RE.fullmatch(text):
        raise ValueError(
            "Ungültiger Hotkey. Erlaubt sind Buchstaben, Zahlen, Leerzeichen, +, -, _, * und Komma."
        )
    return text


def validate_hotkey(value):
    try:
        return normalize_hotkey(value)
    except ValueError:
        return ""


def normalize_process_name(value):
    text = os.path.basename(str(value or "").strip().strip('"')).upper()
    if not text:
        return ""
    if not text.lower().endswith(".exe"):
        text += ".EXE"
    return text


def _process_image_name(pid):
    handle = None
    try:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        buffer = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            return os.path.basename(buffer.value).upper()
    except Exception:
        pass
    finally:
        if handle:
            kernel32.CloseHandle(handle)
    return ""


def _window_details(hwnd):
    try:
        if not user32.IsWindowVisible(hwnd):
            return None
        title_length = user32.GetWindowTextLengthW(hwnd)
        if title_length <= 0:
            return None
        title_buffer = ctypes.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        title = title_buffer.value.strip()
        if not title:
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = _process_image_name(pid.value)
        if not exe:
            return None
        return {"hwnd": hwnd, "pid": pid.value, "exe": exe, "title": title}
    except Exception:
        return None


def enumerate_app_windows():
    windows = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def collect(hwnd, _lparam):
        details = _window_details(hwnd)
        if details:
            windows.append(details)
        return True

    callback = callback_type(collect)
    try:
        user32.EnumWindows(callback, 0)
    except Exception as exc:
        LOG.debug("Windows-Fenster konnten nicht ermittelt werden: %s", exc)
    return windows


def enumerate_running_apps():
    # EnumWindows liefert Fenster in Z-Order; pro Prozess zuerst das jüngste sichtbare Fenster behalten.
    apps = {}
    for window in enumerate_app_windows():
        apps.setdefault(window["exe"], window["title"])
    return apps


VK_CODES = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "pause": 0x13, "caps lock": 0x14, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "page up": 0x21, "pageup": 0x21, "pgup": 0x21,
    "page down": 0x22, "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "print screen": 0x2C, "prtsc": 0x2C,
    "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "windows": 0x5B,
    "num lock": 0x90, "scroll lock": 0x91,
    ";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE,
    "/": 0xBF, "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}


def _virtual_key(key):
    key = key.strip().lower()
    if key in VK_CODES:
        return VK_CODES[key]
    if len(key) == 1 and key.isalpha():
        return ord(key.upper())
    if len(key) == 1 and key.isdigit():
        return ord(key)
    if re.fullmatch(r"f(?:[1-9]|1\d|2[0-4])", key):
        return 0x70 + int(key[1:]) - 1
    raise ValueError(f"Tastennamen kann Windows nicht als Hintergrundtaste senden: {key!r}")


def _key_lparam(vk, keyup=False):
    scan = user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)
    extended = vk in {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x6F}
    value = 1 | (scan << 16) | ((1 if extended else 0) << 24)
    if keyup:
        value |= (1 << 30) | (1 << 31)
    return value


def send_background(hwnd, action):
    # Only use PostMessage for target-app key handling; OS-global Print Screen is unreliable this way.
    if action == "print screen":
        raise ValueError("Print Screen kann nicht zuverlässig im Hintergrund gesendet werden.")
    pieces = action.split("+")
    if not pieces or any(not part.strip() for part in pieces):
        raise ValueError("Ungültige Tastenkombination für Hintergrundmodus.")
    key_codes = [_virtual_key(piece) for piece in pieces]
    modifiers = key_codes[:-1]
    main_key = key_codes[-1]
    sequence = [(vk, False) for vk in modifiers]
    sequence.extend(((main_key, False), (main_key, True)))
    sequence.extend((vk, True) for vk in reversed(modifiers))
    for vk, is_keyup in sequence:
        msg = WM_KEYUP if is_keyup else WM_KEYDOWN
        if not user32.PostMessageW(hwnd, msg, vk, _key_lparam(vk, is_keyup)):
            raise ctypes.WinError()


def find_target_window(exe):
    normalized = normalize_process_name(exe)
    for window in enumerate_app_windows():
        if window["exe"] == normalized:
            return window["hwnd"]
    return None


def send_with_focus(hwnd, action):
    previous = user32.GetForegroundWindow()
    target_thread = user32.GetWindowThreadProcessId(hwnd, None)
    current_thread = kernel32.GetCurrentThreadId()
    attached = False
    try:
        if target_thread and current_thread != target_thread:
            attached = bool(user32.AttachThreadInput(current_thread, target_thread, True))
        user32.SetForegroundWindow(hwnd)
        deadline = time.time() + 0.5
        while time.time() < deadline and user32.GetForegroundWindow() != hwnd:
            time.sleep(0.01)
        if user32.GetForegroundWindow() != hwnd:
            raise RuntimeError("Das Zielfenster konnte nicht in den Vordergrund gebracht werden.")
        time.sleep(0.06)
        keyboard.send(action)
        time.sleep(0.08)
    finally:
        if attached:
            try:
                user32.AttachThreadInput(current_thread, target_thread, False)
            except Exception:
                pass
        if previous and previous != hwnd and user32.IsWindow(previous):
            previous_thread = user32.GetWindowThreadProcessId(previous, None)
            attached_back = False
            try:
                if previous_thread and current_thread != previous_thread:
                    attached_back = bool(user32.AttachThreadInput(current_thread, previous_thread, True))
                user32.SetForegroundWindow(previous)
                time.sleep(0.05)
            finally:
                if attached_back:
                    user32.AttachThreadInput(current_thread, previous_thread, False)


class BluetoothRemoteApp:
    def __init__(self, root, startup_delay=0, start_hidden=False):
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("900x900")
        self.root.minsize(820, 800)
        if os.path.exists(ICON_PATH):
            try:
                self.root.iconbitmap(default=ICON_PATH)
            except Exception:
                pass

        if HAS_SV_TTK:
            sv_ttk.set_theme("dark")

        if HAS_MICA:
            try:
                pywinstyles.apply_style(self.root, "mica")
                pywinstyles.change_header_color(self.root, color="#1c1c1c")
            except Exception:
                pass

        self.client = None
        self.connected = False
        self.battery_level = 0
        self._battery_notify_enabled = False
        self._last_ble_activity = 0.0
        self.startup_delay = startup_delay
        self.tray_icon = None
        self._closing = False

        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)

        self.config = dict(DEFAULT_CONFIG)
        self.api_key = ""
        self.action_queue = queue.Queue()
        self.running_apps = {}
        self._app_display_to_exe = {}
        self.app_combos = {}
        self.mode_combos = {}
        self.load_config()
        self.setup_ui()
        self.setup_tray_icon()
        self.action_worker = threading.Thread(target=self.process_actions, daemon=True, name="key-action-worker")
        self.action_worker.start()
        self.refresh_app_choices()
        self.root.after(3000, self.periodic_app_refresh)

        if start_hidden:
            self.root.after(100, self.hide_window)

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.start_async_loop, daemon=True, name="ble-loop")
        self.thread.start()

    def setup_ui(self):
        style = ttk.Style()
        style.configure("Accent.TButton", font=("Segoe UI Variable Display", 13, "bold"), padding=10)
        style.configure("KI.TButton", font=("Segoe UI Variable Text", 11, "bold"), padding=5)

        container = ttk.Frame(self.root, padding=18)
        container.pack(fill="both", expand=True)

        header = ttk.Frame(container)
        header.pack(fill="x", pady=(0, 20))

        self.lbl_status = ttk.Label(
            header,
            text="Suche Gerät...",
            font=("Segoe UI Variable Display", 14, "bold"),
            foreground="#38bdf8",
        )
        self.lbl_status.pack(side="left")

        btn_reconnect = ttk.Button(header, text="🔄 Reconnect", command=self.force_reconnect)
        btn_reconnect.pack(side="right")

        self.lbl_battery = ttk.Label(container, text="🔋 Akku: --%", font=("Segoe UI Variable Display", 18))
        self.lbl_battery.pack(pady=(10, 25))

        lbl_settings_title = ttk.Label(
            container, text=" Tasten Konfiguration ", font=("Segoe UI Variable Display", 11, "bold")
        )
        frame_settings = ttk.LabelFrame(container, labelwidget=lbl_settings_title, padding=15)
        frame_settings.pack(fill="x", pady=10)

        # OTA Button (klein unten)
        btn_ota = ttk.Button(container, text="?? Firmware Update (OTA)", command=self.trigger_ota)
        btn_ota.pack(pady=5)

        def create_key_row(parent, label_text, default_val, btn_num):
            row = ttk.Frame(parent)
            row.pack(fill="x", pady=(6, 1))
            ttk.Label(row, text=label_text, font=("Segoe UI Variable Text", 12), width=15).pack(
                side="left", anchor="w"
            )
            entry = ttk.Entry(row, font=("Segoe UI Variable Text", 12))
            entry.insert(0, default_val)
            entry.pack(side="left", padx=8, expand=True, fill="x")
            ai_btn = ttk.Button(row, text="✨ KI Config", command=lambda: self.ask_ai(btn_num), style="KI.TButton")
            ai_btn.pack(side="right")

            options = ttk.Frame(parent)
            options.pack(fill="x", pady=(0, 7))
            ttk.Label(options, text="Ziel-App:", width=11).pack(side="left", anchor="w")
            app_combo = ttk.Combobox(options, state="readonly", width=37, postcommand=self.refresh_app_choices)
            app_combo.pack(side="left", padx=(2, 14), fill="x", expand=True)
            app_combo.set(self.config.get(f"btn{btn_num}_app", "") or NO_APP_LABEL)
            ttk.Label(options, text="Ausführung:").pack(side="left", padx=(0, 5))
            mode_combo = ttk.Combobox(options, state="readonly", width=14, values=list(MODE_LABELS.values()))
            mode_combo.pack(side="right")
            mode_combo.set(MODE_LABELS.get(self.config.get(f"btn{btn_num}_mode", "auto"), "Auto"))
            self.app_combos[btn_num] = app_combo
            self.mode_combos[btn_num] = mode_combo
            return entry

        self.entry_btn1 = create_key_row(frame_settings, "Taste 1 (Next):", self.config["btn1_action"], 1)
        self.entry_btn2 = create_key_row(frame_settings, "Taste 2 (Prev):", self.config["btn2_action"], 2)
        self.entry_btn3 = create_key_row(frame_settings, "Beide Tasten:", self.config["btn3_action"], 3)

        ttk.Label(
            frame_settings,
            text="Auto sendet einfache Tasten im Hintergrund; Tastenkombinationen verwenden kurz den Fokus-Fallback.",
            foreground="#94a3b8",
            wraplength=800,
            justify="left",
        ).pack(anchor="w", pady=(0, 4))
        btn_save = ttk.Button(frame_settings, text="💾 Speichern", command=self.save_config, style="Accent.TButton")
        btn_save.pack(fill="x", pady=(15, 0))

        lbl_api_title = ttk.Label(
            container, text=" Google Gemini API Key ", font=("Segoe UI Variable Display", 11, "bold")
        )
        frame_api = ttk.LabelFrame(container, labelwidget=lbl_api_title, padding=15)
        frame_api.pack(fill="x", pady=15)

        self.entry_api = ttk.Entry(frame_api, show="*", font=("Segoe UI Variable Text", 13))
        self.entry_api.insert(0, self.api_key)
        self.entry_api.pack(fill="x")
        ttk.Label(
            frame_api,
            text="Der eingegebene API-Key wird beim Speichern automatisch in der Windows Anmeldeinformationsverwaltung abgelegt. Optional kann REMOTE_SWITCH_GEMINI_API_KEY als Umgebungsvariable gesetzt werden (hat Vorrang).",
            font=("Segoe UI Variable Text", 9),
            foreground="#94a3b8",
            wraplength=680,
            justify="left",
        ).pack(anchor="w", pady=(8, 0))

        self.var_autostart = tk.BooleanVar(value=self.is_autostart_enabled())
        switch_style = "Switch.TCheckbutton" if HAS_SV_TTK else ""
        cb_autostart = ttk.Checkbutton(
            container,
            text="Automatisch mit Windows starten",
            variable=self.var_autostart,
            command=self.toggle_autostart,
            style=switch_style,
        )
        cb_autostart.pack(side="bottom", pady=(12, 8), anchor="w")

    def is_autostart_enabled(self):
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_READ,
            )
            winreg.QueryValueEx(key, APP_NAME)
            key.Close()
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            LOG.warning("Autostart-Status konnte nicht gelesen werden: %s", exc)
            return False

    def toggle_autostart(self):
        exe_path = sys.executable
        if not getattr(sys, "frozen", False):
            script_path = os.path.abspath(__file__)
            pythonw = exe_path.replace("python.exe", "pythonw.exe")
            exe_path = f'"{pythonw}" "{script_path}" --autostart'
        else:
            exe_path = f'"{exe_path}" --autostart'

        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0,
                winreg.KEY_ALL_ACCESS,
            )
            if self.var_autostart.get():
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, exe_path)
                messagebox.showinfo("Autostart", "Autostart aktiviert!\nDie App startet nun beim Login minimiert.")
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
                messagebox.showinfo("Autostart", "Autostart deaktiviert!")
            key.Close()
        except Exception as exc:
            messagebox.showerror("Fehler", f"Konnte Registry nicht ändern: {exc}")
            self.var_autostart.set(not self.var_autostart.get())

    def load_config(self):
        env_key = os.environ.get("REMOTE_SWITCH_GEMINI_API_KEY", "").strip()
        config_key = ""
        data = {}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as file:
                    loaded = json.load(file)
                if isinstance(loaded, dict):
                    data = loaded
                    for btn_num in (1, 2, 3):
                        action_key = f"btn{btn_num}_action"
                        app_key = f"btn{btn_num}_app"
                        mode_key = f"btn{btn_num}_mode"
                        self.config[action_key] = validate_hotkey(data.get(action_key, DEFAULT_CONFIG[action_key])) or DEFAULT_CONFIG[action_key]
                        self.config[app_key] = normalize_process_name(data.get(app_key, "")) if data.get(app_key) else ""
                        mode = str(data.get(mode_key, "auto") or "auto").lower()
                        self.config[mode_key] = mode if mode in MODE_LABELS else "auto"
                    config_key = str(data.get("api_key", "") or "").strip()
            except Exception as exc:
                LOG.warning("Konfiguration konnte nicht geladen werden: %s", exc)

        credential_key = read_credential_secret()
        migrated_to_credential = False
        if config_key and not credential_key and not env_key:
            if write_credential_secret(config_key):
                credential_key = config_key
                config_key = ""
                migrated_to_credential = True
                LOG.info("API-Key aus Konfigurationsdatei in Windows Credential Manager migriert.")

        # Env-Var hat Vorrang (bewusster Override); danach Credential Manager; danach Legacy-Config.
        self.api_key = env_key or credential_key or config_key

        # Bei erfolgreicher Migration Klartext-Key aus Config-Datei entfernen.
        if migrated_to_credential and os.path.exists(CONFIG_FILE):
            try:
                clean = dict(DEFAULT_CONFIG)
                if isinstance(data, dict):
                    for btn_num in (1, 2, 3):
                        action_key = f"btn{btn_num}_action"
                        app_key = f"btn{btn_num}_app"
                        mode_key = f"btn{btn_num}_mode"
                        clean[action_key] = validate_hotkey(data.get(action_key, clean[action_key])) or clean[action_key]
                        clean[app_key] = normalize_process_name(data.get(app_key, "")) if data.get(app_key) else ""
                        mode = str(data.get(mode_key, "auto") or "auto").lower()
                        clean[mode_key] = mode if mode in MODE_LABELS else "auto"
                clean["api_key"] = ""
                os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
                temp_file = CONFIG_FILE + ".tmp"
                with open(temp_file, "w", encoding="utf-8") as file:
                    json.dump(clean, file, indent=2)
                os.replace(temp_file, CONFIG_FILE)
            except Exception as exc:
                LOG.warning("Klartext-API-Key konnte nach Migration nicht aus Config entfernt werden: %s", exc)

    def save_config(self):
        try:
            self.config["btn1_action"] = normalize_hotkey(self.entry_btn1.get())
            self.config["btn2_action"] = normalize_hotkey(self.entry_btn2.get())
            self.config["btn3_action"] = normalize_hotkey(self.entry_btn3.get())
            mode_by_label = {label: mode for mode, label in MODE_LABELS.items()}
            for btn_num in (1, 2, 3):
                selected_app = self.app_combos[btn_num].get()
                app_exe = self._app_display_to_exe.get(selected_app, "")
                if selected_app != NO_APP_LABEL and not app_exe:
                    app_exe = normalize_process_name(selected_app)
                self.config[f"btn{btn_num}_app"] = app_exe
                selected_mode = self.mode_combos[btn_num].get()
                self.config[f"btn{btn_num}_mode"] = mode_by_label.get(selected_mode, "auto")
            self.api_key = self.entry_api.get().strip()
        except ValueError as exc:
            messagebox.showerror("Ungültige Eingabe", str(exc))
            return

        env_key = os.environ.get("REMOTE_SWITCH_GEMINI_API_KEY", "").strip()
        credential_saved = False
        credential_error = None
        if self.api_key and self.api_key != env_key:
            credential_saved = write_credential_secret(self.api_key)
            if not credential_saved:
                credential_error = "Windows Credential Manager nicht verfügbar; Key wird als Fallback in der lokalen Config gespeichert."
        elif not self.api_key and not env_key:
            delete_credential_secret()

        data = dict(self.config)
        # Kein Klartext-API-Key in der Config-Datei, wenn Credential Manager genutzt wird oder Env-Var aktiv ist.
        data["api_key"] = "" if (credential_saved or env_key or not self.api_key) else self.api_key

        try:
            os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
            temp_file = CONFIG_FILE + ".tmp"
            with open(temp_file, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=2)
            os.replace(temp_file, CONFIG_FILE)
            self.refresh_app_choices()
            if credential_error:
                messagebox.showwarning("Hinweis", f"Konfiguration gespeichert.\n{credential_error}\n{CONFIG_FILE}")
            elif self.api_key and self.api_key != env_key and credential_saved:
                messagebox.showinfo("Info", "Konfiguration gespeichert.\nAPI-Key wurde sicher in der Windows Anmeldeinformationsverwaltung gespeichert.")
            elif env_key:
                messagebox.showinfo("Info", f"Konfiguration gespeichert.\nEs wird die Umgebungsvariable { 'REMOTE_SWITCH_GEMINI_API_KEY' } verwendet.")
            else:
                messagebox.showinfo("Info", f"Konfiguration gespeichert!\n{CONFIG_FILE}")
        except Exception as exc:
            LOG.exception("Konfiguration konnte nicht gespeichert werden")
            messagebox.showerror("Fehler", f"Konfiguration konnte nicht gespeichert werden:\n{exc}")

    def refresh_app_choices(self):
        try:
            previous_selections = {
                btn_num: self._app_display_to_exe.get(combo.get(), self.config.get(f"btn{btn_num}_app", ""))
                for btn_num, combo in self.app_combos.items()
            }
            self.running_apps = enumerate_running_apps()
            self._app_display_to_exe = {NO_APP_LABEL: ""}
            display_by_exe = {}
            for exe, title in sorted(self.running_apps.items(), key=lambda item: item[0]):
                display = f"{title} — {exe}"
                self._app_display_to_exe[display] = exe
                display_by_exe[exe] = display

            selected_exes = set()
            for desired in previous_selections.values():
                if desired:
                    selected_exes.add(normalize_process_name(desired))

            for exe in selected_exes:
                if exe and exe not in display_by_exe:
                    display = f"({exe} – nicht geöffnet)"
                    self._app_display_to_exe[display] = exe
                    display_by_exe[exe] = display

            values = [NO_APP_LABEL] + [
                display for display, _exe in self._app_display_to_exe.items() if display != NO_APP_LABEL
            ]
            for btn_num, combo in self.app_combos.items():
                desired = previous_selections.get(btn_num, self.config.get(f"btn{btn_num}_app", ""))
                combo.configure(values=values)
                if desired:
                    combo.set(display_by_exe.get(normalize_process_name(desired), NO_APP_LABEL))
                else:
                    combo.set(NO_APP_LABEL)
        except Exception as exc:
            LOG.debug("App-Auswahlliste konnte nicht aktualisiert werden: %s", exc)

    def periodic_app_refresh(self):
        if self._closing:
            return
        try:
            if self.root.winfo_viewable():
                self.refresh_app_choices()
        except Exception:
            pass
        self.root.after(3000, self.periodic_app_refresh)

    def _resolve_ai_app(self, app_name):
        value = str(app_name or "").strip()
        if not value:
            return ""
        normalized = value.lower().strip()
        if normalized in APP_ALIASES:
            return APP_ALIASES[normalized]
        for alias, exe in APP_ALIASES.items():
            if alias in normalized:
                return exe
        for exe, title in self.running_apps.items():
            if normalized in {exe.lower(), os.path.splitext(exe.lower())[0], title.lower()}:
                return exe
            if normalized in title.lower() or os.path.splitext(exe.lower())[0] in normalized:
                return exe
        return normalize_process_name(value)

    def ask_ai(self, btn_num):
        if not HAS_AI:
            messagebox.showerror("Fehler", "Library fehlt. Bitte 'google-genai' installieren.")
            return

        api_key = self.entry_api.get().strip() or os.environ.get("REMOTE_SWITCH_GEMINI_API_KEY", "").strip()
        if not api_key:
            messagebox.showerror("Fehler", "Bitte API Key eingeben oder REMOTE_SWITCH_GEMINI_API_KEY setzen!")
            return

        prompt = simpledialog.askstring(
            "KI Konfiguration", "Was soll die Taste tun? (z.B. 'Lautstärke hoch', 'Screenshot machen')"
        )
        if not prompt:
            return

        try:
            client = genai.Client(api_key=api_key)  # type: ignore
            system_instruction = """
            You configure a desktop button that sends one keyboard shortcut, optionally to a Windows app.
            Return ONLY valid JSON with exactly these fields: {"key": "ctrl+pageup", "app": "ONENOTE.EXE"}.
            Use the Python keyboard library key syntax for key. Set app to the target Windows process executable
            (for example ONENOTE.EXE or WINWORD.EXE) only when the user explicitly names an app; otherwise use an empty string.
            Do not explain anything and do not wrap the JSON in markdown.
            """.strip()

            response_text = ""
            errors = []
            candidate_models = (
                "gemini-2.5-flash",
                "gemini-flash-latest",
                "gemini-2.0-flash",
                "gemini-2.5-flash-lite",
            )
            for model_name in candidate_models:
                try:
                    response = client.models.generate_content(  # type: ignore
                        model=model_name,
                        contents=prompt,
                        config=types.GenerateContentConfig(  # type: ignore
                            system_instruction=system_instruction,
                            temperature=0.1,
                        ),
                    )
                    if getattr(response, "text", None):
                        response_text = response.text
                        LOG.info("KI-Antwort erhalten von Modell: %s", model_name)
                        break
                    errors.append(f"{model_name}: leere Antwort")
                except Exception as model_exc:
                    msg = str(model_exc).strip() or model_exc.__class__.__name__
                    errors.append(f"{model_name}: {msg}")
                    LOG.info("KI-Modell fehlgeschlagen (%s): %s", model_name, msg)
                    continue

            if not response_text:
                detail = "\n".join(f"- {e}" for e in errors[:4]) if errors else "- Unbekannter Fehler"
                raise RuntimeError(
                    "Kein KI-Modell hat geantwortet.\n\n"
                    "Details:\n"
                    f"{detail}\n\n"
                    "Bitte prüfe API-Key, Internetverbindung und ob die Gemini API in deinem Google-Projekt aktiviert ist."
                )

            raw_response = response_text
            key_value = ""
            app_value = ""
            json_candidate = response_text.strip().replace("```json", "").replace("```", "").strip()
            object_match = re.search(r"\{.*\}", json_candidate, flags=re.DOTALL)
            if object_match:
                try:
                    parsed = json.loads(object_match.group(0))
                    if isinstance(parsed, dict):
                        key_value = parsed.get("key", parsed.get("hotkey", parsed.get("action", "")))
                        app_value = parsed.get("app", "")
                except (TypeError, ValueError):
                    pass

            # Ältere Modelle/Ausgaben mit reinem Hotkey bleiben kompatibel.
            if not key_value:
                cleaned = response_text.strip().replace("`", "").replace("'", "").replace('"', "").replace("<", "").replace(">", "")
                for line in cleaned.splitlines():
                    if line.strip():
                        cleaned = line.strip()
                        break
                key_value = re.sub(r"(?i)^\s*(hotkey|key|string|output)\s*[:=-]\s*", "", cleaned).strip()

            try:
                key_code = normalize_hotkey(key_value)
            except ValueError as exc:
                raise ValueError(
                    f"KI-Antwort konnte nicht als Hotkey übernommen werden.\n\n"
                    f"KI-Antwort: {raw_response!r}\n"
                    f"Erkannter Key: {key_value!r}\n\n{exc}"
                ) from exc
            if not key_code:
                raise ValueError(f"KI hat keinen gültigen Hotkey geliefert: {raw_response!r}")

            target_entry = {1: self.entry_btn1, 2: self.entry_btn2, 3: self.entry_btn3}[btn_num]
            target_entry.delete(0, tk.END)
            target_entry.insert(0, key_code)
            app_exe = self._resolve_ai_app(app_value)
            self.config[f"btn{btn_num}_app"] = app_exe
            self.refresh_app_choices()
            combo = self.app_combos[btn_num]
            if app_exe:
                display = next((name for name, exe in self._app_display_to_exe.items() if exe == app_exe), f"({app_exe} – nicht geöffnet)")
                self._app_display_to_exe[display] = app_exe
                combo.configure(values=list(self._app_display_to_exe))
                combo.set(display)
            else:
                combo.set(NO_APP_LABEL)
            self.save_config()
        except Exception as exc:
            LOG.warning("KI-Konfiguration fehlgeschlagen: %s", exc)
            messagebox.showerror("KI Fehler", f"KI-Konfiguration fehlgeschlagen:\n\n{exc}")

    def process_actions(self):
        while not self._closing:
            try:
                item = self.action_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if item is None:
                break
            action, app_exe, mode, trigger_value = item
            try:
                hwnd = find_target_window(app_exe) if app_exe else None
                if not hwnd:
                    if app_exe:
                        LOG.info("Ziel-App %s läuft nicht; sende %s wie ungebunden.", app_exe, action)
                    keyboard.send(action)
                    continue

                needs_focus = mode == "focus" or (
                    mode == "auto" and ("+" in action or action == "print screen")
                )
                if needs_focus:
                    send_with_focus(hwnd, action)
                elif mode == "background":
                    send_background(hwnd, action)
                else:
                    try:
                        send_background(hwnd, action)
                    except Exception as exc:
                        LOG.info("Hintergrundsendung fehlgeschlagen; nutze Fokus-Fallback: %s", exc)
                        send_with_focus(hwnd, action)
                LOG.debug("Trigger %s an %s (%s): %s", trigger_value, app_exe, mode, action)
            except Exception as exc:
                LOG.warning("Tastenaktion fehlgeschlagen (Trigger %s): %s", trigger_value, exc)
            finally:
                self.action_queue.task_done()

    # --- BLE LOGIK ---
    def force_reconnect(self):
        self.update_status("🔄 Neustart...", "#fbbf24")
        if getattr(self, "loop", None) and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(self._async_disconnect(), self.loop)

    async def _async_disconnect(self):
        client = self.client
        self.client = None
        self.connected = False
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass

    def start_async_loop(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.ble_main())
        except Exception:
            LOG.exception("BLE-Loop beendet sich unerwartet")
        finally:
            try:
                pending = asyncio.all_tasks(self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.loop.close()

    async def ble_main(self):
        if self.startup_delay > 0:
            self.update_status("Warte auf Bluetooth...", "#fbbf24")
            await asyncio.sleep(self.startup_delay)

        for attempt in range(6):
            try:
                await BleakScanner.discover(timeout=0.5)  # type: ignore
                break
            except Exception:
                if attempt < 5:
                    self.update_status(f"Bluetooth nicht bereit... ({attempt + 1}/6)", "#fbbf24")
                    await asyncio.sleep(5)
                else:
                    self.update_status("⚠️ Bluetooth-Problem!", "#ef4444")

        while not self._closing:
            if not self.connected:
                # Reset client state completely before retry
                self.client = None
                self.update_status("Scanne nach Remote-Switch...", "#fbbf24")
                try:
                    # Clear Bleak's internal cache by using a fresh scanner if needed
                    # but find_device_by_name is generally reliable.
                    device = await BleakScanner.find_device_by_name(APP_NAME, timeout=7.0)  # type: ignore
                    if device:
                        self.update_status("Gefunden! Verbinde...", "#38bdf8")
                        try:
                            client = BleakClient(device, disconnected_callback=self.on_disconnect, timeout=10.0)
                            await client.connect()
                            if client.is_connected:
                                self.client = client
                                self.connected = True
                                self.update_status("✅ Verbunden & Bereit", "#4ade80")

                                await client.start_notify(CHAR_BUTTON_UUID, self.notification_handler)
                                self._last_ble_activity = time.monotonic()
                                self._battery_notify_enabled = False
                                try:
                                    await client.start_notify(CHAR_BATTERY_UUID, self.battery_handler)
                                    self._battery_notify_enabled = True
                                except Exception as exc:
                                    LOG.info("Akku-Notify nicht verfügbar; Heartbeat-Prüfung deaktiviert: %s", exc)

                                while not self._closing and self.connected and client.is_connected:
                                    if (
                                        self._battery_notify_enabled
                                        and time.monotonic() - self._last_ble_activity > 90
                                    ):
                                        LOG.warning("Seit über 90 Sekunden keine BLE-Notification; Verbindung wird neu aufgebaut.")
                                        break
                                    await asyncio.sleep(1)

                                if not self._closing:
                                    self.connected = False
                                    if self.client is client:
                                        self.client = None
                                    self._battery_notify_enabled = False
                                    try:
                                        await client.disconnect()
                                    except Exception as exc:
                                        LOG.debug("Bereinigung nach BLE-Abbruch: %s", exc)
                                    self.update_status("Verbindung verloren; suche erneut...", "#fbbf24")
                                    await asyncio.sleep(1)
                            else:
                                LOG.warning("Bleak meldet nach connect() keine aktive Verbindung zu %s", device.name)
                                self.update_status("Verbindung abgelehnt.", "#ef4444")
                                try:
                                    await client.disconnect()
                                except Exception:
                                    pass
                        except Exception as exc:
                            LOG.warning("Verbindungsfehler: %s", exc)
                            self.update_status("Verbindungsfehler. Retry...", "#ef4444")
                            await self._async_disconnect()
                    else:
                        await asyncio.sleep(3)
                except Exception as exc:
                    LOG.warning("Scan-Fehler: %s", exc)
                    self.update_status("Suche fehlgeschlagen.", "#ef4444")
                    await asyncio.sleep(4)
            else:
                await asyncio.sleep(1)

        await self._async_disconnect()

    def on_disconnect(self, disconnected_client):
        # Ignore delayed callbacks from an older client after a reconnect.
        if self.client is not disconnected_client:
            return
        self.connected = False
        self.client = None
        self._battery_notify_enabled = False
        if not self._closing:
            self.update_status("Verbindung verloren.", "#ef4444")

    def notification_handler(self, _sender, data):
        try:
            self._last_ble_activity = time.monotonic()
            value = int.from_bytes(data, byteorder="little")
            if value not in (1, 2, 3):
                return
            action = validate_hotkey(self.config.get(f"btn{value}_action", ""))
            if not action:
                return
            app_exe = normalize_process_name(self.config.get(f"btn{value}_app", "")) if self.config.get(f"btn{value}_app") else ""
            mode = self.config.get(f"btn{value}_mode", "auto")
            LOG.info("Trigger %s -> %s (App: %s, Modus: %s)", value, action, app_exe or "keine", mode)
            self.action_queue.put((action, app_exe, mode, value))
        except Exception as exc:
            LOG.warning("Tastenaktion fehlgeschlagen: %s", exc)

    def trigger_ota(self):
        import tkinter.filedialog as fd
        filename = fd.askopenfilename(filetypes=[("Binary files", "*.bin")])
        if not filename:
            return
        
        async def do_ota():
            if not self.client or not self.connected:
                self.update_status("Nicht verbunden!", "#ef4444")
                return
            
            try:
                with open(filename, "rb") as f:
                    ota_data = f.read()
                
                size = len(ota_data)
                self.update_status(f"OTA Start ({size} Bytes)...", "#3b82f6")
                
                # Sende Größe (4 Bytes, Little Endian)
                await self.client.write_gatt_char(CHAR_OTA_DATA_UUID, size.to_bytes(4, byteorder='little'), response=False)
                await asyncio.sleep(0.5)

                chunk_size = 200 # Sicherer Wert für MTU
                for i in range(0, size, chunk_size):
                    chunk = ota_data[i:i+chunk_size]
                    await self.client.write_gatt_char(CHAR_OTA_DATA_UUID, chunk, response=False)
                    if i % (chunk_size * 10) == 0:
                        self.update_status(f"Flash: {int(i/size*100)}%", "#3b82f6")
                    await asyncio.sleep(0.01) # Kleine Pause für den ESP-Flash
                
                self.update_status("OTA Fertig! ESP startet neu.", "#4ade80")
            except Exception as e:
                self.update_status(f"OTA Fehler: {e}", "#ef4444")

        asyncio.run_coroutine_threadsafe(do_ota(), self.loop)

    def battery_handler(self, _sender, data):
        try:
            self._last_ble_activity = time.monotonic()
            val = int.from_bytes(data, byteorder="little")
            if val == 255:
                text = "⚡ Akku wird geladen..."
                self.battery_level = 100 # Intern als voll werten für Logik
            else:
                value = max(0, min(100, val))
                self.battery_level = value
                text = f"🔋 Akku: {value}%"
            
            self.root.after(0, lambda t=text: self.lbl_battery.config(text=t))
        except Exception:
            pass

    def update_status(self, text, color="white"):
        if self._closing:
            return
        try:
            self.root.after(0, lambda t=text, c=color: self.lbl_status.config(text=t, foreground=c))
        except Exception:
            pass

    # --- SYSTEM TRAY FUNKTIONEN ---
    def setup_tray_icon(self):
        try:
            if os.path.exists(ICON_PATH):
                image = Image.open(ICON_PATH)
            else:
                image = Image.new("RGB", (64, 64), color="blue")

            menu = pystray.Menu(
                pystray.MenuItem("Einstellungen öffnen", self.show_window, default=True),
                pystray.MenuItem("Beenden", self.quit_app),
            )
            self.tray_icon = pystray.Icon(APP_NAME, image, APP_NAME, menu, on_activated=self.show_window)
            threading.Thread(target=self.tray_icon.run, daemon=True, name="tray").start()
        except Exception as exc:
            LOG.warning("Tray-Icon Fehler: %s", exc)

    def show_window(self, _icon=None, _item=None):
        self.root.after(0, self._show_window)

    def _show_window(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.refresh_app_choices()
        except Exception:
            pass

    def hide_window(self):
        try:
            self.root.withdraw()
        except Exception:
            pass

    def quit_app(self, _icon=None, _item=None):
        self._closing = True
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        try:
            if getattr(self, "loop", None) and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        try:
            self.root.after(0, self.root.destroy)
        except Exception:
            pass


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Remote-Switch Windows bridge")
    parser.add_argument("--autostart", action="store_true", help="Start minimized for Windows autostart/login")
    parser.add_argument("--hidden", action="store_true", help="Start with the main window hidden")
    parser.add_argument("--startup-delay", type=int, default=None, help="Seconds to wait before BLE init")
    return parser.parse_args(argv)


def detect_autostart(args):
    if args.autostart or args.hidden:
        return True
    try:
        uptime_sec = time.time() - os.path.getmtime("C:\\Windows\\System32")
        return uptime_sec < 180
    except Exception:
        return False


if __name__ == "__main__":
    setup_logging()
    args = parse_args()
    is_autostart = detect_autostart(args)
    startup_delay = args.startup_delay if args.startup_delay is not None else (8 if is_autostart else 0)
    start_hidden = args.hidden or is_autostart

    root = tk.Tk()
    app = BluetoothRemoteApp(root, startup_delay=startup_delay, start_hidden=start_hidden)
    root.mainloop()
