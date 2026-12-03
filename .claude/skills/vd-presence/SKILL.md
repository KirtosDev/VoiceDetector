---
name: vd-presence
description: Присутствие (анти-AFK) VoiceDetector: system_idle_sec, nudge_mouse, keep_awake, таймер _pres_tick, ключи presence и presence_idle. Читать при правках вкладки «Присутствие», пункта трея «Имитировать присутствие», поведения Discord AFK.
---

# vd-presence: анти-AFK

Вкладка «Присутствие» (`_build_presence_tab`, `app.py`) или пункт «Имитировать присутствие» в меню трея. Если ввода нет дольше 1...9 минут (по умолчанию 3), программа сдвигает мышь на 1 px и обратно: курсор остаётся на месте, а Discord не считает пользователя отошедшим и не переносит в AFK-канал. Пока режим включён, экран не гаснет и ПК не засыпает. Общая архитектура: vd-architecture, окно и трей: vd-ui-tray.

## Настройки (`DEFAULTS`, `app.py`)

| Ключ | По умолчанию | Смысл |
|---|---|---|
| `presence` | False | режим включён |
| `presence_idle` | 3 | минут бездействия до сдвига мыши; диапазон `PRESENCE_IDLE_MIN, PRESENCE_IDLE_MAX = 1, 9` (`app.py`, Discord уводит в AFK обычно через 5-10 мин) |

## Win32-часть (`app.py`)

Через `ctypes`: `_user32`, `_kernel32` (`WinDLL`, `use_last_error=True`), структуры `_LASTINPUTINFO`, `_MOUSEINPUT`, `_KEYBDINPUT`, `_INPUTUNION`, `_INPUT` (клавиатурная часть нужна только для правильного размера структуры INPUT), константы `INPUT_MOUSE`, `MOUSEEVENTF_MOVE`, `ES_CONTINUOUS`, `ES_SYSTEM_REQUIRED`, `ES_DISPLAY_REQUIRED`.

- `system_idle_sec()` (`app.py`): секунды без клавиатуры и мыши во всей системе: `GetLastInputInfo`, разница с `GetTickCount` по модулю 2^32 (переполнение счётчика безопасно). При ошибке API возвращает 0.0.
- `nudge_mouse()` (`app.py`): `SendInput` с двумя событиями `MOUSEEVENTF_MOVE`: +1 px и -1 px по X. Возвращает True, если вставлено 2 события.
- `keep_awake(on)` (`app.py`): `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)` при включении, `ES_CONTINUOUS` при выключении. Зачем: на экране блокировки имитация ввода не работает, поэтому дополнительно не дают гаснуть экрану и засыпать ПК. Исключения глотаются.

## Вкладка

Информационная подпись (имитирует присутствие, чтобы Discord не перекидывал в AFK; сдвиг мыши на 1 пиксель и возврат; пока пользователь сам работает, ничего не делает; не даёт экрану погаснуть и ПК уснуть), чекбокс `pres_chk` «Имитировать присутствие», спинбокс `pres_idle` «Шевелить мышь после бездействия» (1..9 мин), статус `pres_status` серым.

## Поток

1. Вкладка собирается в `MainWindow.__init__` (`app.py`); таймер `pres_timer` создаётся до вызова `_on_presence(self.pres_chk.isChecked())` (`app.py`), иначе `_on_presence` нечем запускать.
2. `_on_presence(v)` (`app.py`): сохраняет `presence`, синхронизирует пункт трея `a_presence` (если состояние отличается), `keep_awake(v)`. Включено: `pres_timer.start(15000)` (каждые 15 с) и сразу `_pres_tick()`. Выключено: таймер стоп, статус «Выключено.».
3. `_pres_tick()` (`app.py`): если `system_idle_sec() >= presence_idle * 60`, то `nudge_mouse()` (при успехе `pres_count += 1`) и `keep_awake(True)` (продление на всякий случай). Статус: «Работает. Бездействие сейчас: M мин S с. Имитаций ввода за сеанс: N.»
4. `_on_presence_idle(v)`: сохраняет `presence_idle`.
5. Выход (`quit_app`, `app.py`): `pres_timer.stop()` и `keep_awake(False)`.

## Трей

Пункт «Имитировать присутствие» (`a_presence`, checkable) связан с `pres_chk` в обе стороны (`toggled` пункта ставит чекбокс; `_on_presence` ставит пункт). Подробно меню трея: vd-ui-tray.

## Подводные камни

- Счётчик `pres_count` только за сеанс (не сохраняется в settings.json).
- Опрос раз в 15 с, поэтому реальный сдвиг бывает до 15 с позже порога.
- Сдвиг мыши не помогает на экране блокировки (для этого `keep_awake`).
- `nudge_mouse` сам обнуляет бездействие системы, поэтому следующий сдвиг будет не раньше, чем через `presence_idle` минут.
- Максимум 9 минут задан из-за того, что Discord уводит в AFK через 5-10 мин; больше 9 не поставить в UI.

## Как менять

Расширить диапазон: `PRESENCE_IDLE_MIN/MAX`. Другой вид имитации: заменить `nudge_mouse` (структуры `_INPUT` уже готовы под клавиатуру). Связанные скилы: vd-ui-tray, vd-volume-monitor (другие таймеры окна).
