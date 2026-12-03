---
name: vd-browser
description: Мини-браузер browser.py (Qt WebEngine, Chromium) в VoiceDetector - поисковики, профиль и куки, окно и автоскрытие, проверка "я не робот", выгрузка, открытие сайтов голосом, мобильная версия, текстовый фоновый поиск. Читать при любых правках browser.py или вопросах про поиск и открытие сайтов в окне.
---

# vd-browser: мини-браузер (browser.py)

Соседние скилы: vd-architecture (корень, общая схема), vd-ui-tray (вкладка «Помощник», трей, где живут настройки браузера), vd-assistant-core (цикл ответа), vd-tools (инструменты помощника, остальное про них там), vd-stt, vd-tts, vd-hotkeys.

## Назначение
Встроенный мини-браузер на Chromium (пакет `PySide6-WebEngine`). Делает две вещи:
1. Поиск в интернете для помощника «как у обычного пользователя»: свой профиль с куки, регион, пройденные проверки запоминаются.
2. Показ пользователю сайтов по просьбе голосом (окно с адресной строкой).

Нет пакета: `import browser` в app.py падает, `BR is None`, мини-браузера нет. Тогда поле «Поиск» остаётся только с «Bing без окна», «Показывать окно», «Открыть браузер», «Фоновый поиск только текстом» и «Открытые сайты» недоступны (disabled), `AS.BROWSER` не задан (app.py).

## Файлы и ключевые места
- `browser.py` константы: `IDLE_UNLOAD_MS` 5 мин, `AUTOHIDE_MS` 20 с, `POLL_MS` 500 / `POLL_TRIES` 24 (ждём выдачу или автопроверку до 12 с).
- `browser.py` `ENGINES`: описание поисковиков (host, label, home, url, селекторы item/link/title/box/snippet/answer, captcha_url, captcha_text).
- `browser.py` `EXTRACT_JS`: скрипт разбора выдачи, возвращает JSON-строку (объекты из JS PySide6 не переносит).
- `browser.py` `_HEAVY` (типы ресурсов) и `_ADS` (реклама и счётчики), для режима «только текст».
- `browser.py` `_MOBILE_JS`: подмена `navigator` для мобильного режима.
- `browser.py` `_Filter(QWebEngineUrlRequestInterceptor)`: флаги `text` и `mobile`.
- `browser.py` `SearchBlocked`: поисковик показал проверку.
- `browser.py` `_decode_link`: ссылки-переходы -> настоящий адрес (DuckDuckGo `uddg=`, Bing `/ck/` с `u=a1<base64>`).
- `browser.py` `_Page(QWebEnginePage)`: `createWindow` (всплывающие окна), `acceptNavigationRequest` (щелчок в фоновом поиске).
- `browser.py` `MiniBrowser(QObject)`: сигналы `_go`, `_nav`, `_show_req`, `notice`; окно `_ensure` (244), `_user_page` (296), `_set_text_mode` (304), `_apply_mobile` (313), `set_mobile` (332), `_popup` (337), `show_window` (353), `_present` (362), `_navigate` (370), `_autohide` (377), `_idle_unload` (381), `unload` (387), `_load` (404), `_finished` (418), `_extract` (430), `_parsed` (438), `search` (472), `open` (494), `navigate` (498).
- `browser.py` `SITES` и `browser.py` `site_url(target, query)`.
- Связка: app.py (импорт `BR`), app.py (создание), app.py (обработчики галочек), app.py и 1742 (выгрузка); assistant.py.

## Два потока и две страницы
- Qt-поток окна: всё, что трогает окно и страницы. Поток помощника: `search()` кладёт запрос сигналом `_go` в поток окна и ждёт `threading.Event` (таймаут 25 с). Из потока окна `search()` вызывать нельзя (`RuntimeError`, browser.py). Один поиск за раз (`_lock`).
- `open(engine)` и `navigate(url)` безопасны из любого потока (через сигналы `_show_req`, `_nav`).
- Две страницы в одном окне и одном профиле:
  - `spage`: страница поиска помощника (фильтр `_sfilter`, плагины выключены).
  - `upage`: страница пользователя, то, что он просил открыть, вход на сайты (фильтр `_ufilter`). Создаётся лениво в `_user_page`.
- Пока пользователь смотрит свою страницу и окно видно, поиск помощника идёт в фоне на `spage` и не уводит со страницы (browser.py). В этом случае окно не прячется и не выгружается.

## Профиль и куки
- Каталог: `%APPDATA%\VoiceDetector\browser` (`SETTINGS_DIR` + `browser`, app.py); кэш в подкаталоге `cache`.
- Именованный профиль `VoiceDetector`, `ForcePersistentCookies`: куки, вход на сайты, localStorage на диске, переживают выгрузку окна и перезапуск программы. Пройденная проверка «я не робот» запоминается.
- Пароли браузер не хранит. Если сайт разлогинил сам, войти заново.
- Accept-Language `ru-RU,ru;q=0.9,en;q=0.8`. Из user agent вырезается `QtWebEngine/x.y`, остаётся обычный Chrome той же версии.
- Google иногда не пускает войти в аккаунт из встроенных браузеров («браузер может быть небезопасным»), остальные сайты работают как обычно.

## Поисковики
Ключи `settings.json["search"]` (в UI «Поиск»): `google` (по умолчанию), `yandex`, `bing`, `duckduckgo`, `brave`, `startpage`, плюс `bing_http`.
- Подписи: Google, Яндекс, Bing, DuckDuckGo, Brave Search, «Startpage (выдача Google)». В списке UI они идут как «<подпись> - мини-браузер».
- URL выдач: Google `google.com/search?hl=ru&num=8`, Яндекс `yandex.ru/search/?lr=0`, Bing `bing.com/search?setlang=ru`, DuckDuckGo `html.duckduckgo.com/html/?kl=ru-ru`, Brave `search.brave.com/search`, Startpage `startpage.com/do/search?language=russian`.
- `bing_http` («Bing без окна (быстро, без браузера)», `assistant.py`): браузер не используется, поиск `_search_http` (Bing, при пустой выдаче DuckDuckGo). Если мини-браузера нет (`BR is None`), в UI выбран `bing_http`.
- Разбор выдачи `search()` возвращает `(results[:8], quick_answer, page_text)`; `results` это `{title, url, snippet}`, ссылки прогоняются через `_decode_link`. Google: ссылки `goto?` заменяются адресом из подписи `cite`. Быстрый ответ: блоки `answer` (погода, факты, конвертер и т.п.). `text` заполняется только если результатов нет (до 2500 символов).
- Поиск начинается с `_load`: страница грузится, через 3.5 с выдача читается, не дожидаясь конца загрузки (тяжёлые страницы Яндекса догружают рекламу и счётчики). Потом `_finished` +300 мс. Если выдача пуста или грузится «чужая» страница, опрос каждые 500 мс до 24 раз. Автопроверка без человека («Verifying your request», «Checking your browser», «Проверка браузера», Startpage) просто ожидается.

## Окно
- Создаётся в `_ensure`: `QWidget` с `Qt.Window`, `WA_ShowWithoutActivating`, размер 760x560, справа внизу экрана. Заголовок «VoiceDetector - мини-браузер».
- Адресная строка: URL или поиск в Google (`_typed_url`: `http(s)://`, текст вида `домен.зона` -> `https://`, остальное -> Google).
- Кнопки: «←» (назад), «Развернуть» (развернуть/вернуть), «Скрыть», «Выгрузить» (`unload`: закрыть страницы и освободить память, вход и куки сохраняются).
- «Показывать окно» (`browser_show`): во время поиска маленькое окно показывается без перехвата фокуса, видно, что ищется. Автоскрытие через 20 с после окончания поиска (`_hide`, `AUTOHIDE_MS`), кроме случая, когда на экране страница пользователя или проверка.
- «Открыть браузер» (app.py): `open(search)` показывает главную текущего поисковика на странице пользователя. Нужно для проверки заранее или входа в аккаунт.
- Окно открывается всегда по просьбе голосом (`_navigate`), даже если «Показывать окно» снята. Пока окно открыто, оно не прячется и не выгружается, поиск помощника идёт в фоне.

## Проверка «я не робот» и согласие на куки
- Признаки (в `EXTRACT_JS`): `captcha_url` адреса, `captcha_text` в первых 3000 символах текста, общий набор селекторов `_COMMON_CAPTCHA` (recaptcha, hcaptcha, cloudflare, `#captcha-form`, `form[action*='captcha']`). Если адрес содержит `consent`, тип `consent`, иначе `captcha`.
- Реакция в `_parsed`: если фоновая страница была в режиме «только текст», он выключается и страница перезагружается целиком (капче нужны картинки и фреймы), окно выходит вперёд (`_present(True)`, `raise_`, `activateWindow`), сигнал `notice` с текстом «🔒 <Поисковик> просит согласие на куки / проверку «я не робот»: пройди её в окне мини-браузера и повтори вопрос». app.py отправляет его в журнал помощника и в уведомление трея (`QSystemTrayIcon.Warning`, 8 с).
- `search()` бросает `SearchBlocked`. `t_net_search` (assistant.py) ловит его, добавляет в ответ NOTE для модели («одной короткой фразой скажи пользователю пройти проверку в окне и спросить снова») и выдаёт результаты из Bing (`_search_http`). То есть ответ на этот вопрос даёт Bing, помощник просит пройти проверку.
- Пройденная проверка запоминается в профиле.

## Запасной Bing
`t_net_search` уходит на Bing (`_search_http`), если: поисковик показал проверку; выдача, быстрый ответ и текст пусты («NOTE: <метка> returned nothing»); любая другая ошибка (таймаут 25 с, `RuntimeError`).
- Сайт недоступен (заблокирован провайдером, нет сети): в `_finished` при `ok=False` и адресе не на хосте поисковика сразу отдаётся ошибка «<метка> не открывается (сайт недоступен)», без ожидания 25 с. Это даёт запасной Bing сразу.

## Выгрузка
- `_idle` (5 мин без поиска): `_idle_unload`. Окно открыто (виден человеку) - таймер перезапускается, не выгружаем.
- Идёт поиск (`_waiting`) - `unload` откладывается на 60 с.
- `unload`: закрывает всплывающие окна, прячет окно, `view.setPage(None)`, `deleteLater`, обнуляет `win`, `view`, `spage`, `upage`, фильтры. Процессы Chromium завершаются, профиль на диске остаётся.
- Выгрузка при выключении помощника: app.py (`_as_enabled(False)` после `asst.shutdown()`) и при выходе из программы: app.py.

## Открытие сайтов голосом
Вызывается инструментом `browser_open` (assistant.py, обработчик `t_browser_open` 604). Параметры: `site` (или `url`), `query`, `regular_browser`.
- Примеры: «найди на ютубе котиков», «открой хабр», «открой википедию про …», «открой сайт такой-то».
- `site_url(target, query)` (browser.py): готовый `http(s)://` адрес и текст вида `домен.зона` возвращаются как есть; иначе поиск по именам из `SITES` (самое длинное совпадение: «яндекс карты» важнее «яндекс»; `ё` -> `е`); без `query` главная, с `query` адрес поиска; неизвестное -> `None`.
- Сайты с поиском сразу на сайте (`SITES`): YouTube, Википедия, Google, Яндекс, Google Карты, Яндекс Карты, переводчик (Google Translate), GitHub, Stack Overflow, Хабр, Reddit, Twitch, Ozon, Wildberries, Avito, Rozetka, OLX, Amazon, AliExpress, Кинопоиск, Spotify. Шаблоны поддерживают `{q}` (quote_plus), `{qp}` (quote), `{qd}` (пробелы -> дефис, для OLX).
- Незнакомый сайт (`site_url` вернул `None`): `t_browser_open` сначала ищет его через `BROWSER.search("<название> официальный сайт")` в выбранном поисковике, берёт первый результат. Если при этом был `query`, искать на незнакомом сайте не умеет: открывается поиск Google с `site:<хост>` (как «opened a Google search limited to that site»). Если не нашёл вовсе: поиск Google по тексту.
- «в хроме», «в обычном браузере» (`regular_browser=true`, когда пользователь назвал Chrome, Edge, Firefox, Opera или «обычный браузер»): `_open(url)` открывает в браузере Windows. Остальное идёт в окно мини-браузера (`BROWSER.navigate(url)`). Инструменты `open_url` и `browser_search` (поиск Google в обычном браузере) описаны в vd-tools.
- Нет мини-браузера (`BROWSER is None`): сайт открывается в браузере по умолчанию.
- Окно по таким просьбам открывается всегда.

## Вход на сайты и всплывающие окна
- Окна «Войти через Google/VK/Telegram» и ссылки `target=_blank` обрабатывает `_Page.createWindow` -> `_popup`: маленькое отдельное окно 520x640 («Вход - мини-браузер») с тем же профилем, закрывается само по `windowCloseRequested` после входа. Вход сохраняется на диск, в том числе после выгрузки и перезапуска.
- Всплывающие окна закрываются в `unload`.

## «Фоновый поиск только текстом» (`browser_text`, по умолчанию True)
- Страница поиска помощника не грузит: картинки, видео, звук (media), шрифты, оформление (stylesheet), встроенные фреймы (subframe), favicon, object и plugin, ping, CSP-отчёты, prefetch, а также рекламу и счётчики по хостам (`_ADS`: doubleclick, googlesyndication, googleadservices, google-analytics, googletagmanager, adservice.google, mc.yandex, an.yandex, yabs.yandex, adfox, bat.bing, clarity.ms, scorecardresearch, criteo, top-fwz1.mail.ru). Нужен только текст выдачи.
- Реализация: `_Filter.interceptRequest` блокирует `info.block(True)`; дополнительно в `_set_text_mode` отключаются `AutoLoadImages` и `AutoLoadIconsForPage`.
- При проверке («я не робот», согласие) режим выключается и страница перезагружается целиком, потом в режим «только текст» возвращается `_load` следующего поиска.
- Переключение галочки действует со следующего поиска (app.py).
- Щелчок по ссылке в таком окне открывает сайт обычной страницей пользователя (`_Page.acceptNavigationRequest`: отменяет навигацию и вызывает `_navigate`).

## «Мобильная / Настольная версия» (`browser_mobile`, по умолчанию True)
Относится только к странице пользователя (то, что он просит открыть), поиск помощника не затрагивает.
- Как представляется сайтам: мобильный Chrome на Android. UA: `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/<версия профиля> Mobile Safari/537.36`.
- Заголовки (в `_Filter.interceptRequest`): `User-Agent`, `Sec-CH-UA-Mobile: ?1`, `Sec-CH-UA-Platform: "Android"`.
- `navigator` (`_MOBILE_JS`, скрипт `vd-mobile`, DocumentCreation, MainWorld, во всех фреймах): `userAgent`, `appVersion`, `platform` = `Linux armv8l`, `maxTouchPoints` = 5, `userAgentData.mobile` = true и `platform` = `Android`.
- `set_mobile(on)` меняет флаг и скрипт и перезагружает открытую страницу (`ReloadAndBypassCache`), если она есть (app.py). В UI выпадающий список «Открытые сайты:» («Мобильная версия» / «Настольная версия»).

## Связь с assistant.py (только вызов браузера)
- `AS.BROWSER` ставит app.py (`MiniBrowser`); `SEARCH["engine"]` обновляется из `settings["search"]` в `_run` (assistant.py).
- `t_net_search` (assistant.py): `BROWSER.search(q, engine)` в потоке помощника, ловит `SearchBlocked` и прочие исключения, падает на Bing.
- `t_browser_open` (assistant.py): `site_url`, `BROWSER.search` для незнакомого сайта, `BROWSER.navigate`, `_open` для «в хроме».
- Описание остальных инструментов, формат выдачи для модели (`_format_results`), `net_read` - в vd-tools. Цикл ответа - vd-assistant-core.

## Ключи settings.json (ветка помощника, дефолты assistant.py)
| ключ | дефолт | смысл |
|---|---|---|
| `search` | `"google"` | поисковик: google, yandex, bing, duckduckgo, brave, startpage (мини-браузер) или `bing_http` |
| `browser_show` | `true` | показывать окно во время поиска («Показывать окно») |
| `browser_text` | `true` | фоновый поиск только текстом |
| `browser_mobile` | `true` | открытые по просьбе сайты: мобильная версия (false - настольная) |

Прочие константы не настраиваются: 5 мин простоя, 20 с автоскрытия, таймаут поиска 25 с, до 8 результатов.

## Подводные камни
- `search()` из потока окна падает с `RuntimeError`; в Qt-потоке работать только через сигналы.
- Объекты из `runJavaScript` PySide6 не получает, возвращать надо JSON-строку.
- `_parsed` игнорирует «чужую» страницу (`stale`: хост не поискового движка), пока грузится новая.
- `unload` во время поиска откладывается; окно открыто - не выгружается.
- Фильтр `_sfilter.text` принадлежит странице, страница удаляется при `unload`: после него `spage`/`upage` равны `None`, всё пересоздаётся в `_ensure`.
- Добавляя поисковик: заполнить все поля `ENGINES`, UI подхватит его сам (список строится из `BR.ENGINES`, app.py).
- Новый сайт для голоса: добавить запись в `SITES` (имена в разных формах и падежах: «ютуб», «ютубе»), без правок инструмента.
- Описание инструмента `browser_open` (assistant.py) должно оставаться синхронным со списком `SITES` и `regular_browser`.

## Как менять
- Новый поисковик: запись в `ENGINES` (селекторы проверять на живой выдаче), при переходах через редиректы дополнить `_decode_link`.
- Новый тип блокировки в текстовом режиме: `_HEAVY` или `_ADS`.
- Правки мобильного режима: `_MOBILE_JS`, `_Filter.interceptRequest`, `mobile_ua` в `__init__`.
- Новая настройка: ключ и дефолт в assistant.py (DEFAULTS), виджет и обработчик в app.py, поле в `MiniBrowser`, и обновить таблицу выше.
