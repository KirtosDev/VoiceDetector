"""Интернет помощника через браузер Obscura (tools/obscura/win-x64, stealth, с JavaScript), как в llm-panel:
- obscura_search / obscura_fetch: одноразовый запуск `obscura fetch` для net_search и net_read (как плагин voiceos);
- BROWSER: MCP-сервер `obscura mcp --stealth` с инструментами obscura_browser_* (как у агентов панели в режиме «чат»);
- SITES / site_url: адреса сайтов по названию для «открой ютуб», «найди на озоне».
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse

OBSCURA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "obscura")
OBSCURA_EXE = os.path.join(OBSCURA_DIR, "win-x64", "obscura.exe")
# те же настройки, что у встроенного сервера obscura в llm-panel (plugins/mcp/plugin.py: _builtin_servers)
OBSCURA_ENV = {"OBSCURA_ALLOW_PRIVATE_NETWORK": "1"}
CREATE_NO_WINDOW = 0x08000000

# инструменты браузера для модели: раздел «основное» llm-panel (plugins/mcp/sections/obscura.json, agent/common.py CHAT_TOOLS)
BROWSER_BASIC = ("navigate", "snapshot", "markdown", "links", "click", "fill", "type", "press_key", "back", "forward",
                 "reload", "scroll", "search", "wait_for_text", "close")
PREFIX = "obscura_"           # имя для модели: obscura_browser_navigate (сервер obscura + имя его инструмента)
MAX_DESCRIPTION = 600         # как max_description в sections/obscura.json
CALL_TIMEOUT = 180            # как timeout_sec встроенного сервера панели
IDLE_SEC = 300                # браузер без вызовов дольше 5 минут закрывается (следующий вызов поднимет новый)


def obscura_exe():
    """Путь к obscura.exe или None, если папку tools/obscura не положили."""
    return OBSCURA_EXE if os.path.isfile(OBSCURA_EXE) else None


def _env():
    return dict(os.environ, **OBSCURA_ENV)


# ---------------------------------------------------------------- одноразовые запросы (net_search, net_read)
def obscura_fetch(url, dump="text", js=None, timeout=40):
    """Открыть страницу в Obscura и вернуть текст: --dump (text, markdown, links, html) или результат JS-выражения js."""
    exe = obscura_exe()
    if not exe:
        raise RuntimeError("Obscura browser is not installed (tools/obscura)")
    url = str(url or "").strip()
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        raise ValueError("only http and https are allowed")
    argv = [exe, "fetch", url, "--stealth", "--quiet", "--timeout", str(int(timeout))]
    argv += ["--eval", js] if js else ["--dump", dump]
    r = subprocess.run(argv, capture_output=True, timeout=timeout + 20, env=_env(), creationflags=CREATE_NO_WINDOW)
    out = r.stdout.decode("utf-8", errors="replace").strip()
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError("obscura: " + (err[-1] if err else "exit code %d" % r.returncode))
    return out


_DDG_JS = ("JSON.stringify([...document.querySelectorAll('.result')].map(r => {const a = r.querySelector('.result__a'); "
           "const s = r.querySelector('.result__snippet'); return a ? {t: a.textContent, u: a.href, s: s ? s.textContent : ''} : null})"
           ".filter(Boolean))")


def obscura_search(query, count=5, lang="ru"):
    """Поиск DuckDuckGo через Obscura: [(заголовок, адрес, отрывок)]. Переадресации duckduckgo.com/l/?uddg= раскрыты,
    реклама (y.js) пропущена."""
    kl = {"ru": "ru-ru", "en": "us-en"}.get(str(lang or ""), "wt-wt")
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": str(query or ""), "kl": kl})
    items = json.loads(obscura_fetch(url, js=_DDG_JS) or "[]")
    out = []
    for it in items:
        u = str(it.get("u") or "")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)
        if "uddg" in q:
            u = q["uddg"][0]
        if "duckduckgo.com/y.js" in u:
            continue
        out.append((" ".join(str(it.get("t") or "").split()), u, " ".join(str(it.get("s") or "").split())))
        if len(out) >= max(1, int(count)):
            break
    return out


# ---------------------------------------------------------------- браузер для модели (MCP по stdio)
def _squeeze(text):
    """Markdown и снимки страниц полны пустых строк и табуляций: модели с контекстом 8K они только мешают."""
    lines = [ln.strip() for ln in str(text).splitlines()]
    out, blank = [], False
    for ln in lines:
        if ln:
            out.append(ln)
            blank = False
        elif not blank and out:
            out.append("")
            blank = True
    return "\n".join(out).strip()


class ObscuraBrowser:
    """Один процесс `obscura mcp --stealth` на программу: страница, вкладки и куки живут между вопросами
    («открой первую ссылку» после поиска). Поднимается при первом вызове, закрывается после IDLE_SEC простоя,
    при выключении помощника и при выходе. on_spawn(proc) — привязать процесс к заданию Windows."""

    def __init__(self):
        self.proc = None
        self.on_spawn = None
        self._lock = threading.RLock()      # запуск, остановка, запись в stdin
        self._pending = {}                  # id запроса -> [Event, ответ, процесс]
        self._next_id = 0
        self._tools = None                  # описания для модели (кэш на всё время работы программы)
        self._used = 0.0
        threading.Thread(target=self._reaper, daemon=True).start()

    # -- процесс
    def _start(self):
        exe = obscura_exe()
        if not exe:
            raise RuntimeError("Obscura browser is not installed (tools/obscura)")
        self.proc = subprocess.Popen([exe, "mcp", "--stealth"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=_env(), creationflags=CREATE_NO_WINDOW)
        if self.on_spawn:
            self.on_spawn(self.proc)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "VoiceDetector", "version": "1"}}, 30)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self, proc):
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            slot = self._pending.get(msg.get("id")) if isinstance(msg, dict) else None
            if slot:
                slot[1] = msg
                slot[0].set()
        for slot in list(self._pending.values()):  # процесс умер: разбудить тех, кто ждёт именно его
            if slot[2] is proc:
                slot[0].set()

    def _send(self, obj):
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _rpc(self, method, params, timeout):
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            slot = [threading.Event(), None, self.proc]
            self._pending[rid] = slot
            try:
                self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            except OSError:
                self._pending.pop(rid, None)
                self.stop()
                raise RuntimeError("browser process is not running")
        try:
            if not slot[0].wait(timeout):
                self.stop()  # повисший браузер не держим: следующий вызов поднимет новый
                raise RuntimeError(f"browser did not answer in {timeout} s")
        finally:
            self._pending.pop(rid, None)
        msg = slot[1]
        if msg is None:
            raise RuntimeError("browser process exited")
        if "error" in msg:
            raise RuntimeError(str((msg["error"] or {}).get("message") or msg["error"]))
        return msg.get("result") or {}

    def _ensure(self):
        with self._lock:
            if self.proc is None or self.proc.poll() is not None:
                self.proc = None
                self._start()
        self._used = time.time()

    def stop(self):
        with self._lock:
            p, self.proc = self.proc, None
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass

    def _reaper(self):
        while True:
            time.sleep(30)
            if self.proc is not None and time.time() - self._used > IDLE_SEC and not self._pending:
                self.stop()

    # -- инструменты
    def tools(self):
        """Описания obscura_browser_* в формате OpenAI function (раздел «основное» панели). Нет Obscura: []."""
        if self._tools is None:
            if not obscura_exe():
                return []
            self._ensure()
            listed = self._rpc("tools/list", {}, 30).get("tools") or []
            out = []
            for t in listed:
                name = str(t.get("name") or "")
                if name.startswith("browser_") and name[8:] in BROWSER_BASIC:
                    schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                    out.append({"type": "function", "function": {
                        "name": PREFIX + name, "description": str(t.get("description") or "")[:MAX_DESCRIPTION],
                        "parameters": schema}})
            self._tools = out
        return self._tools

    def call(self, name, args):
        """Вызов obscura_browser_*: текст результата (пустые строки сжаты). Ошибка сервера -> RuntimeError."""
        self._ensure()
        res = self._rpc("tools/call", {"name": name[len(PREFIX):] if name.startswith(PREFIX) else name,
                                       "arguments": args or {}}, CALL_TIMEOUT)
        self._used = time.time()
        text = "\n".join(str(c.get("text") or "") for c in (res.get("content") or []) if c.get("type") == "text")
        text = _squeeze(text)
        if res.get("isError"):
            raise RuntimeError(text or "browser error")
        return text or "(done)"


BROWSER = ObscuraBrowser()


# ---------------------------------------------------------------- сайты по названию (для browser_open)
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
