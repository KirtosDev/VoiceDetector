---
name: vd-architecture
description: Корень дерева скилов VoiceDetector, читать первым. Что за программа, карта файлов, запуск (run.bat, pythonw, --tray), зависимости, где лежат данные (%APPDATA%, Python из Microsoft Store), bin/ и models/ вне git, автозапуск, список всех скилов vd-*.
---

# VoiceDetector: архитектура (читать первым)

## Что это

Маленькая программа для Windows в трее (Python 3.10+, PySide6). Четыре функции, по вкладке на каждую:

- громкость микрофона: плашка «ТИШЕ!» и «НЕ КРИЧИ!», пороги, калибровка, пик в дБ, сигнал (скил vd-volume-monitor);
- напоминания: цикл или будильник, крупная плашка (vd-reminders);
- присутствие (анти-AFK) для Discord и т.п. (vd-presence);
- голосовой помощник на локальной модели: слово-активация, Vosk, llama-server, Silero, инструменты, интернет через браузер Obscura (vd-assistant-core, vd-tools, vd-stt, vd-tts, vd-browser, vd-hotkeys).

Одно окно `MainWindow` с вкладками «Громкость», «Напоминания», «Присутствие», «Помощник» плюс иконка в трее (vd-ui-tray). Закрытие окна крестиком только прячет его в трей, выход через меню трея.

## Карта файлов

| Файл | Что внутри | Скил |
|---|---|---|
| `app.py` (~1940 строк) | точка входа `main()` (`app.py`), настройки, автозапуск, Win32 для присутствия, Audio/Overlay/Meter, напоминания, `MainWindow` (все вкладки, трей) | vd-ui-tray, vd-volume-monitor, vd-reminders, vd-presence |
| `assistant.py` (~2190 строк) | `Assistant`, `ASSIST_DEFAULT`, llama-server, инструменты, озвучка SAPI, логика разговора | vd-assistant-core, vd-tools |
| `webtools.py` | интернет через браузер Obscura: `obscura_search`, `obscura_fetch`, MCP-клиент `BROWSER` (obscura_browser_*), `SITES`, `site_url` | vd-browser |
| `tools/obscura/win-x64/` | браузер Obscura 0.2.8 (stealth): `obscura.exe`, `obscura-worker.exe`, VC++ DLL. **В git** (сборка самодостаточна) | vd-browser |
| `hotkeys.py` | `InputHook`, `binding_text`: глобальная кнопка «зажал, говоришь» (WH_MOUSE_LL, WH_KEYBOARD_LL) | vd-hotkeys |
| `stt_worker.py` | распознавание Vosk в отдельном процессе | vd-stt |
| `stt_gigaam.py` | распознавание GigaAM-v4 (torch) в отдельном процессе, тот же протокол | vd-stt |
| `tts_silero.py` | озвучка Silero, `VOICES`, `prepare()` | vd-tts |
| `numwords.py` | числа словами -> цифры до модели | vd-assistant-core |
| `run.bat` | запуск с автоустановкой зависимостей | этот скил |
| `requirements.txt` | зависимости | этот скил |
| `.gitignore` | что не идёт в git | этот скил |
| `bin/` | `bin\llama`: llama.cpp (llama-server, CUDA DLL). Не в git | этот скил |
| `models/` | `vosk-model-*`, `silero`. Не в git | этот скил |

Модули `assistant`, `tts_silero`, `hotkeys` импортируются в `app.py` безусловно (`app.py`), `webtools` импортирует `assistant` (в app.py `AS.webtools`). Мини-браузер на Qt WebEngine (`browser.py`) удалён 09.12.2026, его место занял Obscura.

## Запуск

Нужен Python 3.10+. Из консоли в папке проекта:

```bat
run.bat
```

`run.bat` (13 строк): `cd /d "%~dp0"`, проверка `python -c "import PySide6, sounddevice, numpy, vosk, comtypes"`; если импорт не прошёл, `python -m pip install -r requirements.txt` (при ошибке «Install failed.», pause, exit 1); потом `start "" pythonw app.py` (без консоли).

Вручную:

```bat
python -m pip install -r requirements.txt
pythonw app.py          :: окно настроек
pythonw app.py --tray   :: сразу в трей
```

Флаг `--tray` проверяется в `main()` (`app.py`): без него окно показывается. Одновременно работает один экземпляр: `QLockFile` в `QDir.temp()` с именем `VoiceDetector.lock`, второй процесс тихо выходит (`app.py`). `app.setQuitOnLastWindowClosed(False)`, стиль Fusion.

Чтобы видеть ошибки, запускай `python app.py` (с консолью), а не `pythonw`.

Подводный камень `run.bat`: проверка импорта не включает `num2words`, `pycaw` и `torch`; если основные пакеты уже стоят, а новые добавили в `requirements.txt`, `run.bat` их сам не доставит: ставить `pip install -r requirements.txt` вручную. В `.gitattributes`: `* text=auto eol=lf`, `*.bat text eol=crlf` (bat хранить с CRLF), `*.exe binary`, `*.dll binary`.

## Зависимости (`requirements.txt`)

Обязательные: `PySide6-Essentials`, `sounddevice`, `numpy`, `vosk`, `comtypes`, `pycaw` (громкость и микрофон для инструмента `system`), `num2words`.

Необязательные:
- Интернет помощника не требует пакетов: браузер Obscura лежит в `tools/obscura` (vd-browser). `PySide6-WebEngine` больше не нужен.
- `torch` (в `requirements.txt` только комментарий): озвучка Silero, качественная русская нейросеть на процессоре. Ставить: `pip install torch --index-url https://download.pytorch.org/whl/cpu`. Без torch помощник говорит голосом Windows. Модель Silero (~60 МБ) скачивается сама в `models\silero`.

Система: только Windows (winreg, winsound, ctypes WinDLL user32/kernel32, SAPI/OneCore через comtypes).

## Где лежат данные

Папка настроек `SETTINGS_DIR = %APPDATA%\VoiceDetector` (`app.py`, при отсутствии `APPDATA` берётся домашняя папка). В ней:

- `settings.json`: все настройки, напоминания, раздел `assistant` (ключи описаны в vd-ui-tray);
- `assistant.log`: журнал помощника, больше 2 МБ переносится в `assistant.log.1` (`app.py`);
- `llama-server.log`: журнал сервера модели (`assistant.py`);
- `browser\`: профиль удалённого мини-браузера, остался на старых установках, программа его не читает (можно удалить).

Python из Microsoft Store: `%APPDATA%` для него перенаправляется (виртуализация AppData). Проверено на этой машине (`sys.executable` = `...\WindowsApps\PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0\python.exe`): реальная папка

```
%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0\LocalCache\Roaming\VoiceDetector
```

(там лежат `assistant.log`, `browser\`, `llama-server.log`, `settings.json`). В обычном `%APPDATA%\VoiceDetector` на такой машине папки нет. Ищешь логи или настройки и «не находишь»: смотри в `Packages\...\LocalCache\Roaming`. Имя папки пакета зависит от версии Python (`PythonSoftwareFoundation.Python.3.<мин>_<хеш>`), проверяй `ls $env:LOCALAPPDATA\Packages | findstr Python`.

`.gitignore` исключает и `settings.json` (на всякий случай, если файл окажется рядом с кодом), `*.bak`, `debug.log`, `bin/`, `models/`, `__pycache__`, `.venv`, `build/`, `dist/`, `*.spec`, IDE-папки.

## bin\ и models\ не в git: откуда брать

- llama.cpp: https://github.com/ggml-org/llama.cpp/releases. Брать `llama-*-bin-win-cuda-13.5-x64.zip` и `cudart-llama-bin-win-cuda-13.5-x64.zip`, распаковать в `bin\llama`. Сейчас там сборка b13026 (копия `E:\AI\llama-builds\b13026\bin`, её же использует llm-panel), прежняя b12923 лежит в `bin\llama-b12923` для отката. Обновляешь сборку панели: копируй и сюда.
- Vosk: https://alphacephei.com/vosk/models. `vosk-model-small-ru-0.22` и/или `vosk-model-ru-0.42` распаковать в `models\` (выбор модели и «быстрая» версия через mklink: vd-stt).
- GigaAM-v4: клон https://github.com/salute-developers/GigaAM в `bin\GigaAM`, модель с https://huggingface.co/ai-sage/GigaAM-v4 (ветка rnnt) в `models\gigaam-v4-rnnt`; установка в `requirements.txt` и vd-stt.
- Модель LLM (GGUF, по умолчанию `Qwen3-4B-Instruct-2507-Q4_K_M`, 2,3 ГБ) и озвучка Silero: vd-assistant-core, vd-tts.

## Автозапуск с Windows

Галочка «Запускать вместе с Windows» (ключ `autostart`) вызывает `set_autostart(on)` (`app.py`): запись в реестре `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, значение `VoiceDetector`. Команда: для замороженного exe `"<exe>" --tray`; иначе `"<pythonw.exe>" "<путь к app.py>" --tray` (`python.exe` в пути заменяется на `pythonw.exe`). Выключение удаляет значение. Ошибки реестра молча глотаются. Автозапуск стартует сразу в трей.

## Общие подводные камни

- `tools/obscura` коммитится, в отличие от `bin/` и `models/`: без него помощник без интернета. Файлы до 100 МБ (предел GitHub).
- Настройки пишутся в файл при каждом изменении (`save_settings`), без кнопки «Сохранить»; исключения при записи молча игнорируются.
- Правишь поведение подсистемы: обновляй соответствующий скил.
- В скилах ссылки на код по имени файла и функции, без номеров строк (они устаревают при каждой правке): место ищется grep по имени.

## Все скилы дерева

- `vd-architecture`: этот скил, карта файлов, запуск, данные, зависимости.
- `vd-ui-tray`: `MainWindow`, вкладки, трей и меню, иконка и подсказка, вкладка «Помощник» (виджеты, ключи settings.json), `load_settings`/`save_settings`, дефолты.
- `vd-volume-monitor`: контроль громкости: `Audio`, `Overlay`, `Meter`, пороги, задержка, калибровка, пик в дБ на плашке, сигнал, выбор микрофона.
- `vd-reminders`: напоминания: `ReminderOverlay`, `ReminderDialog`, `ReminderRow`, режимы цикл и один раз, хранение.
- `vd-presence`: анти-AFK: `system_idle_sec`, `nudge_mouse`, `keep_awake`, настройки.
- `vd-assistant-core`: класс `Assistant`, разговор, активация, follow-up, стоп-слова, `numwords`, модель и llama-server.
- `vd-tools`: инструменты помощника (дата, погода, поиск, запуск программ, ссылки, медиаклавиши и перемотка, громкость, микрофон, Wi-Fi, яркость, экран).
- `vd-stt`: распознавание Vosk, `stt_worker.py`, модели, приоритеты, `🐢`.
- `vd-tts`: озвучка Silero и Windows, смайлики, `_EMOJI_SOUNDS`.
- `vd-browser`: интернет через браузер Obscura (`webtools.py`, `tools/obscura`): поиск, чтение страниц, obscura_browser_*, сайты по названию.
- `vd-hotkeys`: `hotkeys.py`, глобальная кнопка «зажал, говоришь», режимы активации.
