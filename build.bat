@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    py -3.12 -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt "pyinstaller>=6,<7" || exit /b 1
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean BiliDL.spec || exit /b 1
if exist dist\BiliDL-portable.zip del /q dist\BiliDL-portable.zip
powershell -NoProfile -ExecutionPolicy Bypass -Command "Compress-Archive -Path 'dist\BiliDL\*' -DestinationPath 'dist\BiliDL-portable.zip' -CompressionLevel Optimal" || exit /b 1
echo Built dist\BiliDL\BiliDL.exe and dist\BiliDL-portable.zip
