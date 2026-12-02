@echo off
cd /d "%~dp0"
python -c "import PySide6, sounddevice, numpy, vosk, comtypes" 2>nul
if errorlevel 1 (
    echo Installing dependencies...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Install failed.
        pause
        exit /b 1
    )
)
start "" pythonw app.py
