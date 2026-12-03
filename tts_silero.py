"""Озвучка нейросетью Silero (русский, работает без интернета на процессоре).

Модель лежит в models\\silero\\<MODEL_NAME>.pt и при первом обращении скачивается один раз. torch импортируется
только при первом синтезе: если его нет, synth() бросает SileroError с понятным текстом, а помощник откатывается
на голос Windows. Silero читает только кириллицу и не читает цифры, поэтому текст сначала проходит prepare():
числа -> слова, латиница -> русские буквы, значки (%, ₽, $, °, №...) -> слова.
"""
import html
import os
import re
import threading
import urllib.request
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
MODEL_NAME = "v4_ru"  # для v5: "v5_ru" (файл и ссылка строятся от имени)
MODEL_URL = f"https://models.silero.ai/models/tts/ru/{MODEL_NAME}.pt"
MODEL_PATH = HERE / "models" / "silero" / f"{MODEL_NAME}.pt"
SAMPLE_RATE = 48000   # Silero умеет 8000 / 24000 / 48000
THREADS = 4           # потоки torch: часть процессора остаётся распознаванию Vosk
PAUSE = 0.12          # тишина в конце каждого куска, сек: между предложениями слышна естественная пауза
CHUNK = 300           # длиннее модель за раз не тянет (обрыв или ошибка): длинное режем на предложения

VOICES = [("xenia", "Ксения"), ("kseniya", "Ксения-2"), ("baya", "Байя"), ("aidar", "Айдар"),
          ("eugene", "Евгений")]
DEFAULT_VOICE = "xenia"

_lock = threading.Lock()       # синтез идёт по одному куску: модель и torch не любят параллельных вызовов
_load_lock = threading.Lock()
_model = None


class SileroError(RuntimeError):
    """Silero недоступен целиком (нет torch, не скачалась или не загрузилась модель): откат на голос Windows."""


# ---------------------------------------------------------------------------------------- числа и слова
_ONES = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять",
         "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать",
         "восемнадцать", "девятнадцать"]
_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят",
         "девяносто"]
_HUND = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот"]
# (1, 2-4, 5+, женский род)
_SCALES = [("тысяча", "тысячи", "тысяч", True), ("миллион", "миллиона", "миллионов", False),
           ("миллиард", "миллиарда", "миллиардов", False)]
# порядковые в родительном падеже (для дат: «второго декабря»)
_ORD_ONES = ["", "первого", "второго", "третьего", "четвёртого", "пятого", "шестого", "седьмого", "восьмого",
             "девятого", "десятого", "одиннадцатого", "двенадцатого", "тринадцатого", "четырнадцатого",
             "пятнадцатого", "шестнадцатого", "семнадцатого", "восемнадцатого", "девятнадцатого"]
_ORD_TENS = ["", "", "двадцатого", "тридцатого", "сорокового", "пятидесятого", "шестидесятого", "семидесятого",
             "восьмидесятого", "девяностого"]
_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
           "ноября", "декабря"]
_FEM_NEXT = re.compile(r"\s*(минут|секунд|недел|копе|тысяч|гривн|сотк)", re.I)  # после них «одна, две», не «один, два»

try:  # необязательный пакет: pip install num2words
    from num2words import num2words as _n2w
except Exception:
    _n2w = None


def _plural(n, one, two, five):
    if 11 <= n % 100 <= 14:
        return five
    if n % 10 == 1:
        return one
    if 2 <= n % 10 <= 4:
        return two
    return five


def _triple(n, fem):
    out = []
    h, r = divmod(n, 100)
    if h:
        out.append(_HUND[h])
    if r < 20:
        if r:
            out.append(_fem(_ONES[r], fem) if r < 3 else _ONES[r])
    else:
        t, o = divmod(r, 10)
        out.append(_TENS[t])
        if o:
            out.append(_fem(_ONES[o], fem) if o < 3 else _ONES[o])
    return out


def _fem(word, fem):
    if not fem:
        return word
    return {"один": "одна", "два": "две"}.get(word, word)


def _own_words(n, fem=False):
    """Целое число -> слова (свой вариант без num2words): до миллиардов, женский род для «одна, две»."""
    if n == 0:
        return "ноль"
    if n >= 10 ** 12:
        return " ".join(_ONES[int(d)] for d in str(n))  # длиннее миллиардов: просто по цифрам
    groups = []
    m = n
    while m:
        groups.append(m % 1000)
        m //= 1000
    parts = []
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if not g:
            continue
        if idx == 0:
            parts += _triple(g, fem)
        else:
            one, two, five, f = _SCALES[idx - 1]
            parts += _triple(g, f)
            parts.append(_plural(g, one, two, five))
    return " ".join(parts)


def int_words(n, fem=False):
    """Целое -> слова: num2words, если он установлен (женский род и огромные числа — своим кодом)."""
    if _n2w is not None and not fem and n < 10 ** 12:
        try:
            return str(_n2w(n, lang="ru"))
        except Exception:
            pass
    return _own_words(n, fem)


def _num_words(s, fem=False):
    """Строка «3090» или «3,5» -> слова; дробная часть через «точка» («три точка пять»)."""
    ip, _, fp = s.replace(",", ".").partition(".")
    out = int_words(int(ip), fem and not fp)
    if fp:
        z = len(fp) - len(fp.lstrip("0"))
        out += " точка " + " ".join(["ноль"] * z + ([int_words(int(fp))] if fp.strip("0") else []))
    return out


def _ord_gen(n):
    """Порядковое в родительном падеже для 1..99 (день месяца, конец года); иначе None."""
    if 1 <= n < 20:
        return _ORD_ONES[n]
    if 20 <= n < 100:
        t, o = divmod(n, 10)
        return _ORD_TENS[t] if o == 0 else _TENS[t] + " " + _ORD_ONES[o]
    return None


def _date_words(d, m, y):
    if not (1 <= d <= 31 and 1 <= m <= 12):
        return None
    year = ""
    if y:
        th, rest = divmod(y, 1000)
        if y == 2000:
            year = " двухтысячного года"
        elif 1000 <= y < 3000 and 0 < rest < 100:
            year = f" {int_words(th * 1000)} {_ord_gen(rest)} года"
        else:
            year = f" {int_words(y)} года"
    return f" {_ord_gen(d)} {_MONTHS[m - 1]}{year} "


def _time_words(h, m):
    if h > 23 or m > 59:
        return None
    s = f" {int_words(h)} {_plural(h, 'час', 'часа', 'часов')}"
    if m:
        s += f" {'ноль ' if m < 10 else ''}{int_words(m, True)} {_plural(m, 'минута', 'минуты', 'минут')}"
    return s + " "


_UNITS = {  # знак -> (1, 2-4, 5+ и дробные, женский ли род числительного)
    "%": ("процент", "процента", "процентов", False),
    "₽": ("рубль", "рубля", "рублей", False),
    "$": ("доллар", "доллара", "долларов", False),
    "€": ("евро", "евро", "евро", False),
    "£": ("фунт", "фунта", "фунтов", False),
    "°": ("градус", "градуса", "градусов", False),
}
_NUM = r"\d+(?:[.,]\d+)?"


def _unit_sub(m):
    num, sign = m.group(1), m.group(2)[0]
    one, two, five, fem = _UNITS[sign]
    frac = bool(re.search(r"[.,]\d*[1-9]", num))
    if frac:
        form = two  # «две целых пять десятых процента»: у дробных родительный единственного
    else:
        form = _plural(int(num.split(",")[0].split(".")[0]), one, two, five)
    tail = " Цельсия" if len(m.group(2)) > 1 or re.match(r"°\s*[CcСс]", m.group(2)) else ""
    return f" {_num_words(num, fem)} {form}{tail} "


# ---------------------------------------------------------------------------------------- латиница
_LAT_DI = [("sch", "щ"), ("tch", "ч"), ("igh", "айт"), ("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("th", "т"),
           ("ph", "ф"), ("kh", "х"), ("ck", "к"), ("qu", "кв"), ("ee", "и"), ("oo", "у"), ("you", "ю"),
           ("ya", "я"), ("yu", "ю")]
_LAT = dict(a="а", b="б", c="к", d="д", e="е", f="ф", g="г", h="х", i="и", j="дж", k="к", l="л", m="м", n="н",
            o="о", p="п", q="к", r="р", s="с", t="т", u="у", v="в", w="в", x="кс", y="и", z="з")
_LAT_NAMES = dict(a="эй", b="би", c="си", d="ди", e="и", f="эф", g="джи", h="эйч", i="ай", j="джей", k="кей",
                  l="эл", m="эм", n="эн", o="оу", p="пи", q="кью", r="эр", s="эс", t="ти", u="ю", v="ви",
                  w="дабл-ю", x="икс", y="уай", z="зед")


def _translit(m):
    w = m.group(0)
    if w.isupper() and 2 <= len(w) <= 6 and not re.search(r"[AEIOUY]", w):  # RTX, GPS: по буквам
        return " " + " ".join(_LAT_NAMES[c] for c in w.lower()) + " "
    w, out, i = w.lower().replace("'", ""), [], 0
    if len(w) > 3 and w.endswith("e") and w[-2] not in "aeiouy":  # chrome, google: конечное «e» не читается
        w = w[:-1]
    while i < len(w):
        for k, v in _LAT_DI:
            if w.startswith(k, i):
                out.append(v)
                i += len(k)
                break
        else:
            c = w[i]
            if c == "c" and w[i + 1:i + 2] in ("e", "i", "y"):
                out.append("с")
            else:
                out.append(_LAT.get(c, ""))
            i += 1
    return "".join(out)


_SYMBOLS = [("№", " номер "), ("&", " и "), ("=", " равно "), ("≈", " примерно "), ("≠", " не равно "),
            ("×", " умножить на "), ("%", " процентов "), ("₽", " рублей "), ("$", " долларов "),
            ("€", " евро "), ("£", " фунтов "), ("°", " градусов "), ("+", " плюс "), ("/", " "), ("\\", " "),
            ("@", " "), ("→", " "), ("…", "..."), ("“", '"'), ("”", '"'), ("„", '"'), ("–", "-")]


def prepare(text):
    """Текст для Silero: только кириллица, знаки препинания и слова вместо чисел, латиницы и значков."""
    t = text.replace(" ", " ")
    t = re.sub(r"\b\d{1,3}(?:[ ]\d{3})+\b", lambda m: m.group(0).replace(" ", ""), t)  # «1 000 000»
    t = re.sub(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b",
               lambda m: _date_words(int(m.group(1)), int(m.group(2)), int(m.group(3))) or m.group(0), t)
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda m: _time_words(int(m.group(1)), int(m.group(2))) or m.group(0), t)
    t = re.sub(r"(?<![\w])-(?=\d)", " минус ", t)
    t = re.sub(r"\+(?=\d)", " плюс ", t)
    t = re.sub(rf"(?<!\d)([$€₽£])\s?({_NUM})", lambda m: f"{m.group(2)}{m.group(1)}", t)  # «$5» -> «5$»
    t = re.sub(rf"({_NUM})\s*(°\s*[CcСс]|[%₽$€£°])", _unit_sub, t)
    t = re.sub(_NUM, lambda m: " " + _num_words(m.group(0), bool(_FEM_NEXT.match(t, m.end()))) + " ", t)
    for a, b in _SYMBOLS:
        t = t.replace(a, b)
    t = re.sub(r"[A-Za-z]+(?:'[a-z]+)?", lambda m: " " + _translit(m) + " ", t)
    t = re.sub(r"[^а-яёА-ЯЁ\s.,!?:;\-—«»\"'()]", " ", t)
    return re.sub(r"[ \t]+", " ", t).strip()


def _chunks(text, limit=CHUNK):
    """Куски не длиннее limit по границам предложений (а слишком длинное предложение — по запятой или пробелу)."""
    out, cur = [], ""
    for s in re.split(r"(?<=[.!?…])\s+", text):
        while len(s) > limit:
            cut = max(s.rfind(", ", 0, limit), s.rfind(" ", 0, limit))
            cut = cut + 1 if cut >= 40 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(s[:cut].strip())
            s = s[cut:].strip()
        if cur and len(cur) + len(s) + 1 > limit:
            out.append(cur)
            cur = ""
        cur = (cur + " " + s).strip()
    if cur:
        out.append(cur)
    return [c for c in out if re.search(r"[а-яё]", c, re.I)]


# ---------------------------------------------------------------------------------------- модель
def loaded():
    return _model is not None


def have_model():
    return MODEL_PATH.is_file()


def _download(log):
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    part = MODEL_PATH.with_suffix(".part")
    log(f"⬇ Скачиваю модель Silero {MODEL_NAME} (около 60 МБ, один раз) в {MODEL_PATH.parent}…")
    try:
        import shutil
        req = urllib.request.Request(MODEL_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        os.replace(part, MODEL_PATH)
    except Exception as e:
        try:
            part.unlink()
        except OSError:
            pass
        raise SileroError(f"модель не скачалась ({e}); положи {MODEL_NAME}.pt в {MODEL_PATH.parent} вручную: "
                          f"{MODEL_URL}")
    log("✔ Модель Silero скачана")


def load(log=None):
    """Загрузить модель (один раз, повторные вызовы мгновенны). Можно звать заранее в фоне."""
    global _model
    log = log or (lambda m: None)
    if _model is not None:
        return _model
    with _load_lock:
        if _model is not None:
            return _model
        try:
            import torch
        except Exception as e:
            raise SileroError(f"не установлен torch: {e}")
        try:
            torch.set_num_threads(THREADS)
        except Exception:
            pass
        if not have_model():
            _download(log)
        try:
            m = torch.package.PackageImporter(str(MODEL_PATH)).load_pickle("tts_models", "model")
            m.to(torch.device("cpu"))
        except Exception as e:
            raise SileroError(f"модель {MODEL_PATH.name} не загрузилась: {e}")
        _model = m
        log(f"ℹ Silero {MODEL_NAME} загружен")
        return _model


def _rate_level(rate):
    """Скорость -10..10 -> уровень SSML prosody Silero (у него пять ступеней)."""
    r = max(-10, min(10, int(rate or 0)))
    return ("x-slow" if r <= -6 else "slow" if r <= -2 else "medium" if r <= 1 else "fast" if r <= 5 else "x-fast")


def synth(text, speaker=DEFAULT_VOICE, rate=0, log=None):
    """Текст -> (float32 моно, SAMPLE_RATE). Скорость — через SSML prosody; не вышло — без неё."""
    model = load(log)
    import torch
    if speaker not in dict(VOICES):
        speaker = DEFAULT_VOICE
    level = _rate_level(rate)
    parts = []
    for ch in _chunks(prepare(text)):
        audio = None
        with _lock, torch.no_grad():
            if level != "medium":
                try:
                    ssml = f'<speak><prosody rate="{level}">{html.escape(ch, quote=False)}</prosody></speak>'
                    audio = model.apply_tts(ssml_text=ssml, speaker=speaker, sample_rate=SAMPLE_RATE,
                                            put_accent=True, put_yo=True)
                except Exception:
                    audio = None
            if audio is None:
                audio = model.apply_tts(text=ch, speaker=speaker, sample_rate=SAMPLE_RATE,
                                        put_accent=True, put_yo=True)
        parts.append(audio.detach().cpu().numpy().astype(np.float32).reshape(-1))
        parts.append(np.zeros(int(SAMPLE_RATE * PAUSE), dtype=np.float32))
    if not parts:
        return np.zeros(0, dtype=np.float32), SAMPLE_RATE
    return np.concatenate(parts), SAMPLE_RATE
