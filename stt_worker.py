"""Распознавание речи (Vosk) в отдельном процессе.

Программа запускает его, пока помощник включён, и убивает при выключении: модель (большая — 3-5 ГБ, грузится
минутами) освобождается сразу, даже посреди загрузки, чего нельзя сделать внутри основного процесса.

Запуск: python stt_worker.py <папка модели> [имя микрофона; пусто — по умолчанию Windows] [слушать: 1|0]
stdin (строки): "sens 70" — чувствительность 0..100, "mute 0.3" — не слушать N секунд, "listen 0|1" — пауза или
работа распознавания, "flush" — отдать недоговорённое (кнопку отпустили).
stdout (JSON-строки): {"stage": "loading"|"ready"|"error", "info": ...}, {"final": текст}, {"partial": текст},
{"flush": текст}.
"""
import json
import os
import queue
import sys
import threading
import time


def gate_db(sens):
    """Порог шумового шлюза, дБ: чувствительность 100 — -70 дБ (слышит всё), 0 — -25 дБ (только громкую речь)."""
    return -70 + (100 - max(0, min(100, sens))) * 0.45


def resolve_device(sd, name):
    """Номер микрофона по имени ("" — по умолчанию Windows). Сначала ищем в host API микрофона по умолчанию."""
    if not name:
        return None
    try:
        d = sd.default.device[0]
        host = sd.query_devices(d)["hostapi"] if d is not None and d >= 0 else None
    except Exception:
        host = None
    devs = [(i, x) for i, x in enumerate(sd.query_devices()) if x["max_input_channels"] > 0]
    for i, x in sorted(devs, key=lambda t: t[1]["hostapi"] != host):
        if x["name"] == name:
            return i
    return None  # микрофон отключили — берём тот, что по умолчанию


def say(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    model_dir, dev_name = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
    listen = sys.argv[3] != "0" if len(sys.argv) > 3 else True
    st = {"sens": 70, "mute_until": 0.0, "listen": listen, "flush": False, "reset": False}

    def commands():  # stdin закрылся (программа завершилась) — выходим
        # Windows сериализует синхронный ввод-вывод на одном канале: пока этот поток ждёт stdin, импорт numpy
        # в главном потоке (он опрашивает стандартные потоки) замирает. Поэтому поток стартует только после
        # всех импортов и загрузки модели, а читает дескриптор напрямую.
        buf = b""
        while True:
            chunk = os.read(0, 4096)
            if not chunk:
                os._exit(0)
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd, _, val = line.decode("utf-8", "replace").strip().partition(" ")
                try:
                    if cmd == "sens":
                        st["sens"] = int(val)
                    elif cmd == "mute":
                        st["mute_until"] = max(st["mute_until"], time.time() + float(val))
                    elif cmd == "listen":  # 0 — пауза: звук не распознаётся (режим кнопки, экономия)
                        st["listen"] = val.strip() == "1"
                        st["reset"] = True
                    elif cmd == "flush":  # кнопку отпустили: отдать недоговорённое как законченную фразу
                        st["flush"] = True
                except ValueError:
                    pass

    import numpy as np
    import sounddevice as sd
    import vosk
    vosk.SetLogLevel(-1)
    say({"stage": "loading", "info": model_dir})
    model = vosk.Model(model_dir)
    device = resolve_device(sd, dev_name)
    sr = int(sd.query_devices(device, "input")["default_samplerate"])
    rec = vosk.KaldiRecognizer(model, sr)
    q = queue.Queue(maxsize=200)
    drops = [0]

    def cb(indata, frames, t, status):
        try:
            q.put_nowait(bytes(indata))
        except queue.Full:
            drops[0] += 1  # распознавание не успевает: 20 с звука в очереди, новые кадры теряются

    open_until, prev, muted, last = 0.0, b"", False, ""
    part_t = lag_t = 0.0
    with sd.RawInputStream(device=device, samplerate=sr, blocksize=sr // 10, dtype="int16", channels=1,
                           callback=cb):
        threading.Thread(target=commands, daemon=True).start()
        say({"stage": "ready", "info": model_dir,
             "mic": sd.query_devices(device if device is not None else sd.default.device[0])["name"]})
        while True:
            data = q.get()
            now = time.time()
            # отставание: в очереди больше 1 с звука — сообщить (не чаще раза в 5 с)
            if (q.qsize() >= 10 or drops[0]) and now - lag_t > 5 and st["listen"]:
                lag_t = now
                say({"lag": round(q.qsize() / 10, 1), "drops": drops[0]})
                drops[0] = 0
            if st["flush"]:
                st["flush"] = False
                text = json.loads(rec.FinalResult()).get("text", "").strip()
                rec.Reset()
                last = ""
                say({"flush": text})
            if st["reset"]:
                st["reset"] = False
                rec.Reset()
                last, open_until = "", 0.0
            if not st["listen"]:
                continue  # пауза: кадры с микрофона выбрасываются, процессор не занят
            if now < st["mute_until"]:
                if not muted:
                    rec.Reset()
                    muted = True
                continue
            muted = False
            # шумовой шлюз: тише порога — тишина; хвост 0,5 с и кадр до громкого (тихое начало слова) отдаём
            x = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            db = 20 * np.log10(float(np.sqrt(np.mean(x * x))) + 1e-9)
            was_open = now <= open_until
            prv, prev = prev, data
            if db >= gate_db(st["sens"]):
                open_until = now + 0.5
                if not was_open:
                    data = prv + data
            elif now > open_until:
                data = bytes(len(data))
            if rec.AcceptWaveform(data):
                text = json.loads(rec.Result()).get("text", "").strip()
                last = ""
                if text:
                    say({"final": text})
            elif q.empty() and now - part_t >= 0.2:
                # промежуточный текст дорог на большой модели: только когда догнали звук и не чаще 5 раз в с
                part_t = now
                part = json.loads(rec.PartialResult()).get("partial", "").strip()
                if part and part != last:
                    last = part
                    say({"partial": part})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        say({"stage": "error", "info": str(e)})
