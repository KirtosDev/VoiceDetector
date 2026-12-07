"""Распознавание речи GigaAM-v4 (Сбер, RNN-T, потоковый режим) в отдельном процессе.

Замена stt_worker.py с тем же протоколом: те же аргументы, команды stdin и JSON-строки в stdout, поэтому Listener
и всё, что дальше, работают без изменений. Текст сразу с пунктуацией, заглавными и числами цифрами (голова e2e).

Запуск: python stt_gigaam.py <папка модели> [имя микрофона; пусто — по умолчанию Windows] [слушать: 1|0]
Папка модели: models\\gigaam-v4-rnnt с файлами ветки rnnt из https://huggingface.co/ai-sage/GigaAM-v4
(config.json, model.safetensors, e2e_tokenizer.model, raw_tokenizer.model). При первом запуске из них собирается
v4_rnnt.ckpt, который понимает gigaam.load_model. Нужны torch, torchaudio, safetensors и пакет gigaam
(pip install --no-deps -e bin\\GigaAM, см. скил vd-stt).
"""
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

from stt_worker import gate_db, resolve_device, say

SR = 16000          # GigaAM работает только с 16 кГц
CONTEXT_MS = 640    # окно «будущего» стрима: 160/320/640; 640 — точнее всего и быстрее на CPU (RTF ~0,22)
TAIL = 0.5          # с тишины после речи — конец фразы (как пауза у Vosk)


def prepare_ckpt(model_dir):
    """Чекпойнт формата gigaam из файлов Hugging Face (transformers): cfg + веса без префикса "model."."""
    ckpt = model_dir / "v4_rnnt.ckpt"
    if ckpt.is_file():
        return ckpt
    import torch
    from safetensors.torch import load_file
    say({"stage": "loading", "info": f"{model_dir.name}: подготовка модели (один раз)"})
    cfg = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))["cfg"]
    sd = {k.removeprefix("model."): v for k, v in load_file(str(model_dir / "model.safetensors")).items()}
    tmp = ckpt.with_suffix(".tmp")
    torch.save({"cfg": cfg, "state_dict": sd}, tmp)
    os.replace(tmp, ckpt)  # недописанный файл не останется, если процесс убьют посреди сохранения
    return ckpt


def main():
    model_dir, dev_name = Path(sys.argv[1]), (sys.argv[2] if len(sys.argv) > 2 else "")
    listen = sys.argv[3] != "0" if len(sys.argv) > 3 else True
    st = {"sens": 70, "mute_until": 0.0, "listen": listen, "flush": False, "reset": False}

    def commands():
        # Поток стартует только после импортов и загрузки модели и читает дескриптор напрямую:
        # причина та же, что в stt_worker.py (Windows сериализует ввод-вывод на одном канале).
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
                    elif cmd == "listen":
                        st["listen"] = val.strip() == "1"
                        st["reset"] = True
                    elif cmd == "flush":
                        st["flush"] = True
                except ValueError:
                    pass

    say({"stage": "loading", "info": model_dir.name})
    import numpy as np
    import sounddevice as sd
    import torch
    try:
        import gigaam
    except ImportError:  # пакет не установлен, но клон лежит в bin\GigaAM
        sys.path.insert(0, str(Path(__file__).with_name("bin") / "GigaAM"))
        import gigaam
    import torchaudio.functional as AF

    torch.set_num_threads(max(1, min(4, os.cpu_count() or 1)))
    cuda = torch.cuda.is_available()
    stream = gigaam.load_model(str(prepare_ckpt(model_dir)), fp16_encoder=cuda, device="cuda" if cuda else "cpu",
                               streaming=True, future_context_ms=CONTEXT_MS)
    # Голова raw (без пунктуации) не нужна: убираем её декодер, это почти вдвое дешевле на каждом пакете.
    # _decoders приватное поле GigaAMStreaming (gigaam/streaming.py), reset_state пересоздаёт по нему состояния.
    if "e2e" in stream._decoders:
        stream._decoders = {"e2e": stream._decoders["e2e"]}
        stream.reset_state()

    def feed(x, final=False):
        r = stream.flush() if final else stream.transcribe_partial(torch.from_numpy(x))
        r = r.get("e2e", next(iter(r.values()))) if isinstance(r, dict) else r
        return r.text

    device = resolve_device(sd, dev_name)
    try:  # микрофон сразу в 16 кГц, если драйвер умеет; иначе родная частота и пересчёт
        sd.check_input_settings(device=device, samplerate=SR, channels=1, dtype="int16")
        sr = SR
    except Exception:
        sr = int(sd.query_devices(device, "input")["default_samplerate"])
    q = queue.Queue(maxsize=200)
    drops = [0]

    def cb(indata, frames, t, status):
        try:
            q.put_nowait(bytes(indata))
        except queue.Full:
            drops[0] += 1

    open_until, prev, muted = 0.0, None, False
    active, text, last = False, "", ""
    part_t = lag_t = 0.0

    def drop():  # забыть недоговорённое: новое состояние стрима
        nonlocal active, text, last
        if active:
            stream.reset_state()
        active, text, last = False, "", ""

    with sd.RawInputStream(device=device, samplerate=sr, blocksize=sr // 10, dtype="int16", channels=1,
                           callback=cb):
        threading.Thread(target=commands, daemon=True).start()
        say({"stage": "ready", "info": model_dir.name,
             "mic": sd.query_devices(device if device is not None else sd.default.device[0])["name"]})
        while True:
            data = q.get()
            now = time.time()
            if (q.qsize() >= 10 or drops[0]) and now - lag_t > 5 and st["listen"]:
                lag_t = now
                say({"lag": round(q.qsize() / 10, 1), "drops": drops[0]})
                drops[0] = 0
            if st["flush"]:
                st["flush"] = False
                if active:
                    text += feed(None, final=True)
                    stream.reset_state()
                say({"flush": text.strip()})
                active, text, last = False, "", ""
            if st["reset"]:
                st["reset"] = False
                drop()
                open_until = 0.0
            if not st["listen"]:
                continue
            if now < st["mute_until"]:
                if not muted:
                    drop()
                    muted = True
                continue
            muted = False

            x = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            if sr != SR:
                x = AF.resample(torch.from_numpy(x), sr, SR).numpy()
            db = 20 * np.log10(float(np.sqrt(np.mean(x * x))) + 1e-9)
            was_open = now <= open_until
            prv, prev = prev, x
            if db >= gate_db(st["sens"]):
                open_until = now + TAIL
                if not was_open and prv is not None:
                    x = np.concatenate((prv, x))  # тихое начало слова
                active = True
            elif now > open_until:
                if active:  # пауза после речи: фраза закончена
                    text += feed(None, final=True)
                    stream.reset_state()
                    if text.strip():
                        say({"final": text.strip()})
                    active, text, last = False, "", ""
                continue  # тишина вне фразы в модель не идёт: процессор свободен
            elif not active:
                continue  # окно ещё открыто, но фразу сбросили (mute, listen): ждём новую речь
            text += feed(x)
            if q.empty() and now - part_t >= 0.2:
                part_t = now
                cur = text.strip()
                if cur and cur != last:
                    last = cur
                    say({"partial": cur})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        say({"stage": "error", "info": str(e)})
