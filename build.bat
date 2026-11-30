@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
    py -3.12 -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt "pyinstaller>=6,<7" || exit /b 1
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean BiliDL.spec || exit /b 1
echo Built dist\BiliDL.exe
