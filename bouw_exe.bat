@echo off
rem Bouwt dist\Debatclub.exe. Alleen nodig als je de exe zelf wilt maken.
cd /d "%~dp0"
if not exist .bouw\Scripts\python.exe python -m venv .bouw || goto fout
.bouw\Scripts\python -m pip install --disable-pip-version-check -q numpy sounddevice faster-whisper pyinstaller || goto fout
.bouw\Scripts\pyinstaller --noconfirm --clean --onefile --console --name Debatclub --icon debatclub.ico ^
  --exclude-module onnxruntime --exclude-module tkinter ^
  --collect-data faster_whisper --collect-binaries ctranslate2 ^
  debatclub.py || goto fout
echo.
echo Klaar: dist\Debatclub.exe
pause
exit /b 0
:fout
echo Bouwen mislukt.
pause
exit /b 1
