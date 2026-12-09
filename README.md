# VoiceDetector

Программа для Windows в трее: контроль громкости голоса, напоминания, анти-AFK и голосовой помощник на локальной модели (Vosk, llama-server, Silero). Помощник ищет в интернете (встроенный браузер Obscura, без окна), открывает сайты и программы, управляет музыкой и видео, громкостью, микрофоном, Wi-Fi, яркостью и экраном.

Запуск (Python 3.10+): `run.bat`, сам поставит зависимости. Вручную: `pip install -r requirements.txt`, потом `pythonw app.py` (`--tray` сразу в трей).

`bin\` (llama.cpp) и `models\` (Vosk) в git не входят. Браузер Obscura для Windows лежит в `tools\obscura` и входит в git. Подробности по всем частям лежат в `.claude/skills/`, начинать с `vd-architecture`.
