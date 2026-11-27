"""VoiceDetector: предупреждает, если ты говоришь в микрофон слишком громко.
Плюс напоминалки (зарядка и т.п.) с крупной плашкой на экране."""
import copy
import json
import os
import sys
import threading
import time
import winreg
import winsound

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QDir, QLockFile, QPropertyAnimation, QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QHBoxLayout, QLabel, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSlider, QSpinBox, QSystemTrayIcon, QTabWidget, QVBoxLayout, QWidget,
)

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
    "count": 0,         # счётчик превышений
    "scream_threshold": -15,  # дБ, порог крика (выше обычного порога)
    "scream_count": 0,  # счётчик криков
    "reminders": [],    # список напоминаний (см. REM_DEFAULT)
}

REM_INTERVAL_MIN, REM_INTERVAL_MAX = 10, 300  # шаг напоминания, минуты (10 мин … 5 ч)
REM_ONCE_MIN = 1                              # одноразовый будильник: от 1 минуты
REM_SHOW_MIN, REM_SHOW_MAX = 3, 1800         # сколько висит плашка, секунды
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
}


def load_settings():
    s = copy.deepcopy(DEFAULTS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            s.update(json.load(f))
    except Exception:
        pass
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


class ReminderOverlay(QWidget):
    """Крупная плашка по центру экрана. Висит заданное время, клик — закрыть.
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
        self.until = 0.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)

    def push(self, text, show_sec):
        self.queue.append((text, show_sec))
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
        self.text, sec = self.queue.pop(0)
        self.until = time.time() + sec
        scr = QApplication.primaryScreen().geometry()
        w, h = int(scr.width() * 0.6), int(scr.height() * 0.4)
        self.setGeometry(scr.center().x() - w // 2, scr.center().y() - h // 2, w, h)
        self.show()
        self.raise_()
        self.update()
        self.timer.start(250)

    def _tick(self):
        if time.time() >= self.until:
            self._next()
        else:
            self.update()

    def mousePressEvent(self, _):
        self._next()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(25, 125, 90, 242))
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
        p.setPen(QColor(255, 255, 255))
        p.drawText(r, flags, self.text)
        f2 = QFont("Segoe UI", 13)
        p.setFont(f2)
        p.setPen(QColor(255, 255, 255, 190))
        left = max(0.0, self.until - time.time())
        p.drawText(self.rect().adjusted(0, 0, 0, -24), Qt.AlignHCenter | Qt.AlignBottom,
                   f"скроется через {fmt_dur(left)} · клик — закрыть")


class ReminderDialog(QDialog):
    def __init__(self, parent, rem, title):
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

        self.show_sec = QSpinBox()
        self.show_sec.setRange(REM_SHOW_MIN, REM_SHOW_MAX)
        self.show_sec.setSingleStep(5)
        self.show_sec.setSuffix(" с")
        self.show_sec.setValue(int(rem["show"]))
        form.addRow("Плашка висит:", self.show_sec)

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

    def _ok(self):
        if not self.text.toPlainText().strip():
            self.text.setFocus()
            return
        self.accept()

    def values(self):
        return {
            "text": self.text.toPlainText().strip(),
            "interval": self.interval.value(),
            "show": self.show_sec.value(),
            "sound": self.sound.isChecked(),
            "active": self.active.isChecked(),
            "once": self.once.isChecked(),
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
        self.sub.setText(f"{mode} · плашка {r['show']} с · {state}")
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
        self.setMinimumWidth(480)

        self.audio = Audio()
        self.overlay = Overlay()
        self.rem_overlay = ReminderOverlay()
        self.smooth = DB_MIN
        self.over_ms = 0
        self.last_over = 0.0
        self.scream_ms = 0
        self.ep_scream = False  # в текущем эпизоде уже был крик
        self.cal = None
        self.tray_notified = False

        root = QVBoxLayout(self)
        tabs = QTabWidget()
        root.addWidget(tabs)
        voice_page = QWidget()
        lay = QVBoxLayout(voice_page)
        tabs.addTab(voice_page, "Громкость")
        tabs.addTab(self._build_reminders_tab(), "Напоминания")

        self.enabled = QCheckBox("Включено")
        self.enabled.setChecked(self.s["enabled"])
        self.enabled.toggled.connect(self._on_enabled)
        lay.addWidget(self.enabled)

        lay.addWidget(QLabel("Микрофон:"))
        self.combo = QComboBox()
        self._fill_devices()
        self.combo.currentIndexChanged.connect(self._on_device)
        lay.addWidget(self.combo)

        lay.addWidget(QLabel("Текущая громкость (белая черта — порог):"))
        self.meter = Meter()
        lay.addWidget(self.meter)
        self.level_lbl = QLabel("")
        lay.addWidget(self.level_lbl)

        self.thr_lbl = QLabel()
        lay.addWidget(self.thr_lbl)
        self.thr_sl = QSlider(Qt.Horizontal)
        self.thr_sl.setRange(-70, -5)
        self.thr_sl.setValue(int(self.s["threshold"]))
        self.thr_sl.valueChanged.connect(self._on_thr)
        lay.addWidget(self.thr_sl)

        self.scr_lbl = QLabel()
        lay.addWidget(self.scr_lbl)
        self.scr_sl = QSlider(Qt.Horizontal)
        self.scr_sl.setRange(-67, 0)
        self.scr_sl.setValue(int(self.s["scream_threshold"]))
        self.scr_sl.valueChanged.connect(self._on_scream)
        lay.addWidget(self.scr_sl)

        self.delay_lbl = QLabel()
        lay.addWidget(self.delay_lbl)
        self.delay_sl = QSlider(Qt.Horizontal)
        self.delay_sl.setRange(100, 2000)
        self.delay_sl.setSingleStep(50)
        self.delay_sl.setPageStep(100)
        self.delay_sl.setValue(int(self.s["delay"]))
        self.delay_sl.valueChanged.connect(self._on_delay)
        lay.addWidget(self.delay_sl)

        self.hold_lbl = QLabel()
        lay.addWidget(self.hold_lbl)
        self.hold_sl = QSlider(Qt.Horizontal)
        self.hold_sl.setRange(300, 5000)
        self.hold_sl.setSingleStep(100)
        self.hold_sl.setPageStep(500)
        self.hold_sl.setValue(int(self.s["hold"]))
        self.hold_sl.valueChanged.connect(self._on_hold)
        lay.addWidget(self.hold_sl)

        row = QHBoxLayout()
        self.count_lbl = QLabel()
        self.count_lbl.setStyleSheet("font-weight:bold")
        row.addWidget(self.count_lbl, 1)
        reset_btn = QPushButton("Сбросить счётчик")
        reset_btn.clicked.connect(self._reset_count)
        row.addWidget(reset_btn)
        lay.addLayout(row)
        self._show_count()

        self.cal_btn = QPushButton("Калибровка порога")
        self.cal_btn.clicked.connect(self._start_cal)
        lay.addWidget(self.cal_btn)

        self.beep = QCheckBox("Звуковой сигнал")
        self.beep.setChecked(self.s["beep"])
        self.beep.toggled.connect(self._on_beep)
        lay.addWidget(self.beep)

        self.auto = QCheckBox("Запускать вместе с Windows")
        self.auto.setChecked(self.s["autostart"])
        self.auto.toggled.connect(self._on_auto)
        lay.addWidget(self.auto)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#e05555")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)

        self._on_thr(self.thr_sl.value())
        self._on_delay(self.delay_sl.value())
        self._on_hold(self.hold_sl.value())
        self._on_scream(self.scr_sl.value())

        self._make_tray()

        self.audio.start(self.s["device"])
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(TICK_MS)

        self.rem_timer = QTimer(self)
        self.rem_timer.timeout.connect(self._rem_tick)
        self.rem_timer.start(1000)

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
        if rem["once"] and rem["active"]:  # будильник: создал — и он уже тикает
            rem["running"] = True
            rem["next_at"] = time.time() + rem["interval"] * 60
        self.s["reminders"].append(rem)
        save_settings(self.s)
        self._add_rem_row(rem)

    def _rem_edit(self, row):
        r = row.rem
        dlg = ReminderDialog(self, r, "Изменить напоминание")
        if dlg.exec() != QDialog.Accepted:
            return
        old = (r["interval"], r["once"])
        r.update(dlg.values())
        if r["running"] and (r["interval"], r["once"]) != old:
            r["next_at"] = time.time() + r["interval"] * 60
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
                self.rem_overlay.push(r["text"], r["show"])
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
        a_exit = QAction("Выход", self)
        a_exit.triggered.connect(self.quit_app)
        menu.addAction(a_open)
        menu.addAction(self.a_pause)
        menu.addSeparator()
        menu.addAction(a_exit)
        self._menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self.show_window() if r == QSystemTrayIcon.Trigger else None
        )
        self.tray.show()

    def show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def quit_app(self):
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
        for _, name in devs:
            self.combo.addItem(name, name)
        i = self.combo.findData(self.s["device"])
        if i >= 0:
            self.combo.setCurrentIndex(i)
        self.combo.blockSignals(False)

    def _on_device(self, _):
        self.s["device"] = self.combo.currentData() or ""
        save_settings(self.s)
        self.audio.start(self.s["device"])

    def _on_enabled(self, v):
        self.s["enabled"] = v
        save_settings(self.s)
        self.a_pause.blockSignals(True)
        self.a_pause.setChecked(not v)
        self.a_pause.blockSignals(False)
        if not v:
            self.over_ms = 0
            self.overlay.hide_overlay()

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

    # ---- счётчик превышений
    def _show_count(self):
        self.count_lbl.setText(
            f"Превышений: {self.s['count']} · Криков: {self.s['scream_count']}")

    def _reset_count(self):
        self.s["count"] = 0
        self.s["scream_count"] = 0
        save_settings(self.s)
        self._show_count()

    # ---- калибровка: 3 с тишины, затем 5 с обычной речи
    def _start_cal(self):
        if self.cal is not None:
            return
        self.overlay.hide_overlay()
        self.cal = {"phase": "quiet", "t0": time.time(), "quiet": [], "talk": []}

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

    # ---- основной цикл
    def _tick(self):
        raw = max(DB_MIN, self.audio.level)
        if raw > self.smooth:
            self.smooth = raw
        else:
            self.smooth += (raw - self.smooth) * 0.3
        thr = self.s["threshold"]

        scr = self.s["scream_threshold"]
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
        else:
            self.over_ms = 0
        self.scream_ms = self.scream_ms + TICK_MS if self.smooth > scr else 0
        is_scream = self.scream_ms >= SCREAM_MS

        if self.over_ms >= self.s["delay"] or is_scream:
            changed = False
            if not self.overlay.want:  # начался новый эпизод
                self.s["count"] += 1
                self.ep_scream = False
                changed = True
            if is_scream and not self.ep_scream:  # в эпизоде впервые крик
                self.ep_scream = True
                self.s["scream_count"] += 1
                changed = True
            if changed:
                save_settings(self.s)
                self._show_count()
                if self.s["beep"]:
                    freq = 1200 if is_scream else 880
                    threading.Thread(target=winsound.Beep, args=(freq, 150), daemon=True).start()
            if self.ep_scream:
                self.overlay.set_content(f"НЕ КРИЧИ! ({self.s['scream_count']})", True)
            else:
                self.overlay.set_content(f"ТИШЕ! ({self.s['count']})", False)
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
