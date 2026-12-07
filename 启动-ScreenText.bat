@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" screentext.py
  goto :eof
)
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw screentext.py
) else (
  echo 未找到 Python，请先安装 Python 3.9+ 并执行：
  echo   python -m pip install -r requirements.txt
  pause
)
