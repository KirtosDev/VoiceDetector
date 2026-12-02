"""Глобальная кнопка «зажал — говоришь»: кнопка мыши или сочетание клавиш, без сторонних программ.

Низкоуровневые перехватчики Windows (WH_MOUSE_LL, WH_KEYBOARD_LL) в своём потоке с циклом сообщений.
Боковые кнопки мыши (Logitech M650 и любые другие) без фирменной программы приходят как XBUTTON1/XBUTTON2.

Привязка: {"key": "mouse:x1" | "mouse:x2" | "mouse:middle" | "vk:<код>", "mods": ["ctrl", "alt", "shift", "win"]}.
"""
import ctypes
import threading
from ctypes import wintypes

from PySide6.QtCore import QObject, Signal

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP = 0x207, 0x208, 0x20B, 0x20C
WM_QUIT = 0x12
LLKHF_INJECTED, LLMHF_INJECTED = 0x10, 0x01

MODS = {0xA0: "shift", 0xA1: "shift", 0x10: "shift", 0xA2: "ctrl", 0xA3: "ctrl", 0x11: "ctrl",
        0xA4: "alt", 0xA5: "alt", 0x12: "alt", 0x5B: "win", 0x5C: "win"}
MOD_ORDER = ["ctrl", "alt", "shift", "win"]
MOUSE_NAMES = {"mouse:x1": "Мышь: боковая «назад»", "mouse:x2": "Мышь: боковая «вперёд»",
               "mouse:middle": "Мышь: средняя (колесо)"}
VK_ESCAPE = 0x1B

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_u32.SetWindowsHookExW.restype = wintypes.HHOOK
_u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_u32.CallNextHookEx.restype = LRESULT
_u32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.GetKeyNameTextW.argtypes = [wintypes.LONG, wintypes.LPWSTR, ctypes.c_int]
_u32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetModuleHandleW.restype = wintypes.HMODULE

_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x6F, 0x90, 0xA3, 0xA5}


def key_name(vk):
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    scan = _u32.MapVirtualKeyW(vk, 0)
    buf = ctypes.create_unicode_buffer(64)
    lp = (scan << 16) | ((1 << 24) if vk in _EXTENDED else 0)
    if scan and _u32.GetKeyNameTextW(lp, buf, 64):
        return buf.value
    return f"клавиша {vk}"


def binding_text(b):
    """Подпись привязки для окна: «Ctrl + Alt + Пробел», «Мышь: боковая «назад»», «не назначена»."""
    if not b or not b.get("key"):
        return "не назначена"
    key = b["key"]
    name = MOUSE_NAMES.get(key) or (key_name(int(key[3:])) if key.startswith("vk:") else key)
    mods = [m.capitalize() if m != "win" else "Win" for m in MOD_ORDER if m in (b.get("mods") or [])]
    return " + ".join(mods + [name])


class InputHook(QObject):
    """Перехват мыши и клавиатуры. pressed/released — привязанная кнопка нажата/отпущена; captured — в режиме
    назначения нажали новую кнопку (dict привязки, None — Esc). Сигналы приходят в поток окна."""
    pressed = Signal()
    released = Signal()
    captured = Signal(object)

    def __init__(self):
        super().__init__()
        self.binding = None
        self.block = True       # не передавать привязанную кнопку другим программам («назад» в браузере и т.п.)
        self.capturing = False
        self.ignore_injected = True  # программные нажатия (SendInput) не считаем; False — для проверки
        self._down_mods = set()
        self._held = False      # привязка сейчас зажата
        self._thread = None
        self._tid = 0
        self._procs = []

    # ---- управление
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.running():
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._loop, args=(ready,), daemon=True, name="vd-hotkeys")
        self._thread.start()
        ready.wait(2)

    def stop(self):
        if self.running():
            _u32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._thread.join(2)
        self._thread = None
        if self._held:
            self._held = False
            self.released.emit()

    # ---- поток перехватчиков
    def _loop(self, ready):
        self._tid = _k32.GetCurrentThreadId()
        mod = _k32.GetModuleHandleW(None)
        kp, mp = HOOKPROC(self._on_key), HOOKPROC(self._on_mouse)
        self._procs = [kp, mp]  # держим ссылки, иначе сборщик мусора уронит процесс
        hk = _u32.SetWindowsHookExW(WH_KEYBOARD_LL, kp, mod, 0)
        hm = _u32.SetWindowsHookExW(WH_MOUSE_LL, mp, mod, 0)
        ready.set()
        msg = wintypes.MSG()
        while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        for h in (hk, hm):
            if h:
                _u32.UnhookWindowsHookEx(h)
        self._down_mods.clear()

    def _mods_ok(self):
        return set(self.binding.get("mods") or []) == self._down_mods

    def _event(self, key, down):
        """Общая обработка нажатия key ("mouse:x1", "vk:32"). True — событие поглотить."""
        if self.capturing:
            if down:
                self.capturing = False
                if key == f"vk:{VK_ESCAPE}" and not self._down_mods:
                    self.captured.emit(None)
                else:
                    self.captured.emit({"key": key, "mods": [m for m in MOD_ORDER if m in self._down_mods]})
            return True  # пока назначаем — никуда не передаём
        b = self.binding
        if not b or b.get("key") != key:
            return False
        if down and not self._held and self._mods_ok():
            self._held = True
            self.pressed.emit()
            return self.block
        if not down and self._held:
            self._held = False
            self.released.emit()
            return self.block
        return self.block and self._held

    def _on_key(self, code, wp, lp):
        try:
            if code == 0:
                k = KBDLLHOOKSTRUCT.from_address(lp)
                if not (self.ignore_injected and k.flags & LLKHF_INJECTED):
                    down = wp in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    m = MODS.get(k.vkCode)
                    if m:
                        (self._down_mods.add if down else self._down_mods.discard)(m)
                    elif self._event(f"vk:{k.vkCode}", down):
                        return 1
        except Exception:
            pass
        return _u32.CallNextHookEx(None, code, wp, lp)

    def _on_mouse(self, code, wp, lp):
        try:
            if code == 0 and wp in (WM_XBUTTONDOWN, WM_XBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP):
                m = MSLLHOOKSTRUCT.from_address(lp)
                if not (self.ignore_injected and m.flags & LLMHF_INJECTED):
                    if wp in (WM_XBUTTONDOWN, WM_XBUTTONUP):
                        key = "mouse:x1" if (m.mouseData >> 16) & 0xFFFF == 1 else "mouse:x2"
                    else:
                        key = "mouse:middle"
                    if self._event(key, wp in (WM_XBUTTONDOWN, WM_MBUTTONDOWN)):
                        return 1
        except Exception:
            pass
        return _u32.CallNextHookEx(None, code, wp, lp)
