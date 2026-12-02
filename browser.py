"""Мини-браузер на Chromium (Qt WebEngine) для поиска как у обычного пользователя: Google, Яндекс, Bing,
DuckDuckGo, Brave, Startpage.

Свой профиль с куки в %APPDATA%\\VoiceDetector\\browser: прошёл проверку один раз — дальше она запомнена.
Маленькое окно показывает, что ищется; при проверке («я не робот», капча, согласие на куки) окно выходит вперёд,
а помощник говорит пользователю пройти её. Окно и страница выгружаются после простоя (память).

Поиск вызывается из потока помощника: search() отправляет запрос в поток окна и ждёт результат.
"""
import json
import re
import threading
import urllib.parse

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineSettings,
                                     QWebEngineUrlRequestInfo, QWebEngineUrlRequestInterceptor)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout, QWidget

IDLE_UNLOAD_MS = 5 * 60 * 1000  # страница и процессы Chromium выгружаются после 5 мин без поиска
AUTOHIDE_MS = 20 * 1000         # окно поиска само прячется через 20 с (кроме проверки)
POLL_MS, POLL_TRIES = 500, 24   # выдача, которую дорисовывает скрипт, или автопроверка: ждём до 12 с

_COMMON_CAPTCHA = ("iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[src*='challenges.cloudflare'], "
                   "#captcha-form, form[action*='captcha']")

# поисковики: адрес выдачи, разбор (элемент результата, ссылка, заголовок, описание), быстрый ответ, проверка
ENGINES = {
    "google": dict(
        host=r"google\.", label="Google", home="https://www.google.com/",
        url="https://www.google.com/search?hl=ru&num=8&q={q}",
        item="#rso a:has(h3), #search a:has(h3)", link="", title="h3",
        box="div.MjjYud, div.g, div[data-hveid]", snippet=".VwiC3b, [data-sncf], .IsZvec",
        answer="#wob_wc, .IZ6rdc, .hgKElc, .Z0LcW, .dDoNo, #cwos, .LGOjhe, [data-tts='answers'], "
               "[data-attrid='wa:/description'], .kno-rdesc",
        captcha_url=r"/sorry/|consent\.google", captcha_text=r"unusual traffic|необычный трафик|не робот"),
    "yandex": dict(
        host=r"ya(ndex)?\.", label="Яндекс", home="https://ya.ru/",
        url="https://yandex.ru/search/?lr=0&text={q}",
        item="li.serp-item", link="a.OrganicTitle-Link, h2 a, a.Link", title="h2, .OrganicTitle-LinkText",
        box="", snippet=".OrganicTextContentSpan, .TextContainer, .Organic-ContentWrapper",
        answer=".Fact-Answer, .Fact, .WeatherForecast, .ConverterRates, .EntitySearch-Description",
        captcha_url=r"showcaptcha|checkcaptcha", captcha_text=r"Подтвердите, что запросы отправляли вы|не робот"),
    "bing": dict(
        host=r"bing\.com", label="Bing", home="https://www.bing.com/",
        url="https://www.bing.com/search?setlang=ru&q={q}",
        item="li.b_algo", link="h2 a", title="h2", box="", snippet=".b_caption p, p.b_lineclamp2, .b_algoSlug, p",
        answer=".b_focusTextLarge, .b_focusTextMedium, #wtr_cardContainer, .b_ans .b_paractl",
        captcha_url=r"/challenge",
        captcha_text=r"verify you are a human|подтвердите, что вы человек|решите испытание|solve the challenge"),
    "duckduckgo": dict(
        host=r"duckduckgo\.com", label="DuckDuckGo", home="https://duckduckgo.com/",
        url="https://html.duckduckgo.com/html/?kl=ru-ru&q={q}",
        item=".result", link="a.result__a", title="a.result__a", box="", snippet=".result__snippet",
        answer=".zci__body",
        captcha_url=r"anomaly", captcha_text=r"bots use DuckDuckGo|anomaly|select all squares"),
    "brave": dict(
        host=r"brave\.com", label="Brave Search", home="https://search.brave.com/",
        url="https://search.brave.com/search?q={q}",
        item="#results .snippet[data-type='web'], #results div[data-type='web']", link="a",
        title=".title, .search-snippet-title", box="", snippet=".snippet-description, .generic-snippet .content, "
                                                             ".description",
        answer=".infobox, #rh-weather, .answer",
        captcha_url=r"/captcha", captcha_text=r"captcha|not a robot|не робот"),
    "startpage": dict(
        host=r"startpage\.com", label="Startpage (выдача Google)", home="https://www.startpage.com/",
        url="https://www.startpage.com/do/search?language=russian&q={q}",
        item=".result, .w-gl__result", link="a.result-link, a.result-title, a.w-gl__result-title, a",
        title="h2, h3, .wgl-title", box="", snippet=".description, p.w-gl__description, p",
        answer=".sx-kp, .infobox",
        captcha_url=r"captcha", captcha_text=r"captcha|not a robot|не робот"),
}

EXTRACT_JS = r"""
((cfg) => {
  const out = {url: location.href, results: [], answer: "", blocked: ""};
  const body = (document.body && document.body.innerText) || "";
  if (new RegExp(cfg.captcha_url, "i").test(location.href) || document.querySelector(cfg.common)
      || new RegExp(cfg.captcha_text, "i").test(body.slice(0, 3000)))
    out.blocked = /consent/i.test(location.href) ? "consent" : "captcha";
  const seen = new Set();
  document.querySelectorAll(cfg.item).forEach(it => {
    const a = cfg.link ? it.querySelector(cfg.link) : (it.closest("a") || it.querySelector("a"));
    if (!a || !a.href || !/^https?:/.test(a.href) || seen.has(a.href)) return;
    if (/google\.[a-z.]+\/(search|url)\?/.test(a.href)) return;
    const t = (cfg.title && it.querySelector(cfg.title)) || a;
    const title = (t.innerText || "").trim();
    if (!title) return;
    seen.add(a.href);
    const box = (cfg.box && it.closest(cfg.box)) || it;
    const s = box.querySelector(cfg.snippet);
    let url = a.getAttribute("data-href") || a.href;
    if (/google\.[a-z.]+\/goto\?/.test(url)) {  // переход Google: настоящий адрес — в подписи «сайт › путь»
      const c = box.querySelector("cite");
      const shown = c ? c.innerText.split("\n")[0].replace(/\s*›\s*/g, "/").replace(/\s|\.\.\./g, "") : "";
      if (/^https?:\/\//.test(shown)) url = shown;
    }
    out.results.push({title: title.slice(0, 200), url: url,
                      snippet: s && s !== t ? s.innerText.trim().slice(0, 400) : ""});
  });
  const ans = cfg.answer ? [...document.querySelectorAll(cfg.answer)].map(e => e.innerText.trim()).filter(Boolean) : [];
  out.answer = [...new Set(ans)].join("\n").slice(0, 1000);
  out.text = out.results.length ? "" : (document.querySelector("main, #rso, #search, #results") || document.body
                                        || {innerText: ""}).innerText.slice(0, 2500);
  return JSON.stringify(out);  // объекты PySide6 из JavaScript не переносит, строку — да
})(%s)
"""


_RT = QWebEngineUrlRequestInfo.ResourceType
# фоновый поиск только текстом: оформление, медиа, шрифты, встроенные фреймы и счётчики не грузятся
_HEAVY = {_RT.ResourceTypeImage, _RT.ResourceTypeMedia, _RT.ResourceTypeFontResource, _RT.ResourceTypeFavicon,
          _RT.ResourceTypeObject, _RT.ResourceTypePluginResource, _RT.ResourceTypeStylesheet,
          _RT.ResourceTypeSubFrame, _RT.ResourceTypePing, _RT.ResourceTypeCspReport, _RT.ResourceTypePrefetch}
# реклама и счётчики (скрипты с этих адресов в фоновом поиске тоже не грузятся)
_ADS = re.compile(r"(^|\.)(doubleclick\.net|googlesyndication\.com|googleadservices\.com|google-analytics\.com|"
                  r"googletagmanager\.com|adservice\.google\.[a-z.]+|mc\.yandex\.(ru|com)|an\.yandex\.ru|"
                  r"yabs\.yandex\.ru|adfox\.ru|bat\.bing\.com|clarity\.ms|scorecardresearch\.com|"
                  r"criteo\.(com|net)|top-fwz1\.mail\.ru)$", re.I)

# мобильный режим страницы пользователя: сайты видят телефон и в JavaScript (navigator), а не только в заголовке
_MOBILE_JS = r"""
(() => { const ua = %s;
  const def = (o, k, v) => { try { Object.defineProperty(o, k, {get: () => v, configurable: true}); } catch (e) {} };
  def(Navigator.prototype, "userAgent", ua);
  def(Navigator.prototype, "appVersion", ua.replace(/^Mozilla\//, ""));
  def(Navigator.prototype, "platform", "Linux armv8l");
  def(Navigator.prototype, "maxTouchPoints", 5);
  if (navigator.userAgentData) { def(navigator.userAgentData, "mobile", true);
                                 def(navigator.userAgentData, "platform", "Android"); }
})();
"""


class _Filter(QWebEngineUrlRequestInterceptor):
    """Фильтр запросов одной страницы. text — только текст (фоновый поиск); mobile — представиться телефоном."""

    def __init__(self, parent, mobile_ua):
        super().__init__(parent)
        self.text = False
        self.mobile = False
        self.mobile_ua = mobile_ua.encode()

    def interceptRequest(self, info):
        if self.text and (info.resourceType() in _HEAVY or _ADS.search(info.requestUrl().host())):
            info.block(True)
            return
        if self.mobile:
            info.setHttpHeader(b"User-Agent", self.mobile_ua)
            info.setHttpHeader(b"Sec-CH-UA-Mobile", b"?1")
            info.setHttpHeader(b"Sec-CH-UA-Platform", b'"Android"')


class SearchBlocked(Exception):
    """Поисковик показал проверку: пройти её должен пользователь в окне мини-браузера."""


def _decode_link(u):
    """Ссылки-переходы поисковиков -> настоящий адрес (DuckDuckGo uddg=, Bing ck/a u=a1<base64>)."""
    try:
        p = urllib.parse.urlparse(u)
        qs = urllib.parse.parse_qs(p.query)
        if "duckduckgo.com" in p.netloc and "uddg" in qs:
            return qs["uddg"][0]
        if "bing.com" in p.netloc and p.path.startswith("/ck/") and qs.get("u", [""])[0].startswith("a1"):
            import base64
            s = qs["u"][0][2:]
            return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace")
    except Exception:
        pass
    return u


class _Page(QWebEnginePage):
    """Страница с поддержкой всплывающих окон: «Войти через Google/VK/Telegram» и ссылки target=_blank
    открываются в отдельном маленьком окне того же профиля (вход сохраняется), а не теряются."""

    def __init__(self, profile, parent, owner):
        super().__init__(profile, parent)
        self.owner = owner

    def createWindow(self, _type):
        return self.owner._popup()

    def acceptNavigationRequest(self, url, nav_type, is_main_frame):
        # щелчок по ссылке в фоновом поиске (он только текстом) — открыть её в обычной странице пользователя
        o = self.owner
        if (is_main_frame and nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked
                and self is o.spage and o._sfilter is not None and o._sfilter.text):
            QTimer.singleShot(0, lambda u=url.toString(): o._navigate(u))
            return False
        return super().acceptNavigationRequest(url, nav_type, is_main_frame)


class MiniBrowser(QObject):
    _go = Signal(str, str)      # (поисковик, адрес) — поиск помощника, в поток окна
    _nav = Signal(str)          # адрес — показать пользователю (по просьбе), в поток окна
    _show_req = Signal(str)
    notice = Signal(str)        # сообщение для журнала помощника и трея (проверка поисковика)

    def __init__(self, storage_dir):
        super().__init__()
        self.show_on_search = True
        prof = QWebEngineProfile("VoiceDetector", self)  # именованный профиль хранится на диске
        prof.setPersistentStoragePath(storage_dir)
        prof.setCachePath(storage_dir + "\\cache")
        # куки, вход на сайты, localStorage — на диске; переживают перезапуск программы и выгрузку окна
        prof.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
        prof.setHttpAcceptLanguage("ru-RU,ru;q=0.9,en;q=0.8")
        # стандартный агент выдаёт «QtWebEngine/x.y»: убираем, остаётся обычный Chrome той же версии
        prof.setHttpUserAgent(re.sub(r"\s*QtWebEngine/\S+", "", prof.httpUserAgent()))
        ver = re.search(r"Chrome/(\S+)", prof.httpUserAgent())
        self.mobile_ua = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/"
                          f"{ver.group(1) if ver else '120.0.0.0'} Mobile Safari/537.36")
        self.profile = prof
        self.text_search = True   # фоновый поиск только текстом (без картинок, видео, шрифтов, оформления, рекламы)
        self.mobile_sites = True  # страница пользователя (то, что он просит открыть) — мобильные версии сайтов
        self._sfilter = None
        self._ufilter = None
        self.win = None
        self.view = None
        self.spage = None   # страница поиска помощника (в окне — только когда показываем поиск или проверку)
        self.upage = None   # страница пользователя: то, что он попросил открыть, вход на сайты
        self._popups = []
        self._lock = threading.Lock()  # один поиск за раз
        self._done = threading.Event()
        self._box = {}
        self._waiting = False
        self._engine = "google"
        self._tries = 0
        self._busy_js = False  # разбор страницы уже идёт (не запускать второй параллельно)
        self._go.connect(self._load)
        self._nav.connect(self._navigate)
        self._show_req.connect(self.show_window)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.timeout.connect(self._idle_unload)
        self._hide = QTimer(self)
        self._hide.setSingleShot(True)
        self._hide.timeout.connect(self._autohide)

    # ---- окно (поток Qt)
    def _ensure(self):
        if self.view is not None:
            return
        w = QWidget(None, Qt.Window)
        w.setWindowTitle("VoiceDetector — мини-браузер")
        w.setAttribute(Qt.WA_ShowWithoutActivating)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        top = QHBoxLayout()
        b_back = QPushButton("←")
        b_back.setToolTip("Назад")
        b_back.setFixedWidth(32)
        b_back.clicked.connect(lambda: self.view and self.view.back())
        top.addWidget(b_back)
        self.addr = QLineEdit()
        self.addr.setPlaceholderText("Адрес или поиск в Google")
        self.addr.returnPressed.connect(lambda: self._navigate(self._typed_url(self.addr.text())))
        top.addWidget(self.addr, 1)
        b_max = QPushButton("Развернуть")
        b_max.clicked.connect(lambda: w.showNormal() if w.isMaximized() else w.showMaximized())
        top.addWidget(b_max)
        b_hide = QPushButton("Скрыть")
        b_hide.clicked.connect(w.hide)
        top.addWidget(b_hide)
        b_close = QPushButton("Выгрузить")
        b_close.setToolTip("Закрыть страницы и освободить память (вход на сайты и куки сохраняются)")
        b_close.clicked.connect(self.unload)
        top.addWidget(b_close)
        lay.addLayout(top)
        self.view = QWebEngineView(w)
        self.spage = _Page(self.profile, w, self)
        self._sfilter = _Filter(self.spage, self.mobile_ua)
        self.spage.setUrlRequestInterceptor(self._sfilter)
        self.spage.settings().setAttribute(QWebEngineSettings.WebAttribute.PluginsEnabled, False)
        self.spage.loadFinished.connect(self._finished)
        self.view.setPage(self.spage)
        self.view.urlChanged.connect(lambda u: self.addr.setText(u.toString()))
        lay.addWidget(self.view, 1)
        scr = QApplication.primaryScreen().availableGeometry()
        w.resize(760, 560)
        w.move(scr.right() - 780, scr.bottom() - 600)
        self.win = w

    @staticmethod
    def _typed_url(text):
        t = text.strip()
        if re.match(r"^https?://", t):
            return t
        if re.match(r"^[\w.-]+\.[a-zа-я]{2,}(/\S*)?$", t, re.I):
            return "https://" + t
        return "https://www.google.com/search?q=" + urllib.parse.quote_plus(t)

    def _user_page(self):
        if self.upage is None:
            self.upage = _Page(self.profile, self.win, self)
            self._ufilter = _Filter(self.upage, self.mobile_ua)
            self.upage.setUrlRequestInterceptor(self._ufilter)
            self._apply_mobile(reload=False)
        return self.upage

    def _set_text_mode(self, on):
        """Фоновый поиск только текстом или целиком (целиком — когда проверку проходит человек)."""
        if self.spage is None:
            return
        self._sfilter.text = on
        st = self.spage.settings()
        st.setAttribute(QWebEngineSettings.WebAttribute.AutoLoadImages, not on)
        st.setAttribute(QWebEngineSettings.WebAttribute.AutoLoadIconsForPage, not on)

    def _apply_mobile(self, reload=True):
        if self.upage is None:
            return
        on = self.mobile_sites
        self._ufilter.mobile = on
        sc = self.upage.scripts()
        for s in sc.find("vd-mobile"):
            sc.remove(s)
        if on:
            s = QWebEngineScript()
            s.setName("vd-mobile")
            s.setSourceCode(_MOBILE_JS % json.dumps(self.mobile_ua))
            s.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            s.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            s.setRunsOnSubFrames(True)
            sc.insert(s)
        if reload and not self.upage.url().isEmpty():
            self.upage.triggerAction(QWebEnginePage.WebAction.ReloadAndBypassCache)

    def set_mobile(self, on):
        """Мобильные или настольные версии сайтов на странице пользователя (поток окна)."""
        self.mobile_sites = bool(on)
        self._apply_mobile()

    def _popup(self):
        """Всплывающее окно (вход через другой сайт): маленькое отдельное окно с тем же профилем."""
        pw = QWebEngineView()
        pw.setAttribute(Qt.WA_DeleteOnClose)
        page = _Page(self.profile, pw, self)
        page.windowCloseRequested.connect(pw.close)  # окно входа закрывается само после входа
        pw.setPage(page)
        pw.resize(520, 640)
        pw.setWindowTitle("Вход — мини-браузер")
        pw.show()
        self._popups = [p for p in self._popups if p.isVisible()] + [pw]
        return page

    def _showing_user(self):
        return self.view is not None and self.upage is not None and self.view.page() is self.upage

    def show_window(self, engine="", activate=True):
        """Показать окно: пройти проверку, войти в аккаунт, посмотреть сайты. engine — открыть его главную."""
        self._ensure()
        if engine in ENGINES:
            if self.upage is None:
                self._user_page().load(QUrl(ENGINES[engine]["home"]))
            self.view.setPage(self.upage)
        self._present(activate)

    def _present(self, activate):
        self.win.show()
        if activate:
            self.win.raise_()
            self.win.activateWindow()
        self._hide.stop()
        self._idle.start(IDLE_UNLOAD_MS)

    def _navigate(self, url):
        """Открыть адрес пользователю: окно видно всегда (это просьба пользователя, галочка тут ни при чём)."""
        self._ensure()
        self.view.setPage(self._user_page())
        self.upage.load(QUrl(url))
        self._present(True)

    def _autohide(self):
        if self.win is not None and not self._showing_user():  # своё пользователь закроет сам
            self.win.hide()

    def _idle_unload(self):
        if self.win is not None and self.win.isVisible():  # окно открыто — человек смотрит, не выгружаем
            self._idle.start(IDLE_UNLOAD_MS)
            return
        self.unload()

    def unload(self):
        """Выгрузить страницы и окно: процессы Chromium завершаются, профиль с куки и входом остаётся."""
        self._idle.stop()
        self._hide.stop()
        if self._waiting:  # идёт поиск — не мешаем
            self._idle.start(60_000)
            return
        for p in self._popups:
            p.close()
        self._popups = []
        if self.win is not None:
            self.win.hide()
            self.view.setPage(None)
            self.win.deleteLater()  # вместе со страницами (их родитель — окно)
        self.win = self.view = self.spage = self.upage = None
        self._sfilter = self._ufilter = None

    def _load(self, engine, url):
        self._ensure()
        self._engine, self._tries, self._busy_js = engine, 0, False
        if not self._showing_user() or not self.win.isVisible():
            self.view.setPage(self.spage)  # пользователь что-то смотрит — поиск идёт в фоне, не перебивая
            if self.show_on_search:
                self.win.show()  # без перехвата фокуса: видно, что ищется
        self._hide.stop()
        self._idle.start(IDLE_UNLOAD_MS)
        self._set_text_mode(self.text_search)
        self.spage.load(QUrl(url))
        # тяжёлые страницы (Яндекс) долго «догружаются» рекламой и счётчиками: выдачу читаем, не дожидаясь конца
        QTimer.singleShot(3500, self._extract)

    def _finished(self, ok):
        if not self._waiting:
            return
        if not ok and self.spage is not None and not re.search(
                r"^https?://([^/]*\.)?" + ENGINES[self._engine]["host"], self.spage.url().toString()):
            # сайт не открылся (заблокирован, нет сети) — сразу отдать ошибку, не ждать 25 с
            self._box = {"error": f"{ENGINES[self._engine]['label']} не открывается (сайт недоступен)"}
            self._waiting = False
            self._done.set()
            return
        QTimer.singleShot(300, self._extract)

    def _extract(self):
        if not self._waiting or self.spage is None or self._busy_js:
            return
        self._busy_js = True
        cfg = dict(ENGINES[self._engine], common=_COMMON_CAPTCHA)
        js = "try {" + (EXTRACT_JS % json.dumps(cfg)).strip() + "} catch (e) { '' }"  # ошибка разбора — пусто
        self.spage.runJavaScript(js, 0, self._parsed)

    def _parsed(self, res):
        self._busy_js = False
        if not self._waiting:
            return
        try:
            res = json.loads(res) if isinstance(res, str) and res else {}
        except ValueError:
            res = {}
        # пока грузится новая страница, в окне ещё старая (другой поисковик): её не читаем
        stale = not re.search(r"^https?://([^/]*\.)?" + ENGINES[self._engine]["host"], res.get("url", ""))
        if stale:
            res = {}
        # автоматическая проверка без участия человека (Startpage «Verifying your request…») — ждём
        auto = re.search(r"Verifying your request|Checking your browser|Проверка браузера", res.get("text", ""))
        if (stale or auto or not res.get("blocked") and not res.get("results")) and self._tries < POLL_TRIES:
            self._tries += 1  # выдачу дорисовывает скрипт — подождать
            QTimer.singleShot(POLL_MS, self._extract)
            return
        if res.get("blocked") and self.view is not None:
            if self._sfilter is not None and self._sfilter.text:
                self._set_text_mode(False)  # капче нужны картинки и фреймы: показать её целиком
                self.spage.triggerAction(QWebEnginePage.WebAction.Reload)
            self.view.setPage(self.spage)  # проверку проходит пользователь — показать именно её
            self._present(True)
            what = "согласие на куки" if res["blocked"] == "consent" else "проверку «я не робот»"
            self.notice.emit(f"🔒 {ENGINES[self._engine]['label']} просит {what}: пройди её в окне "
                             f"мини-браузера и повтори вопрос")
        elif self.show_on_search and self.win is not None and not self._showing_user():
            self._hide.start(AUTOHIDE_MS)
        self._box = res
        self._waiting = False
        self._done.set()

    # ---- из потока помощника
    def search(self, query, engine="google", timeout=25):
        """([{title, url, snippet}], быстрый ответ, текст страницы если разбор не нашёл результатов).
        SearchBlocked — нужна проверка; TimeoutError — не загрузилось."""
        if threading.current_thread() is threading.main_thread():
            raise RuntimeError("search() нельзя вызывать из потока окна")
        engine = engine if engine in ENGINES else "google"
        with self._lock:
            self._done.clear()
            self._box = {}
            self._waiting = True
            self._go.emit(engine, ENGINES[engine]["url"].format(q=urllib.parse.quote_plus(query)))
            if not self._done.wait(timeout):
                self._waiting = False
                raise TimeoutError(f"{ENGINES[engine]['label']} не ответил за {timeout} с")
            res = self._box
        if res.get("blocked"):
            raise SearchBlocked(res["blocked"])
        if res.get("error"):
            raise RuntimeError(res["error"])
        results = [dict(r, url=_decode_link(r.get("url", ""))) for r in res.get("results") or []]
        return results[:8], (res.get("answer") or "").strip(), (res.get("text") or "").strip()

    def open(self, engine=""):
        """Показать окно из любого потока."""
        self._show_req.emit(engine)

    def navigate(self, url):
        """Открыть адрес в окне мини-браузера из любого потока (просьба пользователя)."""
        self._nav.emit(url)


# сайты для «найди на …»: названия (как скажут голосом) -> главная и адрес поиска
SITES = {
    "youtube": (("youtube", "ютуб", "ютюб", "ютьюб", "ютубе"), "https://www.youtube.com/",
                "https://www.youtube.com/results?search_query={q}"),
    "wikipedia": (("википедия", "википедии", "wikipedia", "вики"), "https://ru.wikipedia.org/",
                  "https://ru.wikipedia.org/w/index.php?search={q}"),
    "google": (("google", "гугл", "гугле"), "https://www.google.com/", "https://www.google.com/search?q={q}"),
    "yandex": (("яндекс", "yandex"), "https://ya.ru/", "https://yandex.ru/search/?text={q}"),
    "google_maps": (("google maps", "гугл карты", "карты", "карта", "maps"), "https://www.google.com/maps",
                    "https://www.google.com/maps/search/{qp}"),
    "yandex_maps": (("яндекс карты", "яндекс карта"), "https://yandex.ru/maps/", "https://yandex.ru/maps/?text={q}"),
    "translate": (("переводчик", "google translate", "гугл переводчик", "translate"),
                  "https://translate.google.com/", "https://translate.google.com/?sl=auto&tl=ru&text={q}"),
    "github": (("github", "гитхаб"), "https://github.com/", "https://github.com/search?q={q}"),
    "stackoverflow": (("stackoverflow", "стаковерфлоу", "стек оверфлоу"), "https://stackoverflow.com/",
                      "https://stackoverflow.com/search?q={q}"),
    "habr": (("хабр", "habr"), "https://habr.com/ru/", "https://habr.com/ru/search/?q={q}"),
    "reddit": (("reddit", "реддит"), "https://www.reddit.com/", "https://www.reddit.com/search/?q={q}"),
    "twitch": (("twitch", "твич"), "https://www.twitch.tv/", "https://www.twitch.tv/search?term={q}"),
    "ozon": (("ozon", "озон"), "https://www.ozon.ru/", "https://www.ozon.ru/search/?text={q}"),
    "wildberries": (("wildberries", "вайлдберриз", "вб", "валдберис"), "https://www.wildberries.ru/",
                    "https://www.wildberries.ru/catalog/0/search.aspx?search={q}"),
    "avito": (("авито", "avito"), "https://www.avito.ru/", "https://www.avito.ru/rossiya?q={q}"),
    "rozetka": (("розетка", "rozetka"), "https://rozetka.com.ua/", "https://rozetka.com.ua/search/?text={q}"),
    "olx": (("olx", "олх", "олкс"), "https://www.olx.ua/", "https://www.olx.ua/list/q-{qd}/"),
    "amazon": (("amazon", "амазон"), "https://www.amazon.com/", "https://www.amazon.com/s?k={q}"),
    "aliexpress": (("aliexpress", "алиэкспресс", "али"), "https://aliexpress.ru/",
                   "https://aliexpress.ru/wholesale?SearchText={q}"),
    "kinopoisk": (("кинопоиск", "kinopoisk"), "https://www.kinopoisk.ru/",
                  "https://www.kinopoisk.ru/index.php?kp_query={q}"),
    "spotify": (("spotify", "спотифай"), "https://open.spotify.com/", "https://open.spotify.com/search/{qp}"),
}


def site_url(target, query=""):
    """Адрес для «открой target» / «найди query на target». None — сайт не известен и не похож на адрес."""
    t = (target or "").strip().lower().replace("ё", "е")
    q = (query or "").strip()
    if re.match(r"^https?://", t):
        return target.strip()
    if re.match(r"^[\w.-]+\.[a-zа-я]{2,}(/\S*)?$", t):
        return "https://" + t
    best = None
    for key, (names, home, search) in SITES.items():
        for n in names:  # самое длинное совпадение: «яндекс карты» важнее «яндекс»
            if (t == n or re.search(r"(^|\s)" + re.escape(n) + r"($|\s)", t)) and (not best or len(n) > best[0]):
                best = (len(n), home, search)
    if not best:
        return None
    _, home, search = best
    if not q:
        return home
    return search.format(q=urllib.parse.quote_plus(q), qp=urllib.parse.quote(q),
                         qd=urllib.parse.quote(q.replace(" ", "-")))
