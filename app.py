"""VoiceDetector: предупреждает, если ты говоришь в микрофон слишком громко.
Плюс напоминалки (зарядка и т.п.) с крупной плашкой на экране."""
import copy
import ctypes
import json
import os
import random
import re
import sys
import threading
import time
import winreg
import winsound
from ctypes import wintypes

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QDateTime, QDir, QLockFile, QPropertyAnimation, QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap, QTextCharFormat
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QColorDialog, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSlider, QSpinBox, QSystemTrayIcon, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

import assistant as AS
import tts_silero
from assistant import ASSIST_DEFAULT, Assistant, gate_db, list_ggufs, list_voices, list_vosk
from hotkeys import InputHook, binding_text

APP_NAME = "VoiceDetector"
TICK_MS = 50
DB_MIN = -80.0  # нижняя граница шкалы индикатора
SCREAM_MS = 100  # сколько мс выше порога крика, чтобы засчитать крик

# ---------------------------------------------------------------- настройки
SETTINGS_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
SETTINGS_FILE = os.path.join(SETTINGS_DIR, "settings.json")
DEFAULTS = {
    "threshold": -35,   # дБ (dBFS)
    "delay": 400,       # мс громкости подряд до срабатывания
    "hold": 1500,       # мс держать значок после того, как стало тихо
    "device": "",
    "beep": False,
    "autostart": False,
    "enabled": True,
    "scream_threshold": -15,  # дБ, порог крика (выше обычного порога)
    "reminders": [],    # список напоминаний (см. REM_DEFAULT)
    "presence": False,  # имитация присутствия (анти-AFK для Discord и т.п.)
    "presence_idle": 3, # минут бездействия, после которых шевелим мышь
}

PRESENCE_IDLE_MIN, PRESENCE_IDLE_MAX = 1, 9  # Discord уводит в AFK обычно через 5-10 мин

REM_INTERVAL_MIN, REM_INTERVAL_MAX = 10, 300  # шаг напоминания, минуты (10 мин … 5 ч)
REM_ONCE_MIN = 1                              # одноразовый будильник: от 1 минуты
REM_SHOW_MIN, REM_SHOW_MAX = 0, 1800         # сколько висит плашка, секунды; 0 — пока не кликнешь
# цвета плашки в режиме «Случайный»: насыщенные, но не кислотные, белый текст на них читается
REM_PALETTE = [
    (25, 125, 90), (30, 100, 170), (120, 60, 170), (175, 50, 90), (200, 90, 30),
    (20, 130, 140), (70, 110, 40), (150, 40, 40), (60, 70, 160), (140, 90, 20),
]
REM_DEFAULT = {
    "text": "Пора размяться! Встань, потянись, 10 приседаний",
    "interval": 60,   # минуты между напоминаниями
    "show": 30,       # секунды показа плашки
    "sound": True,
    "active": True,   # галочка «активно»
    "running": False, # отсчёт запущен кнопкой «Старт»
    "once": False,    # одноразовый будильник: сработал и остановился
    "done": False,    # одноразовый уже сработал
    "next_at": 0.0,   # время следующего показа (epoch)
    "color": "",      # цвет плашки «#rrggbb», пусто — случайный при каждом показе
    "start_at": 0.0,  # от какого момента считается интервал (epoch), см. rem_first_at
}


def load_settings():
    s = copy.deepcopy(DEFAULTS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            s.update(json.load(f))
    except Exception:
        pass
    a = dict(ASSIST_DEFAULT)
    a.update(s.get("assistant") or {})
    s["assistant"] = a
    return s


def save_settings(s):
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- автозапуск
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_autostart(on):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}" --tray'
                else:
                    pyw = sys.executable.replace("python.exe", "pythonw.exe")
                    cmd = f'"{pyw}" "{os.path.abspath(__file__)}" --tray'
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
    except Exception:
        pass


# ---------------------------------------------------------------- присутствие
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    # клавиатурная часть нужна только для правильного размера структуры INPUT
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def system_idle_sec():
    """Сколько секунд не было ввода с клавиатуры/мыши во всей системе."""
    lii = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
    if not _user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    now = _kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now - lii.dwTime) & 0xFFFFFFFF) / 1000.0


def nudge_mouse():
    """Сдвиг мыши на 1 px и обратно: курсор на месте, а система (и Discord) видит ввод."""
    arr = (_INPUT * 2)()
    for i, d in enumerate((1, -1)):
        arr[i].type = INPUT_MOUSE
        arr[i].u.mi = _MOUSEINPUT(d, 0, 0, MOUSEEVENTF_MOVE, 0, 0)
    return _user32.SendInput(2, arr, ctypes.sizeof(_INPUT)) == 2


def keep_awake(on):
    """Не давать гаснуть экрану и засыпать ПК: на экране блокировки имитация ввода не работает."""
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
    try:
        _kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


# ---------------------------------------------------------------- микрофон
def list_input_devices():
    """Входные устройства того host API, которому принадлежит микрофон по умолчанию."""
    try:
        default_in = sd.default.device[0]
        hostapi = sd.query_devices(default_in)["hostapi"] if default_in is not None and default_in >= 0 else None
    except Exception:
        hostapi = None
    out = []
    for i, d in enumerate(sd.query_devices()):
        if re.match(r"(Переназначение звуковых|Microsoft Sound Mapper|Основной драйвер записи|Primary Sound)",
                    d["name"]):
            continue  # служебное устройство MME = «по умолчанию Windows», для него есть отдельный пункт
        if d["max_input_channels"] > 0 and (hostapi is None or d["hostapi"] == hostapi):
            out.append((i, d["name"]))
    return out


class Audio:
    def __init__(self):
        self.stream = None
        self.level = -100.0
        self.error = ""

    def start(self, name):
        self.stop()
        try:
            devs = list_input_devices()
            idx = next((i for i, n in devs if n == name), None)
            if idx is None:
                idx = sd.default.device[0]
                if idx is None or idx < 0:
                    idx = devs[0][0]
            sr = sd.query_devices(idx)["default_samplerate"]
            self.stream = sd.InputStream(
                device=idx, channels=1, samplerate=sr,
                blocksize=int(sr * TICK_MS / 1000), dtype="float32", callback=self._cb,
            )
            self.stream.start()
            self.error = ""
        except Exception as e:
            self.stream = None
            self.error = str(e)

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self.level = -100.0

    def _cb(self, indata, frames, t, status):
        x = indata[:, 0]
        rms = float(np.sqrt(np.mean(x * x))) + 1e-9
        self.level = 20.0 * np.log10(rms)


# ---------------------------------------------------------------- оверлей
class Overlay(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
            | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.resize(480, 110)
        self.text = "ТИШЕ!"
        self.scream = False
        self.want = False
        self.anim = QPropertyAnimation(self, b"windowOpacity")
        self.anim.finished.connect(self._after_anim)

    def _place(self):
        scr = QApplication.primaryScreen().geometry()
        self.move(scr.center().x() - self.width() // 2, scr.top() + 60)

    def show_overlay(self):
        if self.want:
            return
        self.want = True
        self._place()
        self.anim.stop()
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
        self.anim.setDuration(150)
        self.anim.setStartValue(self.windowOpacity())
        self.anim.setEndValue(1.0)
        self.anim.start()

    def hide_overlay(self):
        if not self.want:
            return
        self.want = False
        self.anim.stop()
        self.anim.setDuration(350)
        self.anim.setStartValue(self.windowOpacity())
        self.anim.setEndValue(0.0)
        self.anim.start()

    def _after_anim(self):
        if not self.want:
            self.hide()

    def set_content(self, text, scream):
        if text != self.text or scream != self.scream:
            self.text, self.scream = text, scream
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # громко — оранжевый, крик — красный
        p.setBrush(QColor(210, 30, 30, 240) if self.scream else QColor(230, 120, 20, 235))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 28, 28)
        p.setPen(QColor(255, 255, 255))
        f = QFont("Segoe UI", 38)
        f.setBold(True)
        # с пиком в дБ текст длиннее: уменьшаем шрифт, пока не влезет с полями
        while f.pointSize() > 20 and QFontMetrics(f).horizontalAdvance(self.text) > self.width() - 48:
            f.setPointSize(f.pointSize() - 2)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self.text)


# ---------------------------------------------------------------- напоминания
def fmt_dur(sec):
    sec = max(0, int(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_interval(minutes):
    h, m = divmod(int(minutes), 60)
    if h and m:
        return f"{h} ч {m} мин"
    return f"{h} ч" if h else f"{m} мин"


def rem_first_at(start, interval_min, once, now):
    """Когда сработать, если считать от start. Будильник: start + интервал (может быть в прошлом,
    это проверяет диалог). Цикл: ближайший шаг после now, пропущенные шаги не показываются пачкой."""
    step = max(1, int(interval_min)) * 60
    t = start + step
    if once or t > now:
        return t
    return t + (int((now - t) // step) + 1) * step


class ReminderOverlay(QWidget):
    """Крупная плашка по центру экрана. Висит заданное время (0 — пока не кликнут), клик — закрыть.
    Если сработало несколько напоминаний сразу, показывает их по очереди."""

    def __init__(self):
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setCursor(Qt.PointingHandCursor)
        self.queue = []
        self.text = ""
        self.until = 0.0  # 0 — висит до клика
        self.color = QColor(*REM_PALETTE[0])
        self._last_rgb = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)

    def push(self, text, show_sec, color=""):
        """color: «#rrggbb» или пусто (случайный из палитры, не тот же, что в прошлый раз)."""
        c = QColor(color) if color else QColor()
        if not c.isValid():
            rgb = random.choice([x for x in REM_PALETTE if x != self._last_rgb])
            self._last_rgb = rgb
            c = QColor(*rgb)
        self.queue.append((text, show_sec, c))
        if not self.isVisible():
            self._next()

    def close_all(self):
        self.queue.clear()
        self.timer.stop()
        self.hide()

    def _next(self):
        if not self.queue:
            self.timer.stop()
            self.hide()
            return
        self.text, sec, self.color = self.queue.pop(0)
        self.until = time.time() + sec if sec > 0 else 0.0
        scr = QApplication.primaryScreen().geometry()
        w, h = int(scr.width() * 0.6), int(scr.height() * 0.4)
        self.setGeometry(scr.center().x() - w // 2, scr.center().y() - h // 2, w, h)
        self.show()
        self.raise_()
        self.update()
        self.timer.start(250)

    def _tick(self):
        if self.until and time.time() >= self.until:
            self._next()
        else:
            self.update()

    def mousePressEvent(self, _):
        self._next()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        bg = QColor(self.color)
        bg.setAlpha(242)
        p.setBrush(bg)
        # на светлом цвете белый текст теряется: берём тёмный
        light = 0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue() > 170
        ink = QColor(25, 25, 25) if light else QColor(255, 255, 255)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 36, 36)
        # текст: подбираем размер шрифта, чтобы влез
        r = self.rect().adjusted(40, 30, -40, -70)
        flags = Qt.AlignCenter | Qt.TextWordWrap
        f = QFont("Segoe UI")
        f.setBold(True)
        size = 48
        while size > 14:
            f.setPointSize(size)
            br = QFontMetrics(f).boundingRect(r, flags, self.text)
            if br.height() <= r.height() and br.width() <= r.width():
                break
            size -= 2
        p.setFont(f)
        p.setPen(ink)
        p.drawText(r, flags, self.text)
        f2 = QFont("Segoe UI", 13)
        p.setFont(f2)
        ink.setAlpha(190)
        p.setPen(ink)
        if self.until:
            left = max(0.0, self.until - time.time())
            hint = f"скроется через {fmt_dur(left)} · клик — закрыть"
        else:
            hint = "клик — закрыть"
        p.drawText(self.rect().adjusted(0, 0, 0, -24), Qt.AlignHCenter | Qt.AlignBottom, hint)


class ReminderDialog(QDialog):
    def __init__(self, parent, rem, title, start=None):
        """start: от какого момента считать (epoch); None — текущий момент."""
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        form = QFormLayout(self)

        self.text = QPlainTextEdit(rem["text"])
        self.text.setFixedHeight(80)
        form.addRow("Текст:", self.text)

        self.once = QCheckBox("Один раз (будильник), без повтора")
        self.once.setChecked(rem["once"])
        form.addRow("", self.once)

        self.interval = QSpinBox()
        self.interval.setSingleStep(5)
        self.interval.setSuffix(" мин")
        self.int_hint = QLabel()
        self.interval.valueChanged.connect(lambda v: self.int_hint.setText(f"= {fmt_interval(v)}"))
        row = QHBoxLayout()
        row.addWidget(self.interval)
        row.addWidget(self.int_hint, 1)
        self.int_label = QLabel()
        form.addRow(self.int_label, row)
        self.once.toggled.connect(self._on_once)
        self._on_once(rem["once"])
        self.interval.setValue(int(rem["interval"]))
        self.int_hint.setText(f"= {fmt_interval(self.interval.value())}")

        # от какого момента считать интервал; по умолчанию сейчас
        self.start = QDateTimeEdit()
        self.start.setCalendarPopup(True)
        self.start.setDisplayFormat("dd.MM.yyyy HH:mm")
        self.start0 = QDateTime.fromSecsSinceEpoch(int(start if start else time.time()))
        self.start.setDateTime(self.start0)
        form.addRow("Считать с:", self.start)
        self.first = QLabel()
        self.first.setStyleSheet("color:#999")
        form.addRow("", self.first)
        self.start.dateTimeChanged.connect(self._upd_first)
        self.interval.valueChanged.connect(self._upd_first)
        self.once.toggled.connect(self._upd_first)

        self.show_sec = QSpinBox()
        self.show_sec.setRange(REM_SHOW_MIN, REM_SHOW_MAX)
        self.show_sec.setSingleStep(5)
        self.show_sec.setSuffix(" с")
        self.show_sec.setSpecialValueText("до клика")  # 0: плашка не закрывается сама
        self.show_sec.setValue(int(rem["show"]))
        form.addRow("Плашка висит:", self.show_sec)

        # цвет: случайный при каждом показе или свой
        self.color = QColor(rem.get("color") or "")
        self.color_mode = QComboBox()
        self.color_mode.addItems(["Случайный", "Свой"])
        self.color_btn = QPushButton()
        self.color_btn.setFixedWidth(90)
        self.color_btn.setToolTip("Выбрать цвет плашки")
        self.color_btn.clicked.connect(self._pick_color)
        crow = QHBoxLayout()
        crow.addWidget(self.color_mode)
        crow.addWidget(self.color_btn)
        crow.addStretch(1)
        form.addRow("Цвет плашки:", crow)
        self.color_mode.setCurrentIndex(1 if self.color.isValid() else 0)
        self.color_mode.currentIndexChanged.connect(self._on_color_mode)
        self._show_color()
        self._upd_first()

        self.sound = QCheckBox("Звуковой сигнал")
        self.sound.setChecked(rem["sound"])
        form.addRow("", self.sound)
        self.active = QCheckBox("Активно")
        self.active.setChecked(rem["active"])
        form.addRow("", self.active)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _on_once(self, once):
        # будильнику можно и 1 минуту, циклу — от 10 минут
        self.interval.setRange(REM_ONCE_MIN if once else REM_INTERVAL_MIN, REM_INTERVAL_MAX)
        self.int_label.setText("Сработать через:" if once else "Напоминать каждые:")

    def _upd_first(self, *_):
        now = time.time()
        t = rem_first_at(self.start_at(), self.interval.value(), self.once.isChecked(), now)
        when = QDateTime.fromSecsSinceEpoch(int(t)).toString("dd.MM.yyyy HH:mm")
        if self.once.isChecked() and t <= now:
            self.first.setText(f"Срок уже прошёл ({when})")
            self.first.setStyleSheet("color:#e05555")
        else:
            self.first.setText(f"Первое срабатывание: {when}")
            self.first.setStyleSheet("color:#999")
            self.start.setStyleSheet("")

    def _show_color(self):
        custom = self.color_mode.currentIndex() == 1 and self.color.isValid()
        self.color_btn.setEnabled(self.color_mode.currentIndex() == 1)
        if custom:
            self.color_btn.setText(self.color.name())
            self.color_btn.setStyleSheet(f"background:{self.color.name()}")
        else:
            self.color_btn.setText("Выбрать…")
            self.color_btn.setStyleSheet("")

    def _on_color_mode(self, i):
        if i == 1 and not self.color.isValid():
            self._pick_color()
        self._show_color()

    def _pick_color(self):
        init = self.color if self.color.isValid() else QColor(*REM_PALETTE[0])
        c = QColorDialog.getColor(init, self, "Цвет плашки")
        if c.isValid():
            self.color = c
        elif not self.color.isValid():  # отменили, а своего цвета так и нет: остаётся случайный
            self.color_mode.blockSignals(True)
            self.color_mode.setCurrentIndex(0)
            self.color_mode.blockSignals(False)
        self._show_color()

    def start_at(self):
        return float(self.start.dateTime().toSecsSinceEpoch())

    def start_changed(self):
        return self.start.dateTime() != self.start0

    def _ok(self):
        if not self.text.toPlainText().strip():
            self.text.setFocus()
            return
        if self.once.isChecked() and rem_first_at(self.start_at(), self.interval.value(), True, time.time()) <= time.time():
            self._upd_first()
            self.start.setStyleSheet("border:1px solid #e05555")
            self.start.setFocus()
            return  # будильник в прошлом не заводим
        self.accept()

    def values(self):
        return {
            "text": self.text.toPlainText().strip(),
            "interval": self.interval.value(),
            "show": self.show_sec.value(),
            "sound": self.sound.isChecked(),
            "active": self.active.isChecked(),
            "once": self.once.isChecked(),
            "color": self.color.name() if self.color_mode.currentIndex() == 1 and self.color.isValid() else "",
        }


class ReminderRow(QFrame):
    def __init__(self, win, rem):
        super().__init__()
        self.win, self.rem = win, rem
        self.setFrameShape(QFrame.StyledPanel)
        lay = QHBoxLayout(self)

        self.active = QCheckBox()
        self.active.setToolTip("Активно")
        self.active.setChecked(rem["active"])
        self.active.toggled.connect(lambda v: win._rem_active(self, v))
        lay.addWidget(self.active)

        info = QVBoxLayout()
        self.title = QLabel()
        self.title.setStyleSheet("font-weight:bold")
        self.sub = QLabel()
        self.sub.setStyleSheet("color:#999")
        info.addWidget(self.title)
        info.addWidget(self.sub)
        lay.addLayout(info, 1)

        self.start_btn = QPushButton()
        self.start_btn.setFixedWidth(70)
        self.start_btn.clicked.connect(lambda: win._rem_start(self))
        lay.addWidget(self.start_btn)
        edit_btn = QPushButton("✎")
        edit_btn.setToolTip("Изменить")
        edit_btn.setFixedWidth(32)
        edit_btn.clicked.connect(lambda: win._rem_edit(self))
        lay.addWidget(edit_btn)
        del_btn = QPushButton("✕")
        del_btn.setToolTip("Удалить")
        del_btn.setFixedWidth(32)
        del_btn.clicked.connect(lambda: win._rem_delete(self))
        lay.addWidget(del_btn)
        self.refresh(time.time())

    def refresh(self, now):
        r = self.rem
        first = r["text"].splitlines()[0] if r["text"] else ""
        self.title.setText(first if len(first) <= 50 else first[:49] + "…")
        self.title.setToolTip(r["text"])
        if not r["active"]:
            state = "выключено"
        elif r["running"]:
            state = f"через {fmt_dur(r['next_at'] - now)}"
        elif r["once"] and r["done"]:
            state = "сработало ✓"
        else:
            state = "не запущено"
        mode = (f"⏰ один раз, {fmt_interval(r['interval'])}" if r["once"]
                else f"🔁 каждые {fmt_interval(r['interval'])}")
        show = f"{r['show']} с" if r["show"] else "до клика"
        self.sub.setText(f"{mode} · плашка {show} · {state}")
        self.start_btn.setText("Стоп" if r["running"] else "Старт")
        self.start_btn.setEnabled(r["active"])
        self.active.blockSignals(True)
        self.active.setChecked(r["active"])
        self.active.blockSignals(False)


# ---------------------------------------------------------------- индикатор
class Meter(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(30)
        self.level = DB_MIN
        self.thr = -35
        self.scr = -15

    def set_values(self, level, thr, scr):
        self.level, self.thr, self.scr = level, thr, scr
        self.update()

    def _x(self, db):
        r = self.rect()
        db = max(DB_MIN, min(0.0, db))
        return r.left() + (db - DB_MIN) / (-DB_MIN) * r.width()

    def paintEvent(self, _):
        p = QPainter(self)
        r = self.rect()
        p.fillRect(r, QColor(40, 40, 44))
        if self.level > self.scr:
            col = QColor(220, 50, 50)
        elif self.level > self.thr:
            col = QColor(230, 140, 40)
        else:
            col = QColor(70, 190, 100)
        p.fillRect(QRectF(r.left(), r.top(), self._x(self.level) - r.left(), r.height()), col)
        p.setPen(QPen(QColor(255, 255, 255), 2))
        x = self._x(self.thr)
        p.drawLine(int(x), r.top(), int(x), r.bottom())
        p.setPen(QPen(QColor(255, 90, 90), 2))
        x = self._x(self.scr)
        p.drawLine(int(x), r.top(), int(x), r.bottom())


# ---------------------------------------------------------------- главное окно
def make_icon(color=QColor(210, 30, 30)):
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(color)
    p.setPen(Qt.NoPen)
    p.drawEllipse(4, 4, 56, 56)
    p.setBrush(QColor(255, 255, 255))
    p.drawRoundedRect(25, 14, 14, 26, 7, 7)
    p.drawRect(30, 42, 4, 8)
    p.drawRect(22, 50, 20, 4)
    p.end()
    return QIcon(pm)


class MainWindow(QWidget):
    def __init__(self, settings):
        super().__init__()
        self.s = settings
        self.setWindowTitle("VoiceDetector — тише!")
        self.setWindowIcon(make_icon())
        # окно шире, чем выше; не выше доступной области экрана (панель задач не перекрывает)
        scr = QApplication.primaryScreen().availableGeometry()
        self.setMinimumWidth(min(900, scr.width() - 20))
        self.resize(min(980, scr.width() - 20), min(640, scr.height() - 60))

        self.audio = Audio()
        self.overlay = Overlay()
        self.rem_overlay = ReminderOverlay()
        self.smooth = DB_MIN
        self.over_ms = 0
        self.last_over = 0.0
        self.scream_ms = 0
        self.ep_scream = False  # в текущем эпизоде уже был крик
        self.ep_peak = DB_MIN   # пик уровня в текущем эпизоде превышения, дБ
        self.cal = None
        self.tray_notified = False

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)
        tabs = QTabWidget()
        root.addWidget(tabs)
        voice_page = QWidget()
        lay = QVBoxLayout(voice_page)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)
        # вкладки в прокрутке: на низком экране содержимое не уезжает за край окна
        tabs.addTab(self._scroll(voice_page), "Громкость")
        tabs.addTab(self._build_reminders_tab(), "Напоминания")
        tabs.addTab(self._scroll(self._build_presence_tab()), "Присутствие")
        tabs.addTab(self._scroll(self._build_assistant_tab()), "Помощник")

        # верхняя строка: включено, звуковой сигнал, автозапуск
        trow = QHBoxLayout()
        self.enabled = QCheckBox("Включено")
        self.enabled.setChecked(self.s["enabled"])
        self.enabled.toggled.connect(self._on_enabled)
        trow.addWidget(self.enabled)

        self.beep = QCheckBox("Звуковой сигнал")
        self.beep.setChecked(self.s["beep"])
        self.beep.toggled.connect(self._on_beep)
        trow.addWidget(self.beep)

        self.auto = QCheckBox("Запускать вместе с Windows")
        self.auto.setChecked(self.s["autostart"])
        self.auto.toggled.connect(self._on_auto)
        trow.addWidget(self.auto)
        trow.addStretch(1)
        lay.addLayout(trow)

        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("Микрофон:"))
        self.combo = QComboBox()
        self._fill_devices()
        self.combo.currentIndexChanged.connect(self._on_device)
        mrow.addWidget(self.combo, 1)
        b_ref = QPushButton("Обновить")
        b_ref.setToolTip("Заново найти микрофоны (если подключил или отключил устройство)")
        b_ref.clicked.connect(self._refresh_mics)
        mrow.addWidget(b_ref)
        lay.addLayout(mrow)

        lrow = QHBoxLayout()
        lrow.addWidget(QLabel("Текущая громкость (белая черта — порог):"))
        self.level_lbl = QLabel("")
        lrow.addWidget(self.level_lbl, 1)
        lay.addLayout(lrow)
        self.meter = Meter()
        lay.addWidget(self.meter)

        # четыре ползунка по два в строку: подпись со значением над ползунком
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(2)
        self.thr_lbl = QLabel()
        self.thr_sl = QSlider(Qt.Horizontal)
        self.thr_sl.setRange(-70, -5)
        self.thr_sl.setValue(int(self.s["threshold"]))
        self.thr_sl.valueChanged.connect(self._on_thr)

        self.scr_lbl = QLabel()
        self.scr_sl = QSlider(Qt.Horizontal)
        self.scr_sl.setRange(-67, 0)
        self.scr_sl.setValue(int(self.s["scream_threshold"]))
        self.scr_sl.valueChanged.connect(self._on_scream)

        self.delay_lbl = QLabel()
        self.delay_sl = QSlider(Qt.Horizontal)
        self.delay_sl.setRange(100, 2000)
        self.delay_sl.setSingleStep(50)
        self.delay_sl.setPageStep(100)
        self.delay_sl.setValue(int(self.s["delay"]))
        self.delay_sl.valueChanged.connect(self._on_delay)

        self.hold_lbl = QLabel()
        self.hold_sl = QSlider(Qt.Horizontal)
        self.hold_sl.setRange(300, 5000)
        self.hold_sl.setSingleStep(100)
        self.hold_sl.setPageStep(500)
        self.hold_sl.setValue(int(self.s["hold"]))
        self.hold_sl.valueChanged.connect(self._on_hold)

        for i, (lbl, sl) in enumerate(((self.thr_lbl, self.thr_sl), (self.scr_lbl, self.scr_sl),
                                       (self.delay_lbl, self.delay_sl), (self.hold_lbl, self.hold_sl))):
            r, c = divmod(i, 2)
            grid.addWidget(lbl, r * 2, c)
            grid.addWidget(sl, r * 2 + 1, c)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        # калибровка справа
        row = QHBoxLayout()
        row.addStretch(1)
        self.cal_btn = QPushButton("Калибровка порога")
        self.cal_btn.clicked.connect(self._start_cal)
        row.addWidget(self.cal_btn)
        lay.addLayout(row)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#e05555")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        lay.addStretch(1)

        self._on_thr(self.thr_sl.value())
        self._on_delay(self.delay_sl.value())
        self._on_hold(self.hold_sl.value())
        self._on_scream(self.scr_sl.value())

        self._make_tray()

        # микрофон и цикл 20 раз/с — только пока нужны (контроль включён, калибровка или открыто окно)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self._monitor_sync()

        self.rem_timer = QTimer(self)
        self.rem_timer.timeout.connect(self._rem_tick)
        self.rem_timer.start(1000)

        # таймер присутствия должен существовать до _on_presence (он его запускает)
        self.pres_timer = QTimer(self)
        self.pres_timer.timeout.connect(self._pres_tick)
        self._on_presence(self.pres_chk.isChecked())

        self.as_timer = QTimer(self)
        self.as_timer.timeout.connect(self.asst.idle_check)
        self.as_timer.start(30000)
        if self.a["enabled"]:
            self.asst.start(self._mic_index())
        self._hook_sync()

    # ---- голосовой помощник
    def _build_assistant_tab(self):
        self.a = self.s["assistant"]
        self.asst = Assistant(self.a, lambda: save_settings(self.s), SETTINGS_DIR)
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(4)

        # настройки — таблица в две колонки: [подпись | поле] [подпись | поле]; ячейки копятся по ключам,
        # а порядок строк задаётся в одном месте ниже (grid_fill)
        cells = {}

        def cell(key, label, w):
            cells[key] = (label, w)

        r_top = QHBoxLayout()
        r_top.setSpacing(8)
        v.addLayout(r_top)

        self.as_chk = QCheckBox("Включить помощника (слушать слово-активацию)")
        self.as_chk.setChecked(bool(self.a["enabled"]))
        self.as_chk.toggled.connect(self._as_enabled)
        r_top.addWidget(self.as_chk)

        self.as_ready = QLabel(self.asst.ready_text())
        self.as_ready.setStyleSheet("padding:6px; border:1px solid palette(mid); border-radius:4px")
        self.as_ready.setWordWrap(True)
        r_top.addWidget(self.as_ready, 1)
        self.asst.ready.connect(self.as_ready.setText)

        self.as_mode = QComboBox()
        for label, mode in (("Слово-активация", "wake"), ("Кнопка: зажал — говоришь, отпустил — отправил", "ptt"),
                            ("Слово и кнопка", "both")):
            self.as_mode.addItem(label, mode)
        self.as_mode.setCurrentIndex(max(0, self.as_mode.findData(self.a.get("activation", "wake"))))
        self.as_mode.setToolTip("«Кнопка»: распознавание спит, пока кнопка не зажата (экономит батарею); "
                                "прервать ответ — нажать кнопку.")
        self.as_mode.currentIndexChanged.connect(self._as_mode_changed)
        cell("mode", "Активация:", self.as_mode)

        self.as_wake = QLineEdit(self.a["wake_word"])
        self.as_wake.setToolTip("Можно несколько через запятую: «бот, бота, робот». Сработает любое. "
                                "Лучше слова из 2–3 слогов, не похожие на частые («бот» Vosk часто слышит как «вот»)")
        self.as_wake.editingFinished.connect(self._as_wake)
        cell("wake", "Слово-активация:", self.as_wake)

        self.as_wreply = QLineEdit(self.a.get("wake_reply", "Да?"))
        self.as_wreply.setPlaceholderText("пусто — короткий писк")
        self.as_wreply.setToolTip("Что помощник говорит, когда услышал только слово-обращение и ждёт команду. "
                                  "Несколько через запятую — каждый раз случайное: «Да?, А?, Слушаю». "
                                  "Говорит озвучка, а не модель, поэтому сразу")
        self.as_wreply.editingFinished.connect(
            lambda: self._as_set("wake_reply", self.as_wreply.text().strip()))
        cell("reply", "Отклик:", self.as_wreply)

        krow = QHBoxLayout()
        self.as_key = QLabel(binding_text(self.a.get("ptt_key")))
        self.as_key.setStyleSheet("font-weight:bold")
        krow.addWidget(self.as_key, 1)
        self.as_key_set = QPushButton("Назначить…")
        self.as_key_set.setToolTip("Нажми кнопку мыши (боковую или колесо) или сочетание клавиш. Esc — отмена")
        self.as_key_set.clicked.connect(self._as_key_capture)
        krow.addWidget(self.as_key_set)
        b_kclr = QPushButton("Сбросить")
        b_kclr.clicked.connect(lambda: self._as_key_captured(None, clear=True))
        krow.addWidget(b_kclr)
        cell("key", "Кнопка:", krow)
        self.as_key_block = QCheckBox("Не передавать кнопку другим программам (например, «назад» в браузере)")
        self.as_key_block.setChecked(bool(self.a.get("ptt_block", True)))
        self.as_key_block.toggled.connect(self._as_key_block)
        cell("keyblock", "", self.as_key_block)

        self.hook = InputHook()
        self.hook.binding = self.a.get("ptt_key")
        self.hook.block = bool(self.a.get("ptt_block", True))
        self.hook.pressed.connect(self.asst.ptt_down)
        self.hook.released.connect(self.asst.ptt_up)
        self.hook.captured.connect(self._as_key_captured)

        self.as_follow = QSpinBox()
        self.as_follow.setRange(0, 600)
        self.as_follow.setSingleStep(10)
        self.as_follow.setSuffix(" с")
        self.as_follow.setSpecialValueText("выкл — каждый раз со словом")
        self.as_follow.setToolTip("После ответа помощник столько секунд слушает без слова-обращения: уточнения "
                                  "и ответы на его вопросы идут как продолжение разговора. Каждый ответ продлевает "
                                  "окно. «Стоп», «хватит», «молчи»… заканчивают разговор сразу.")
        self.as_follow.setValue(int(self.a.get("follow_up", 60)))
        self.as_follow.valueChanged.connect(lambda x: self._as_set("follow_up", x))
        cell("follow", "Разговор без слова:", self.as_follow)

        mrow = QHBoxLayout()
        self.as_model = QComboBox()
        self.as_model.setMinimumWidth(200)
        self._as_fill_models()
        self.as_model.currentIndexChanged.connect(self._as_model_changed)
        mrow.addWidget(self.as_model, 1)
        browse = QPushButton("Обзор…")
        browse.clicked.connect(self._as_browse)
        mrow.addWidget(browse)
        cell("model", "Модель:", mrow)

        self.as_vosk = QComboBox()
        self.as_vosk.setToolTip("Модель распознавания речи (Vosk) из папки models. Large быстрая — та же большая "
                                "модель без дорасчёта RNNLM: почти та же точность, грузится ~20 с. Полная чуть "
                                "точнее, но грузится минутами и занимает вдвое больше памяти.")
        for p, label in list_vosk():
            self.as_vosk.addItem(label, p.name)
        cur = self.as_vosk.findData(self.a.get("vosk_model") or "")
        self.as_vosk.setCurrentIndex(max(0, cur))
        self.as_vosk.currentIndexChanged.connect(self._as_vosk_changed)
        cell("vosk", "Распознавание:", self.as_vosk)

        microw = QHBoxLayout()
        self.as_mic = QComboBox()
        self.as_mic.setToolTip("Какой микрофон слушает помощник. «Как у контроля громкости» — тот, что выбран на "
                               "вкладке громкости; «По умолчанию Windows» — устройство записи по умолчанию.")
        self._fill_as_mics()
        self.as_mic.currentIndexChanged.connect(self._as_mic_changed)
        microw.addWidget(self.as_mic, 1)
        b_mref = QPushButton("Обновить")
        b_mref.setToolTip("Заново найти микрофоны (если подключил или отключил устройство)")
        b_mref.clicked.connect(self._refresh_mics)
        microw.addWidget(b_mref)
        cell("mic", "Микрофон:", microw)

        self.as_ctx = QSpinBox()
        self.as_ctx.setRange(2048, 32768)
        self.as_ctx.setSingleStep(2048)
        self.as_ctx.setSuffix(" токенов")
        self.as_ctx.setValue(int(self.a["ctx"]))
        self.as_ctx.editingFinished.connect(self._as_ctx)
        cell("ctx", "Контекст:", self.as_ctx)

        self.as_hist = QSpinBox()
        self.as_hist.setRange(0, 50)
        self.as_hist.setSuffix(" обменов")
        self.as_hist.setValue(int(self.a["history"]))
        self.as_hist.valueChanged.connect(lambda x: self._as_set("history", x))
        cell("hist", "Помнить:", self.as_hist)

        self.as_idle = QSpinBox()
        self.as_idle.setRange(0, 240)
        self.as_idle.setSuffix(" мин (0 = никогда)")
        self.as_idle.setValue(int(self.a["idle_unload"]))
        self.as_idle.valueChanged.connect(lambda x: self._as_set("idle_unload", x))
        cell("idle", "Выгружать при простое:", self.as_idle)

        self.as_steps = QSpinBox()
        self.as_steps.setRange(1, 20)
        self.as_steps.setToolTip("Сколько раз модель может обратиться к инструментам (поиск, запуск) за один вопрос")
        self.as_steps.setValue(int(self.a["max_steps"]))
        self.as_steps.valueChanged.connect(lambda x: self._as_set("max_steps", x))
        cell("steps", "Шагов за вопрос:", self.as_steps)
        self.as_maxtok = QSpinBox()
        self.as_maxtok.setRange(50, 4096)
        self.as_maxtok.setSingleStep(50)
        self.as_maxtok.setSuffix(" токенов")
        self.as_maxtok.setToolTip("Максимальный размер ответа модели; ~1 токен ≈ 3-4 буквы русского текста")
        self.as_maxtok.setValue(int(self.a["max_tokens"]))
        self.as_maxtok.valueChanged.connect(lambda x: self._as_set("max_tokens", x))
        cell("maxtok", "Размер ответа до:", self.as_maxtok)

        # поиск в интернете: браузер Obscura из tools\obscura (без окна), как у агентов llm-panel
        web = QLabel("браузер Obscura (без окна)" if AS.webtools.obscura_exe() else "нет tools\\obscura")
        web.setToolTip("Помощник ищет через DuckDuckGo и читает страницы встроенным браузером Obscura (stealth, "
                       "с JavaScript), сайты по просьбе открывает в обычном браузере Windows")
        cell("search", "Интернет:", web)

        self.as_think = QCheckBox("Рассуждать")
        self.as_think.setToolTip("Модель сначала думает, потом отвечает: умнее, но дольше. Работает только у "
                                 "моделей с рассуждениями (Qwen3.5, gpt-oss, *Thinking); Qwen3-4B-Instruct не умеет")
        self.as_think.setChecked(bool(self.a["reasoning"]))
        cell("think", "Рассуждения:", self.as_think)
        self.as_budget = QSpinBox()
        self.as_budget.setRange(0, 16384)
        self.as_budget.setSingleStep(256)
        self.as_budget.setSuffix(" токенов")
        self.as_budget.setSpecialValueText("без лимита")
        self.as_budget.setToolTip("Сколько токенов модель может потратить на рассуждение за шаг; 0 — без лимита")
        self.as_budget.setValue(int(self.a["reasoning_budget"]))
        self.as_budget.setEnabled(self.as_think.isChecked())
        self.as_budget.valueChanged.connect(lambda x: self._as_set("reasoning_budget", x))
        cell("budget", "Бюджет рассуждений:", self.as_budget)

        def think_toggled(on):
            self._as_set("reasoning", on)
            self.as_budget.setEnabled(on)
        self.as_think.toggled.connect(think_toggled)
        
        # движок озвучки: Silero (нейросеть, качественнее) или голоса Windows (мгновенные); голос зависит от движка
        self.as_engine = QComboBox()
        self.as_engine.addItem("Silero (качественно, без интернета)", "silero")
        self.as_engine.addItem("Голос Windows (быстро)", "windows")
        self.as_engine.setToolTip("Silero: русская нейросеть на процессоре; первый запуск скачивает модель (~60 МБ) "
                                  "и нужен torch: pip install torch --index-url https://download.pytorch.org/whl/cpu. "
                                  "Нет torch — помощник сам говорит голосом Windows.")
        self.as_engine.setCurrentIndex(max(0, self.as_engine.findData(self.a.get("tts_engine", "silero"))))
        cell("tts", "Озвучка:", self.as_engine)
        self.as_tstream = QCheckBox("Говорить по ходу ответа")
        self.as_tstream.setToolTip("Предложения озвучиваются, пока модель ещё пишет ответ: первый звук раньше. "
                                   "Выключено: говорит после того, как ответ готов целиком.")
        self.as_tstream.setChecked(bool(self.a.get("tts_stream", True)))
        self.as_tstream.toggled.connect(lambda x: self._as_set("tts_stream", x))
        cell("tstream", "", self.as_tstream)

        self.as_voice = QComboBox()  # голоса Windows
        voices = list_voices()
        self.as_voice.addItem("(русский по умолчанию)", "")
        for d in voices:
            self.as_voice.addItem(d, d)
        i = self.as_voice.findData(self.a["voice"])
        self.as_voice.setCurrentIndex(max(0, i))
        self.as_voice.currentIndexChanged.connect(lambda _: self._as_set("voice", self.as_voice.currentData()))
        self.as_svoice = QComboBox()  # голоса Silero
        for vid, vname in tts_silero.VOICES:
            self.as_svoice.addItem(f"{vname} ({vid})", vid)
        self.as_svoice.setCurrentIndex(max(0, self.as_svoice.findData(self.a.get("silero_voice", "xenia"))))
        self.as_svoice.currentIndexChanged.connect(
            lambda _: (self._as_set("silero_voice", self.as_svoice.currentData()), self.asst.reset_tts()))
        b_say = QToolButton()
        b_say.setText("▶")
        b_say.setToolTip("Прослушать выбранный голос")
        b_say.clicked.connect(lambda: self.asst.speak_sample())
        vrow = QHBoxLayout()
        vrow.setSpacing(4)
        vrow.addWidget(self.as_voice, 1)
        vrow.addWidget(self.as_svoice, 1)
        vrow.addWidget(b_say)

        def engine_changed(_=None):
            silero = self.as_engine.currentData() == "silero"
            self.as_svoice.setVisible(silero)
            self.as_voice.setVisible(not silero)
        self.as_engine.currentIndexChanged.connect(
            lambda _: (self._as_set("tts_engine", self.as_engine.currentData()), self.asst.reset_tts(),
                       engine_changed()))
        # до размещения в окне виджеты без родителя показывать нельзя (всплывут отдельными окнами): только прячем лишний
        (self.as_voice if self.as_engine.currentData() == "silero" else self.as_svoice).hide()
        cell("voice", "Голос:", vrow)
        self.as_rate = QSpinBox()
        self.as_rate.setToolTip("-10..10. Голос Windows: плавно. Silero: пять ступеней (очень медленно, медленно, "
                                "обычно, быстро, очень быстро)")
        self.as_rate.setRange(-10, 10)
        self.as_rate.setValue(int(self.a["rate"]))
        self.as_rate.valueChanged.connect(lambda x: self._as_set("rate", x))
        cell("rate", "Скорость речи:", self.as_rate)

        self.as_barge = QCheckBox("Замолкать, когда начинаю говорить")
        self.as_barge.setToolTip("Заговорил во время ответа: озвучка обрывается, сказанное станет новой командой "
                                 "без слова-обращения. Стоп-слова («стоп», «хватит», «молчи», «замолкни», «заткнись», "
                                 "«не говори»…) работают всегда. Свой голос из колонок помощник отсеивает по словам ответа.")
        self.as_barge.setChecked(bool(self.a.get("barge_in", True)))
        self.as_barge.toggled.connect(lambda x: self._as_set("barge_in", x))
        cell("barge", "", self.as_barge)

        self.as_fix = QCheckBox("Исправлять распознанное по смыслу")
        self.as_fix.setToolTip("Перед ответом модель исправляет ошибки распознавания в команде с учётом последних "
                               "реплик разговора («квен» → Qwen, неверные окончания, слитые слова). В журнале строка "
                               "✏️ с исправленным текстом. Цена: отдельный запрос, около 0,5 с на маленькой модели "
                               "и 2–4 с на большой MoE.")
        self.as_fix.setChecked(bool(self.a.get("stt_fix", False)))
        self.as_fix.toggled.connect(lambda x: self._as_set("stt_fix", x))
        cell("sttfix", "", self.as_fix)

        # длинные подписи в списках не должны раздвигать окно шире экрана: список сжимается, полный текст — в выпадашке
        for cb in (self.as_mode, self.as_model, self.as_vosk, self.as_mic, self.as_voice, self.as_svoice, self.as_engine):
            cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(14)

        left = ("mode", "wake", "reply", "key", "keyblock", "follow", "barge", "mic", "tts", "tstream", "voice", "rate", "think", "budget")
        right = ("model", "vosk", "sttfix", "ctx", "hist", "idle", "steps", "maxtok", "search")
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setHorizontalSpacing(8)
        for col0, keys in ((0, left), (2, right)):
            for r, key in enumerate(keys):
                label, w = cells[key]
                lb = QLabel(label)
                lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if col0:
                    lb.setContentsMargins(24, 0, 0, 0)  # просвет между колонками
                grid.addWidget(lb, r, col0)
                if isinstance(w, QWidget):
                    grid.addWidget(w, r, col0 + 1)
                else:
                    grid.addLayout(w, r, col0 + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        v.addLayout(grid)

        # три ползунка в одну строку: подпись со значением над каждым
        r_sl = QHBoxLayout()
        r_sl.setSpacing(16)
        r_sl.addLayout(self._as_slider(
            "mic_sens", 0, 100, 5, lambda x: f"{x} %  (порог {gate_db(x):.0f} дБ; ниже — громче говорить)",
            "Чувствительность:"), 1)
        r_sl.addLayout(self._as_slider(
            "send_delay", 0, 3000, 100, lambda x: f"{x / 1000:.1f} с перед отправкой модели", "Ждать после речи:"), 1)
        r_sl.addLayout(self._as_slider("tts_volume", 0, 150, 5, lambda x: f"{x} %", "Громкость голоса:"), 1)
        v.addLayout(r_sl)


        v.addWidget(QLabel("Системный промпт:"))
        self.as_prompt = QPlainTextEdit(self.a["system_prompt"])
        self.as_prompt.setFixedHeight(54)
        self.as_prompt.textChanged.connect(lambda: self._as_set("system_prompt", self.as_prompt.toPlainText()))
        v.addWidget(self.as_prompt)

        self.as_state = QLabel("Выключен")
        self.as_state.setStyleSheet("font-weight:bold")
        self.as_state.setWordWrap(True)
        v.addWidget(self.as_state)

        # ---- панель «Модель»: одна строка состояния и скорости, контекст полоской (видна всегда)
        lrow2 = QHBoxLayout()
        lrow2.setSpacing(14)
        self.as_live_state = QLabel("🟢 готово")
        self.as_live_state.setStyleSheet("font-weight:bold")
        self.as_live_state.setMinimumWidth(190)
        lrow2.addWidget(self.as_live_state)
        self.as_live_gen = QLabel("Генерация: — ток/с")
        self.as_live_gen.setToolTip("Скорость, с которой модель пишет ответ (токенов в секунду)")
        lrow2.addWidget(self.as_live_gen)
        self.as_live_read = QLabel("Чтение: — ток/с")
        self.as_live_read.setToolTip("Скорость, с которой модель читает вопрос и историю (токенов в секунду), "
                                     "в скобках — сколько токенов прочитано")
        lrow2.addWidget(self.as_live_read)
        self.as_live_time = QLabel("Время: — с")
        lrow2.addWidget(self.as_live_time)
        lrow2.addStretch(1)
        self.as_live_ctx = QProgressBar()
        self.as_live_ctx.setToolTip("Сколько контекста модели занято: вопрос, история и ответ")
        self.as_live_ctx.setFixedSize(190, 16)
        self.as_live_ctx.setRange(0, max(1, int(self.a["ctx"])))
        self.as_live_ctx.setValue(0)
        self.as_live_ctx.setFormat(f"0 / {self._k(int(self.a['ctx']))}")
        lrow2.addWidget(self.as_live_ctx)
        v.addLayout(lrow2)
        self._live_t0 = 0.0     # начало текущего вопроса (для «Время»)
        self._live_phase = "idle"

        # ---- сворачиваемый «Живой вывод»: рассуждения серым, ответ обычным
        self.as_live_text = QPlainTextEdit()
        self.as_live_text.setReadOnly(True)
        self.as_live_text.setFixedHeight(92)  # ~5 строк
        self.as_live_text.setPlaceholderText("Здесь появляется текст, пока модель думает и пишет")
        self.as_live_box = self._collapsible(v, "Живой вывод", "live_open", self.as_live_text)

        # ---- сворачиваемый «Диалог»: журнал и строка вопроса
        chat = QWidget()
        cl = QVBoxLayout(chat)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(4)
        self.as_log = QPlainTextEdit()
        self.as_log.setReadOnly(True)
        self.as_log.setMaximumBlockCount(500)
        self.as_log.setMinimumHeight(110)
        cl.addWidget(self.as_log, 1)

        qrow = QHBoxLayout()
        self.as_input = QLineEdit()
        self.as_input.setPlaceholderText("Спросить текстом (ответ тоже озвучится)…")
        self.as_input.returnPressed.connect(self._as_ask_text)
        qrow.addWidget(self.as_input, 1)
        b_stop = QPushButton("Стоп")
        b_stop.clicked.connect(self.asst.stop_speech)
        qrow.addWidget(b_stop)
        b_clear = QPushButton("Забыть разговор")
        b_clear.clicked.connect(self._as_clear)
        qrow.addWidget(b_clear)
        cl.addLayout(qrow)
        self.as_chat_box = self._collapsible(v, "Диалог", "chat_open", chat, stretch=1)

        self.asst.log.connect(self.as_log.appendPlainText)
        self.asst.log.connect(self._as_logfile)
        self.asst.state.connect(self.as_state.setText)
        self.asst.llm_live.connect(self._as_live)  # из потока ответа: очередь Qt, окно не блокируется
        return page

    @staticmethod
    def _k(n):
        """Токены коротко: 3277 -> «3.2K», 16384 -> «16K»."""
        k = n / 1024
        return f"{k:.0f}K" if abs(k - round(k)) < 0.05 else f"{k:.1f}K"

    @staticmethod
    def _scroll(page):
        """Вкладка в прокрутке: на низком экране содержимое не уезжает за низ окна."""
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.NoFrame)
        sc.setWidget(page)
        return sc

    def _collapsible(self, layout, title, key, content, stretch=0):
        """Сворачиваемый блок: кнопка-заголовок «▸ / ▾ Название» и контейнер. Состояние — в настройках помощника
        (ключ key), по умолчанию свёрнут. Возвращает кнопку-заголовок."""
        btn = QToolButton()
        btn.setCheckable(True)
        btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        btn.setAutoRaise(True)
        btn.setStyleSheet("QToolButton { font-weight:bold; padding:2px 4px }")
        head = QHBoxLayout()
        head.addWidget(btn)
        head.addStretch(1)
        layout.addLayout(head)
        layout.addWidget(content, stretch)

        def apply(on):
            btn.setText(("▾ " if on else "▸ ") + title)
            content.setVisible(on)

        def toggled(on):
            apply(on)
            self._as_set(key, on)
        btn.setChecked(bool(self.a.get(key, False)))
        apply(btn.isChecked())
        btn.toggled.connect(toggled)
        return btn

    # ---- живая панель модели
    def _as_live(self, d):
        """Ход ответа модели (сигнал Assistant.llm_live): состояние, скорость, контекст и живой текст."""
        ph = d.get("phase") or "idle"
        if ph == "loading":
            self.as_live_state.setText("⏳ загрузка модели…")
            self._live_phase = ph
            return
        if ph == "idle":
            self.as_live_state.setText("🟢 готово")  # цифры последнего ответа остаются на экране
            self._live_phase = ph
            return
        now = time.time()
        if self._live_phase in ("idle", "loading"):  # начался новый вопрос
            self._live_t0 = now
        step = int(d.get("step") or 1)
        tail = f"  · шаг {step}/{d.get('steps')}" if step > 1 else ""
        if ph == "tool_run":
            self.as_live_state.setText(f"🔧 инструмент: {d.get('tool') or '?'}{tail}")
            self.as_live_time.setText(f"Время: {now - self._live_t0:.1f} с")
            self._live_phase = ph
            return
        names = {"prompt": "📥 читает вопрос", "think": "💭 думает", "write": "✍ пишет",
                 "tool": "🔧 готовит вызов инструмента", "done": "🟢 готово"}
        self.as_live_state.setText(names.get(ph, ph) + tail)
        if ph == "prompt" and self._live_phase != "prompt":
            self.as_live_text.clear()  # новый шаг модели: живой текст начинается заново
        self._live_phase = ph
        gen, rd = d.get("tps") or 0, d.get("prompt_tps") or 0
        self.as_live_gen.setText(f"Генерация: {gen:.1f} ток/с" if gen else "Генерация: — ток/с")
        self.as_live_read.setText(f"Чтение: {rd:.0f} ток/с ({d.get('prompt_n') or 0} ток)" if rd
                                  else "Чтение: — ток/с")
        self.as_live_time.setText(f"Время: {now - self._live_t0:.1f} с")
        cmax = int(d.get("ctx_max") or self.a.get("ctx") or 0) or 1
        used = int(d.get("ctx_used") or 0)
        self.as_live_ctx.setRange(0, cmax)
        self.as_live_ctx.setValue(min(used, cmax))
        self.as_live_ctx.setFormat(f"{self._k(used)} / {self._k(cmax)}")
        if self.as_live_text.isVisible():  # свёрнутый блок не перерисовываем
            rc, ct = (d.get("reasoning") or "")[-3000:], (d.get("content") or "")[-3000:]
            ed = self.as_live_text
            ed.setUpdatesEnabled(False)
            ed.clear()
            cur = ed.textCursor()
            if rc:
                gray = QTextCharFormat()
                gray.setForeground(QColor(130, 130, 130))
                cur.insertText("💭 " + rc + ("\n\n" if ct else ""), gray)
            if ct:
                cur.insertText(ct, QTextCharFormat())
            ed.setUpdatesEnabled(True)
            ed.verticalScrollBar().setValue(ed.verticalScrollBar().maximum())

    def _as_logfile(self, line):
        """Журнал помощника ещё и в файл assistant.log в папке настроек (старый — в assistant.log.1)."""
        try:
            os.makedirs(SETTINGS_DIR, exist_ok=True)
            p = os.path.join(SETTINGS_DIR, "assistant.log")
            if os.path.exists(p) and os.path.getsize(p) > 2_000_000:
                os.replace(p, p + ".1")
            with open(p, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        except OSError:
            pass

    def _as_slider(self, key, lo, hi, step, fmt, title=""):
        """Ползунок настройки помощника с подписью значения; сохраняется сразу. С title — подпись над ползунком
        (для ряда из нескольких ползунков), без — подпись справа."""
        box = QVBoxLayout() if title else QHBoxLayout()
        box.setSpacing(2)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(lo, hi)
        sl.setSingleStep(step)
        sl.setPageStep(step * 2)
        sl.setValue(int(self.a[key]))
        pre = (title + " ") if title else ""
        lbl = QLabel(pre + fmt(sl.value()))
        if title:
            lbl.setWordWrap(True)
        else:
            lbl.setMinimumWidth(150)

        def changed(x):
            lbl.setText(pre + fmt(x))
            self._as_set(key, x)
        sl.valueChanged.connect(changed)
        if title:
            box.addWidget(lbl)
            box.addWidget(sl)
        else:
            box.addWidget(sl, 1)
            box.addWidget(lbl)
        return box

    def _mic_index(self):
        """Имя микрофона помощника для процесса распознавания ("" — по умолчанию Windows)."""
        m = self.a.get("mic", "@same")
        return self.s["device"] if m == "@same" else m

    def _fill_as_mics(self):
        self.as_mic.blockSignals(True)
        self.as_mic.clear()
        self.as_mic.addItem("Как у контроля громкости", "@same")
        self.as_mic.addItem("По умолчанию Windows", "")
        try:
            devs = list_input_devices()
        except Exception:
            devs = []
        for _, name in devs:
            self.as_mic.addItem(name, name)
        cur = self.a.get("mic", "@same")
        i = self.as_mic.findData(cur)
        if i < 0:  # выбранный микрофон сейчас не подключён: показываем его, при старте возьмётся по умолчанию
            self.as_mic.addItem(f"{cur} (не подключён)", cur)
            i = self.as_mic.count() - 1
        self.as_mic.setCurrentIndex(i)
        self.as_mic.blockSignals(False)

    def _as_mic_changed(self, i):
        self._as_set("mic", self.as_mic.itemData(i))
        if self.a["enabled"]:
            self.asst.start(self._mic_index())

    def _refresh_mics(self):
        """Заново опросить устройства (подключили или отключили микрофон): PortAudio помнит список со старта."""
        self.audio.stop()
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass
        self._fill_devices()
        self._fill_as_mics()
        self._monitor_sync()
        if self.a["enabled"]:
            self.asst.start(self._mic_index())

    def _as_set(self, key, val):
        self.a[key] = val
        save_settings(self.s)

    # ---- кнопка «зажал — говоришь»
    def _hook_sync(self):
        """Перехват мыши и клавиатуры работает, только когда нужен: помощник включён, кнопка назначена и режим
        с кнопкой, либо идёт назначение кнопки."""
        need = self.hook.capturing or (self.a["enabled"] and self.a.get("ptt_key")
                                       and self.a.get("activation", "wake") != "wake")
        if need:
            self.hook.start()
        else:
            self.hook.stop()

    def _as_mode_changed(self, i):
        mode = self.as_mode.itemData(i)
        self._as_set("activation", mode)
        self.asst.set_activation(mode)
        if mode != "wake" and not self.a.get("ptt_key"):
            self.as_state.setText("Назначь кнопку: «Назначить…» и нажми кнопку мыши или сочетание клавиш")
        self._hook_sync()

    def _as_key_capture(self):
        self.hook.capturing = True
        self.as_key.setText("Нажми кнопку мыши или сочетание клавиш… (Esc — отмена)")
        self.as_key_set.setEnabled(False)
        self._hook_sync()

    def _as_key_captured(self, b, clear=False):
        self.hook.capturing = False
        self.as_key_set.setEnabled(True)
        if b is not None or clear:
            self._as_set("ptt_key", b)
            self.hook.binding = b
        self.as_key.setText(binding_text(self.a.get("ptt_key")))
        self._hook_sync()

    def _as_key_block(self, v):
        self._as_set("ptt_block", v)
        self.hook.block = v

    def _as_vosk_changed(self, i):
        self._as_set("vosk_model", self.as_vosk.itemData(i) or "")
        if self.a["enabled"]:
            self.asst.start(self._mic_index())

    def _as_enabled(self, v):
        self._as_set("enabled", v)
        if v:
            self.asst.start(self._mic_index())
        else:
            self.asst.shutdown()
            self.as_state.setText("Выключен, модель выгружена")
        self._hook_sync()

    def _as_wake(self):
        w = ", ".join(p.strip() for p in self.as_wake.text().lower().split(",") if p.strip())
        if w and w != self.a["wake_word"]:
            self._as_set("wake_word", w)

    def _as_fill_models(self):
        self.as_model.blockSignals(True)
        self.as_model.clear()
        cur = self.a["model_path"]
        root = os.path.dirname(os.path.dirname(cur)) if cur else ""
        items = list_ggufs(root) if root and os.path.isdir(root) else []
        if cur and all(p != cur for p, _ in items):
            items.insert(0, (cur, os.path.basename(cur)))
        for p, label in items:
            self.as_model.addItem(label, p)
            self.as_model.setItemData(self.as_model.count() - 1, p, Qt.ToolTipRole)
        self.as_model.setCurrentIndex(max(0, self.as_model.findData(cur)))
        self.as_model.blockSignals(False)

    def _as_model_changed(self, _):
        p = self.as_model.currentData()
        if p and p != self.a["model_path"]:
            self._as_set("model_path", p)
            self.as_log.appendPlainText(f"Модель: {os.path.basename(p)}")
            self.asst.restart_model()

    def _as_browse(self):
        start = os.path.dirname(self.a["model_path"]) if self.a["model_path"] else ""
        p, _ = QFileDialog.getOpenFileName(self, "Файл модели GGUF", start, "GGUF (*.gguf)")
        if p:
            p = os.path.normpath(p)
            self._as_set("model_path", p)
            self._as_fill_models()
            self.asst.restart_model()

    def _as_ctx(self):
        v = self.as_ctx.value()
        if v != int(self.a["ctx"]):
            self._as_set("ctx", v)
            self.asst.restart_model()

    def _as_ask_text(self):
        t = self.as_input.text().strip()
        if t:
            self.as_input.clear()
            self.asst.ask(t)

    def _as_clear(self):
        self.asst.clear_history()
        self.as_log.appendPlainText("— разговор забыт —")

    # ---- присутствие (анти-AFK)
    def _build_presence_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        info = QLabel(
            "Имитирует твоё присутствие за компьютером, чтобы Discord не считал тебя "
            "отошедшим и не перекидывал в AFK-канал.\n\n"
            "Когда ввода нет дольше заданного времени, программа незаметно сдвигает мышь "
            "на 1 пиксель и сразу возвращает обратно. Пока ты сам работаешь, она ничего не делает. "
            "Ещё не даёт экрану погаснуть и ПК уснуть."
        )
        info.setWordWrap(True)
        v.addWidget(info)

        self.pres_chk = QCheckBox("Имитировать присутствие")
        self.pres_chk.setChecked(bool(self.s["presence"]))
        self.pres_chk.toggled.connect(self._on_presence)
        v.addWidget(self.pres_chk)

        row = QHBoxLayout()
        row.addWidget(QLabel("Шевелить мышь после бездействия:"))
        self.pres_idle = QSpinBox()
        self.pres_idle.setRange(PRESENCE_IDLE_MIN, PRESENCE_IDLE_MAX)
        self.pres_idle.setSuffix(" мин")
        self.pres_idle.setValue(int(self.s["presence_idle"]))
        self.pres_idle.valueChanged.connect(self._on_presence_idle)
        row.addWidget(self.pres_idle)
        row.addStretch(1)
        v.addLayout(row)

        self.pres_status = QLabel("")
        self.pres_status.setStyleSheet("color:#999")
        self.pres_status.setWordWrap(True)
        v.addWidget(self.pres_status)
        v.addStretch(1)
        self.pres_count = 0
        return page

    def _on_presence(self, v):
        self.s["presence"] = v
        save_settings(self.s)
        if hasattr(self, "a_presence") and self.a_presence.isChecked() != v:
            self.a_presence.setChecked(v)
        keep_awake(v)
        if v:
            self.pres_timer.start(15000)
            self._pres_tick()
        else:
            self.pres_timer.stop()
            self.pres_status.setText("Выключено.")

    def _on_presence_idle(self, v):
        self.s["presence_idle"] = v
        save_settings(self.s)

    def _pres_tick(self):
        idle = system_idle_sec()
        if idle >= self.s["presence_idle"] * 60:
            if nudge_mouse():
                self.pres_count += 1
            keep_awake(True)  # продлеваем на всякий случай
        self.pres_status.setText(
            f"Работает. Бездействие сейчас: {int(idle // 60)} мин {int(idle % 60)} с. "
            f"Имитаций ввода за сеанс: {self.pres_count}."
        )

    # ---- напоминания
    def _build_reminders_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        holder = QWidget()
        self.rem_box = QVBoxLayout(holder)
        self.rem_box.setContentsMargins(0, 0, 0, 0)
        self.rem_empty = QLabel("Напоминаний пока нет. Создай первое, например для зарядки.")
        self.rem_empty.setStyleSheet("color:#999")
        self.rem_empty.setWordWrap(True)
        self.rem_box.addWidget(self.rem_empty)
        self.rem_box.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(holder)
        v.addWidget(scroll, 1)
        btn = QPushButton("Создать напоминание")
        btn.clicked.connect(self._rem_create)
        v.addWidget(btn)

        self.rem_rows = []
        now = time.time()
        for r in self.s["reminders"]:
            for k, val in REM_DEFAULT.items():
                r.setdefault(k, val)
            # пока программа была закрыта, время прошло: цикл — отсчёт заново, без пачки старых
            # показов; пропущенный будильник не сбрасываем — он сработает сразу
            if r["running"] and not r["once"] and r["next_at"] < now:
                r["next_at"] = now + r["interval"] * 60
            self._add_rem_row(r)
        return page

    def _add_rem_row(self, rem):
        row = ReminderRow(self, rem)
        self.rem_rows.append(row)
        self.rem_box.insertWidget(self.rem_box.count() - 1, row)
        self.rem_empty.setVisible(False)

    def _rem_create(self):
        rem = dict(REM_DEFAULT)
        dlg = ReminderDialog(self, rem, "Новое напоминание")
        if dlg.exec() != QDialog.Accepted:
            return
        rem.update(dlg.values())
        rem["start_at"] = dlg.start_at()
        if rem["active"]:  # создал — и отсчёт уже идёт от «Считать с»
            rem["running"] = True
            rem["next_at"] = rem_first_at(rem["start_at"], rem["interval"], rem["once"], time.time())
        self.s["reminders"].append(rem)
        save_settings(self.s)
        self._add_rem_row(rem)

    def _rem_edit(self, row):
        r = row.rem
        # идёт отсчёт: в поле его начало (следующий показ минус интервал), иначе сейчас
        start = r["next_at"] - r["interval"] * 60 if r["running"] else None
        dlg = ReminderDialog(self, r, "Изменить напоминание", start)
        if dlg.exec() != QDialog.Accepted:
            return
        old = (r["interval"], r["once"])
        r.update(dlg.values())
        # поменяли время начала: считаем от него (и запускаем); поменяли интервал или режим: заново
        if r["active"] and dlg.start_changed() or r["running"] and (r["interval"], r["once"]) != old:
            r["start_at"] = dlg.start_at()
            r["running"] = r["running"] or dlg.start_changed()
            r["done"] = False
            r["next_at"] = rem_first_at(r["start_at"], r["interval"], r["once"], time.time())
        save_settings(self.s)
        row.refresh(time.time())

    def _rem_delete(self, row):
        ans = QMessageBox.question(self, "Удалить", f"Удалить напоминание «{row.title.text()}»?")
        if ans != QMessageBox.Yes:
            return
        # по идентичности, а не по равенству: два одинаковых напоминания не перепутаются
        self.s["reminders"] = [r for r in self.s["reminders"] if r is not row.rem]
        save_settings(self.s)
        self.rem_rows.remove(row)
        self.rem_box.removeWidget(row)
        row.deleteLater()
        self.rem_empty.setVisible(not self.rem_rows)

    def _rem_active(self, row, v):
        r = row.rem
        r["active"] = v
        if v and r["running"]:
            r["next_at"] = time.time() + r["interval"] * 60  # включили: отсчёт с нуля
        save_settings(self.s)
        row.refresh(time.time())

    def _rem_start(self, row):
        r = row.rem
        r["running"] = not r["running"]
        if r["running"]:
            r["next_at"] = time.time() + r["interval"] * 60
            r["done"] = False
        save_settings(self.s)
        row.refresh(time.time())

    def _rem_tick(self):
        now = time.time()
        dirty = False
        for row in self.rem_rows:
            r = row.rem
            if r["active"] and r["running"] and now >= r["next_at"]:
                self.rem_overlay.push(r["text"], r["show"], r["color"])
                if r["sound"]:
                    threading.Thread(target=winsound.Beep, args=(660, 300), daemon=True).start()
                if r["once"]:  # будильник: сработал и остановился, «Старт» — завести снова
                    r["running"] = False
                    r["done"] = True
                else:
                    # от текущего момента: после сна ПК не будет пачки пропущенных показов
                    r["next_at"] = now + r["interval"] * 60
                dirty = True
            row.refresh(now)
        if dirty:
            save_settings(self.s)

    # ---- трей
    def _make_tray(self):
        self.tray = QSystemTrayIcon(make_icon(), self)
        self.tray.setToolTip("VoiceDetector")
        menu = QMenu()
        a_open = QAction("Открыть", self)
        a_open.triggered.connect(self.show_window)
        self.a_pause = QAction("Пауза", self)
        self.a_pause.setCheckable(True)
        self.a_pause.toggled.connect(lambda v: self.enabled.setChecked(not v))
        self.a_presence = QAction("Имитировать присутствие", self)
        self.a_presence.setCheckable(True)
        self.a_presence.setChecked(bool(self.s["presence"]))
        self.a_presence.toggled.connect(lambda v: self.pres_chk.setChecked(v))
        a_exit = QAction("Выход", self)
        a_exit.triggered.connect(self.quit_app)
        menu.addAction(a_open)
        menu.addAction(self.a_pause)
        menu.addAction(self.a_presence)
        menu.addSeparator()
        menu.addAction(a_exit)
        self._menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self.show_window() if r == QSystemTrayIcon.Trigger else None
        )
        self.tray.show()
        self.asst.ready.connect(self._tray_ready)
        self.asst.all_ready.connect(lambda: self.tray.showMessage(
            "Помощник готов", f"Распознавание и модель загружены. Скажи «{self.a['wake_word'].split(',')[0].strip()}» и вопрос.",
            QSystemTrayIcon.Information, 4000))
        self._tray_ready(self.asst.ready_text())

    def _tray_ready(self, text):
        """Подсказка иконки трея: состояние помощника (в Windows не длиннее 127 символов)."""
        if not self.a.get("enabled"):
            self.tray.setToolTip("VoiceDetector")
            return
        s, l = self.asst.stt[0], self.asst.llm[0]
        short = {"loading": "загружается", "ready": "готово", "unloaded": "выгружена", "error": "ошибка",
                 "off": "выкл"}
        self.tray.setToolTip(f"VoiceDetector\nРаспознавание: {short.get(s, s)}\nМодель: {short.get(l, l)}")

    def show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def _monitor_sync(self):
        """Монитор громкости работает, только когда нужен: на паузе и со скрытым окном микрофон закрыт."""
        if not hasattr(self, "timer"):
            return
        if self.s["enabled"] or self.cal is not None or self.isVisible():
            if self.audio.stream is None:
                self.audio.start(self.s["device"])
            if not self.timer.isActive():
                self.timer.start(TICK_MS)
        else:
            self.timer.stop()
            self.audio.stop()

    def showEvent(self, e):
        super().showEvent(e)
        self._monitor_sync()

    def hideEvent(self, e):
        super().hideEvent(e)
        self._monitor_sync()

    def quit_app(self):
        self.pres_timer.stop()
        keep_awake(False)
        self.hook.capturing = False
        self.hook.stop()
        self.asst.shutdown(wait=True)
        self.audio.stop()
        self.overlay.hide()
        self.rem_overlay.close_all()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, e):
        e.ignore()
        self.hide()
        if not self.tray_notified:
            self.tray.showMessage("VoiceDetector", "Работаю в трее. Выход — через меню иконки.",
                                  QSystemTrayIcon.Information, 3000)
            self.tray_notified = True

    # ---- настройки
    def _fill_devices(self):
        self.combo.blockSignals(True)
        self.combo.clear()
        try:
            devs = list_input_devices()
        except Exception:
            devs = []
        self.combo.addItem("По умолчанию Windows", "")
        for _, name in devs:
            self.combo.addItem(name, name)
        cur = self.s["device"]
        i = self.combo.findData(cur)
        if i < 0 and cur:
            self.combo.addItem(f"{cur} (не подключён)", cur)
            i = self.combo.count() - 1
        self.combo.setCurrentIndex(max(0, i))
        self.combo.blockSignals(False)

    def _on_device(self, _):
        self.s["device"] = self.combo.currentData() or ""
        save_settings(self.s)
        self.audio.stop()
        self._monitor_sync()
        if self.a["enabled"] and self.a.get("mic", "@same") == "@same":  # помощник слушает тот же микрофон
            self.asst.start(self._mic_index())

    def _on_enabled(self, v):
        self.s["enabled"] = v
        save_settings(self.s)
        self.a_pause.blockSignals(True)
        self.a_pause.setChecked(not v)
        self.a_pause.blockSignals(False)
        if not v:
            self.over_ms = 0
            self.overlay.hide_overlay()
        self._monitor_sync()

    def _on_thr(self, v):
        self.s["threshold"] = v
        self.thr_lbl.setText(f"Порог «громко»: {v} дБ")
        save_settings(self.s)
        # порог крика всегда минимум на 3 дБ выше обычного
        if self.scr_sl.value() < v + 3:
            self.scr_sl.setValue(min(0, v + 3))

    def _on_scream(self, v):
        self.s["scream_threshold"] = v
        self.scr_lbl.setText(f"Порог «крик»: {v} дБ")
        save_settings(self.s)
        if v < self.thr_sl.value() + 3:
            self.thr_sl.setValue(v - 3)

    def _on_delay(self, v):
        self.s["delay"] = v
        self.delay_lbl.setText(f"Реагировать, если громко дольше: {v} мс")
        save_settings(self.s)

    def _on_hold(self, v):
        self.s["hold"] = v
        self.hold_lbl.setText(f"Держать значок после тишины: {v} мс")
        save_settings(self.s)

    def _on_beep(self, v):
        self.s["beep"] = v
        save_settings(self.s)

    def _on_auto(self, v):
        self.s["autostart"] = v
        save_settings(self.s)
        set_autostart(v)

    # ---- калибровка: 3 с тишины, затем 5 с обычной речи
    def _start_cal(self):
        if self.cal is not None:
            return
        self.overlay.hide_overlay()
        self.cal = {"phase": "quiet", "t0": time.time(), "quiet": [], "talk": []}
        self._monitor_sync()

    def _cal_step(self, level):
        c = self.cal
        el = time.time() - c["t0"]
        if c["phase"] == "quiet":
            c["quiet"].append(level)
            self.cal_btn.setText(f"Молчи… {max(0, 3 - el):.0f} с")
            if el >= 3:
                c["phase"], c["t0"] = "talk", time.time()
        else:
            c["talk"].append(level)
            self.cal_btn.setText(f"Говори как обычно… {max(0, 5 - el):.0f} с")
            if el >= 5:
                noise = float(np.median(c["quiet"])) if c["quiet"] else DB_MIN
                talk = float(np.percentile(c["talk"], 90)) if c["talk"] else -35
                thr = max(talk + 4, noise + 8)
                thr = int(round(max(-70, min(-5, thr))))
                self.thr_sl.setValue(thr)
                self.cal = None
                self.cal_btn.setText("Калибровка порога")
                self._monitor_sync()

    # ---- основной цикл
    def _tick(self):
        raw = max(DB_MIN, self.audio.level)
        if raw > self.smooth:
            self.smooth = raw
        else:
            self.smooth += (raw - self.smooth) * 0.3
        thr = self.s["threshold"]

        scr = self.s["scream_threshold"]
        if self.isVisible():  # окно в трее — не перерисовывать шкалу 20 раз в секунду
            self.meter.set_values(self.smooth, thr, scr)
            self.level_lbl.setText(f"{self.smooth:.0f} дБ")
            self.status.setText(f"Ошибка микрофона: {self.audio.error}" if self.audio.error else "")

        if self.cal is not None:
            self._cal_step(self.smooth)
            return
        if not self.s["enabled"]:
            return

        now = time.time()
        if self.smooth > thr:
            self.over_ms += TICK_MS
            self.last_over = now
            # рост сглаженного уровня мгновенный, так что его максимум и есть пик сырого
            self.ep_peak = max(self.ep_peak, self.smooth)
        else:
            self.over_ms = 0
            if not self.overlay.want:  # эпизода нет, пик копим заново
                self.ep_peak = DB_MIN
        self.scream_ms = self.scream_ms + TICK_MS if self.smooth > scr else 0
        is_scream = self.scream_ms >= SCREAM_MS

        if self.over_ms >= self.s["delay"] or is_scream:
            changed = False
            if not self.overlay.want:  # начался новый эпизод
                self.ep_scream = False
                changed = True
            if is_scream and not self.ep_scream:  # в эпизоде впервые крик
                self.ep_scream = True
                changed = True
            if changed and self.s["beep"]:
                freq = 1200 if is_scream else 880
                threading.Thread(target=winsound.Beep, args=(freq, 150), daemon=True).start()
            peak = f"{self.ep_peak:.0f} дБ"
            if self.ep_scream:
                self.overlay.set_content(f"НЕ КРИЧИ! {peak}", True)
            else:
                self.overlay.set_content(f"ТИШЕ! {peak}", False)
            self.overlay.show_overlay()
        elif self.smooth <= thr:
            # гистерезис: гасим, только когда ушли ниже порога на 3 дБ и прошла пауза
            if self.smooth < thr - 3 and (now - self.last_over) * 1000 >= self.s["hold"]:
                self.overlay.hide_overlay()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)

    lock = QLockFile(QDir.temp().filePath(APP_NAME + ".lock"))
    if not lock.tryLock(100):
        sys.exit(0)  # уже запущено

    win = MainWindow(load_settings())
    if "--tray" not in sys.argv:
        win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
