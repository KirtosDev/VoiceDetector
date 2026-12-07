---
name: vd-ui-tray
description: Окно и трей VoiceDetector: MainWindow, вкладки, меню трея, иконка и подсказка, закрытие в трей, вкладка «Помощник» (виджеты, ключи settings.json, методы Assistant, дефолты), load_settings и save_settings. Читать при правках интерфейса app.py и вкладки «Помощник».
---

# vd-ui-tray: окно, трей, вкладка «Помощник», настройки

Всё в `app.py`. Общая картина и файлы: vd-architecture. Вкладки по темам: vd-volume-monitor («Громкость»), vd-reminders («Напоминания»), vd-presence («Присутствие»). Логика помощника за вкладкой: vd-assistant-core, vd-stt, vd-tts, vd-tools, vd-browser, vd-hotkeys.

## Настройки: `load_settings` и `save_settings`

- `SETTINGS_DIR` = `%APPDATA%\VoiceDetector` (`app.py`), `SETTINGS_FILE` = `settings.json` (`app.py`). Про перенаправление `%APPDATA%` у Python из Microsoft Store: vd-architecture.
- `load_settings()` (`app.py`): копия `DEFAULTS` (`copy.deepcopy`), поверх `json.load` файла (любая ошибка чтения игнорируется, остаются дефолты). Раздел `assistant`: `ASSIST_DEFAULT` + то, что в файле (`app.py`), так что новые ключи помощника подхватываются у старых файлов. Верхний уровень делается `update`, то есть вложенность глубже `assistant` не сливается.
- `save_settings(s)` (`app.py`): `makedirs`, запись JSON (`ensure_ascii=False`, `indent=2`, UTF-8); при ошибке молча ничего.
- Пишется при каждом изменении виджета. Помощник получает `lambda: save_settings(self.s)` и тот же словарь `self.a = self.s["assistant"]` (`app.py`), поэтому его собственные изменения тоже уходят в файл.

Дефолты верхнего уровня (`DEFAULTS`, `app.py`): `threshold` -35, `delay` 400, `hold` 1500, `device` "", `beep` False, `autostart` False, `enabled` True, `scream_threshold` -15, `reminders` [], `presence` False, `presence_idle` 3, плюс раздел `assistant` из `ASSIST_DEFAULT` (`assistant.py`). Смысл ключей: vd-volume-monitor, vd-reminders, vd-presence.

## MainWindow (`app.py`)

- Окно «VoiceDetector - тише!», иконка `make_icon()`. Размер: минимум по ширине `min(900, ширина экрана - 20)`, стартовый `min(980, ...)` на `min(640, высота - 60)` по доступной области экрана (панель задач не перекрывает).
- Вкладки `QTabWidget` (`app.py`): «Громкость», «Напоминания», «Присутствие», «Помощник». Все, кроме «Напоминаний», обёрнуты в `_scroll(page)` (`QScrollArea`, на низком экране содержимое не уезжает за край). «Напоминания» имеют собственную прокрутку списка.
- Верх вкладки «Громкость»: чекбоксы «Включено», «Звуковой сигнал», «Запускать вместе с Windows».
- Таймеры: `timer` (50 мс, цикл громкости, управляется `_monitor_sync`), `rem_timer` (1 с, напоминания), `pres_timer` (15 с, присутствие, создаётся до `_on_presence`), `as_timer` (30 с, `asst.idle_check`, выгрузка по простою). Порядок в `__init__` важен: `_build_assistant_tab` вызывается при сборке вкладок (создаёт `self.asst`, `self.a`, `self.hook`, `self.browser`), а `_make_tray` идёт после и использует `self.asst`.
- После сборки: если `a["enabled"]`, то `asst.start(self._mic_index())`, затем `_hook_sync()`.
- Закрытие: `closeEvent` игнорирует событие и прячет окно; при первом закрытии за сеанс в трее всплывает «Работаю в трее. Выход - через меню иконки.» (флаг `tray_notified`). `showEvent`/`hideEvent` вызывают `_monitor_sync`.
- `quit_app` (`app.py`) в порядке: `pres_timer.stop()`, `keep_awake(False)`, `hook.capturing = False`, `hook.stop()`, `browser.unload()`, `asst.shutdown(wait=True)`, `audio.stop()`, `overlay.hide()`, `rem_overlay.close_all()`, `tray.hide()`, `QApplication.quit()`.
- `main()` (`app.py`): QApplication со стилем Fusion, `setQuitOnLastWindowClosed(False)`, блокировка единственного экземпляра `QLockFile(temp\VoiceDetector.lock)`, `win.show()` если нет `--tray`.

## Трей (`_make_tray`, `app.py`)

- Иконка `make_icon()` (`app.py`): красный круг 64x64 с белым микрофоном; `QSystemTrayIcon`.
- Меню: «Открыть» (`show_window`), «Пауза» (checkable, `toggled` инвертирует чекбокс «Включено», то есть `enabled`), «Имитировать присутствие» (checkable, двусторонняя связь с `pres_chk`), разделитель, «Выход» (`quit_app`). Состояние «Пауза» синхронизируется из `_on_enabled` (`blockSignals`).
- Клик по иконке (`QSystemTrayIcon.Trigger`) открывает окно (`show_window`: `show`, `raise_`, `activateWindow`).
- Подсказка иконки (`_tray_ready`, `app.py`): помощник выключен: «VoiceDetector». Включён: «VoiceDetector\nРаспознавание: <состояние>\nМодель: <состояние>» (в Windows подсказка не длиннее 127 символов). Состояния из `asst.stt[0]` и `asst.llm[0]`: loading «загружается», ready «готово», unloaded «выгружена», error «ошибка», off «выкл». Обновляется по сигналу `asst.ready`.
- Уведомления в трее: когда всё загрузилось (`asst.all_ready`): «Помощник готов», «Распознавание и модель загружены. Скажи «<первое слово-активация>» и вопрос.» (4 с); от мини-браузера (`browser.notice`, предупреждение 8 с, например про проверку «я не робот»); при первом закрытии окна.
- Двойной сигнал при полной готовности звучит из логики помощника (vd-assistant-core).

## Вкладка «Помощник» (`_build_assistant_tab`, `app.py`)

`self.a = self.s["assistant"]`, `self.asst = Assistant(self.a, save_cb, SETTINGS_DIR)`. Настройки собираются в словарь `cells` (ключ -> подпись и виджет), порядок строк задаётся один раз: двухколоночная таблица [подпись | поле] [подпись | поле], левая колонка `left = (mode, wake, reply, key, keyblock, follow, barge, mic, tts, tstream, voice, rate, think, budget)`, правая `right = (model, vosk, sttfix, ctx, hist, idle, steps, maxtok, search, bshow, btext, bmobile)` (`app.py`). Новый параметр: создать виджет, `cell(key, label, w)` и добавить ключ в нужный кортеж. Комбобоксы получают `AdjustToMinimumContentsLengthWithIcon` и минимум 14 символов, чтобы длинные подписи не раздвигали окно шире экрана.

### Верх вкладки
- Чекбокс «Включить помощника (слушать слово-активацию)»: `enabled` (False), `_as_enabled`. Включение: `asst.start(_mic_index())`. Выключение: `asst.shutdown()`, `browser.unload()`, статус «Выключен, модель выгружена»; сразу закрываются микрофон и процесс распознавания, останавливается озвучка, `llama-server` выгружается из видеокарты; вопросы текстом при выключенном помощнике не принимаются, в фоне ничего не работает. Затем `_hook_sync()`.
- Индикатор `as_ready` (`asst.ready_text()`, сигнал `asst.ready`): «Распознавание» и «Модель» с состояниями ⏳ загружается, 🟢 готово, 🟡 выгружена после простоя, 🔴 ошибка.

### Таблица настроек (виджет -> ключ -> метод; дефолт из `ASSIST_DEFAULT`)

| Подпись | Ключ | Дефолт | Обработчик |
|---|---|---|---|
| Активация (комбо) | `activation`: wake / ptt / both | "wake" | `_as_mode_changed`: `asst.set_activation`, подсказка «Назначь кнопку…», `_hook_sync` |
| Слово-активация | `wake_word` | «мозг» | `_as_wake`: lower, через запятую, `editingFinished` |
| Отклик | `wake_reply` | «Да?» | `_as_set`; пусто даёт писк, через запятую случайное |
| Кнопка: метка, «Назначить…», «Сбросить» | `ptt_key` (None или `{"key": "mouse:x1" / "vk:32", "mods": [...]}`) | None | `_as_key_capture`, `_as_key_captured`; текст через `binding_text` |
| Не передавать кнопку другим программам | `ptt_block` | True | `_as_key_block`: `hook.block` |
| Разговор без слова | `follow_up` (0..600 с, шаг 10; 0 = «выкл - каждый раз со словом») | 60 | `_as_set` |
| Замолкать, когда начинаю говорить | `barge_in` | True | `_as_set` |
| Исправлять распознанное по смыслу | `stt_fix` | False | `_as_set`; ячейка `sttfix` в правой колонке после `vosk` (vd-assistant-core, `_fix_text`) |
| Микрофон (+«Обновить») | `mic`: "@same" / "" / имя | "@same" | `_as_mic_changed`: перезапуск `asst.start` при включённом |
| Озвучка | `tts_engine`: silero / windows | "silero" | `asst.reset_tts()`, переключает видимость голосов |
| Говорить по ходу ответа | `tts_stream` | True | `_as_set` |
| Голос Windows | `voice` | "" (первый русский) | `_as_set`, список `list_voices()` |
| Голос Silero | `silero_voice` (`tts_silero.VOICES`) | "xenia" | `_as_set` + `asst.reset_tts()` |
| ▶ (прослушать) | | | `asst.speak_sample()` |
| Скорость речи | `rate` -10..10 | 0 | `_as_set` |
| Рассуждения (чекбокс) | `reasoning` | False | включает/выключает `as_budget` |
| Бюджет рассуждений | `reasoning_budget` 0..16384, шаг 256 (0 = без лимита) | 1024 | `_as_set` |
| Модель (комбо + «Обзор…») | `model_path` (GGUF) | `DEFAULT_MODEL` | `_as_model_changed`, `_as_browse`: `asst.restart_model()` |
| Распознавание | `vosk_model` (папка в `models\`, "" = самая точная) | "" | `_as_vosk_changed`: перезапуск `asst.start` |
| Контекст | `ctx` 2048..32768, шаг 2048 | 8192 | `_as_ctx` (`editingFinished`): `restart_model()` |
| Помнить | `history` 0..50 обменов | 10 | `_as_set` |
| Выгружать при простое | `idle_unload` 0..240 мин (0 = никогда) | 30 | `_as_set`; проверка `asst.idle_check` каждые 30 с |
| Шагов за вопрос | `max_steps` 1..20 | 6 | `_as_set` |
| Размер ответа до | `max_tokens` 50..4096, шаг 50 | 600 | `_as_set` |
| Поиск | `search`: google / yandex / bing / duckduckgo / brave / startpage / bing_http | "google" | `_as_set`; список из `BR.ENGINES` + «Bing без окна» (`AS.SEARCH_LABELS`) |
| Показывать окно | `browser_show` | True | `_as_bshow`: `browser.show_on_search` |
| «Открыть браузер» | | | `browser.open(search)` |
| Фоновый поиск только текстом | `browser_text` | True | `_as_btext`: действует со следующего поиска |
| Открытые сайты: Мобильная / Настольная версия | `browser_mobile` | True | `_as_bmobile`: `browser.set_mobile(v)`, страница перезагружается |
| Системный промпт | `system_prompt` | `DEFAULT_PROMPT` | `_as_set` на каждое изменение текста |
| Блок «Диалог» развёрнут | `chat_open` | False | `_collapsible` |
| Блок «Живой вывод» развёрнут | `live_open` | False | `_collapsible` |

Ползунки (`_as_slider`, подпись значения, сохраняются сразу), три в строку: `mic_sens` 0..100 % шаг 5 (по умолчанию 70, «Чувствительность»: подпись с порогом `gate_db(x)` дБ; шумовой порог, звук тише него не распознаётся), `send_delay` 0..3000 мс шаг 100 (800, «Ждать после речи»: куски фразы через паузу склеиваются), `tts_volume` 0..150 % шаг 5 (100, «Громкость голоса»).

Если нет `PySide6-WebEngine` (`BR is None`): поиск только «Bing без окна» (`cur = "bing_http"`), «Показывать окно», «Открыть браузер», «Фоновый поиск только текстом» и «Открытые сайты» отключены, в подсказке «Мини-браузер недоступен: нет пакета PySide6-WebEngine». Мини-браузер: `BR.MiniBrowser(SETTINGS_DIR\browser)`, флаги `show_on_search`, `text_search`, `mobile_sites` из ключей, `AS.BROWSER = self.browser`, `browser.notice` идёт в журнал и в уведомление трея.

### Активация и кнопка (`_hook_sync`, `app.py`)
Перехват мыши и клавиатуры (`hotkeys.InputHook`) включается только когда нужен: идёт назначение кнопки (`hook.capturing`) либо помощник включён, `ptt_key` задана и режим не «wake». Иначе `hook.stop()`. Сигналы хука: `pressed` -> `asst.ptt_down`, `released` -> `asst.ptt_up`, `captured` -> `_as_key_captured`. Назначение: кнопка «Назначить…» ставит `hook.capturing`, подпись «Нажми кнопку мыши или сочетание клавиш… (Esc - отмена)»; «Сбросить» записывает None. Что можно назначить: боковая кнопка мыши (XButton, без программ вроде Logitech), колесо, сочетание клавиш с Ctrl/Alt/Shift/Win; по умолчанию не назначена. В режиме «Кнопка» распознавание спит, пока кнопка не зажата (процессор 0 %), прервать ответ можно нажатием кнопки. Детали: vd-hotkeys.

### Микрофон помощника
Комбо «Микрофон» (`_fill_as_mics`): «Как у контроля громкости» ("@same"), «По умолчанию Windows» (""), устройства из `list_input_devices()`; отсутствующий выбранный остаётся с пометкой «(не подключён)»: слушается микрофон по умолчанию. `_mic_index()` (`app.py`): при "@same" возвращает `s["device"]`, иначе значение `mic`; передаётся в `asst.start`. Кнопка «Обновить» та же, что на вкладке громкости (`_refresh_mics`, vd-volume-monitor).

### Нижняя часть
- Системный промпт (поле 54 px), строка состояния `as_state` (жирная, подключена к `asst.state`).
- Панель «Модель» (всегда видна): состояние `as_live_state` («🟢 готово», «⏳ загрузка модели…», «📥 читает вопрос», «💭 думает», «✍ пишет», «🔧 готовит вызов инструмента», «🔧 инструмент: <имя>» с «· шаг N/M» с шага 2), «Генерация: N ток/с», «Чтение: N ток/с (N ток)», «Время: N с», полоска контекста `as_live_ctx` «используется / максимум» (в К, `_k`). Источник: сигнал `asst.llm_live` -> `_as_live(d)` (`app.py`); словарь `d`: `phase` (loading, idle, prompt, think, write, tool, tool_run, done), `step`, `steps`, `tool`, `tps`, `prompt_tps`, `prompt_n`, `ctx_used`, `ctx_max`, `reasoning`, `content`. Цифры последнего ответа остаются на экране после «готово». Сигнал приходит из потока ответа (очередь Qt, окно не блокируется).
- Сворачиваемый «Живой вывод» (`as_live_text`, 5 строк, рассуждения серым «💭 …», ответ обычным; последние 3000 символов; свёрнутый не перерисовывается) и «Диалог» (журнал `as_log`, максимум 500 блоков, поле «Спросить текстом (ответ тоже озвучится)…» -> `asst.ask`, кнопки «Стоп» -> `asst.stop_speech`, «Забыть разговор» -> `asst.clear_history`). Состояние блоков в `chat_open` и `live_open`, по умолчанию свёрнуты.
- Журнал: `asst.log` подключён к `as_log.appendPlainText`, `_as_logfile` (файл `assistant.log` в папке настроек, строка с временем `%Y-%m-%d %H:%M:%S`, больше 2 МБ переносится в `assistant.log.1`) и к уведомлениям браузера. Журнал сервера: `llama-server.log` в той же папке. В журнале служебные строки: `🔢` (что получила модель после `numwords`), `👂` (фраза без обращения, что расслышал Vosk), `🐢` (распознавание не успевает: модель Vosk слишком тяжёлая), `🎙 …` в строке состояния (текст, который Vosk распознаёт сейчас). Подробнее: vd-stt, vd-assistant-core.

## Подводные камни

- `ASSIST_DEFAULT` мержится только на один уровень; вложенный `ptt_key` хранится целиком.
- `QComboBox.currentIndexChanged` во время заполнения глушится `blockSignals` (иначе лишние перезапуски модели); виджеты без родителя нельзя `show()` до размещения (всплывут отдельными окнами): поэтому ненужный голос только `hide()` (`app.py`).
- Изменение `ctx`, модели, `vosk_model`, `mic` перезапускает модель или распознавание; ползунки и числа сохраняются без перезапуска.
- `as_prompt` сохраняется на каждый символ.
- Окно ширины экрана не должно раздуваться: длинные подписи и тексты помещать в подсказки.

## Как менять или расширять

- Новый ключ помощника: добавить в `ASSIST_DEFAULT` (`assistant.py`), виджет и `cell` в `_build_assistant_tab`, ключ в `left`/`right`, обработчик через `_as_set(key, val)`, учесть в `Assistant`; обновить таблицу выше.
- Новая вкладка: метод `_build_*_tab`, `tabs.addTab(self._scroll(...), "Название")` в `__init__`.
- Пункт трея: `QAction` в `_make_tray`, добавить в `menu`.
- Связанные скилы: vd-architecture (корень), vd-assistant-core (методы `Assistant`), vd-hotkeys, vd-browser.
