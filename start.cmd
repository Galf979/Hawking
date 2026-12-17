@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "VENV=%~dp0.venv"
if exist "%VENV%\Lib\site-packages\cryptography\__init__.py" if exist "%VENV%\Scripts\pythonw.exe" if exist "%VENV%\Lib\site-packages\comtypes\__init__.py" if exist "%VENV%\Lib\site-packages\vosk\__init__.py" if exist "%VENV%\Lib\site-packages\xlsxwriter\__init__.py" if exist "%VENV%\Lib\site-packages\httpx\__init__.py" if exist "%VENV%\Lib\site-packages\sherpa_onnx\__init__.py" if exist "%VENV%\Lib\site-packages\winrt\windows\media\ocr\__init__.py" goto boot
where uv.exe >nul 2>&1
if errorlevel 1 goto standard
if not exist "%VENV%\Scripts\python.exe" uv venv "%VENV%" --python 3.11 || goto failed
uv pip install --python "%VENV%\Scripts\python.exe" -r requirements.txt || goto failed
goto boot
:standard
if not exist "%VENV%\Scripts\python.exe" python -m venv "%VENV%" || goto failed
"%VENV%\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
:boot
if /I "%~1"=="--import-keys" (
  "%VENV%\Scripts\python.exe" -B restore_keys.py
  pause
  exit /b
)
if /I "%~1"=="--realtime" (
  start "" "%VENV%\Scripts\pythonw.exe" "%~dp0main.py" --planner-profile realtime --show-controls
  exit /b 0
)
if /I "%~1"=="--deepseek" (
  start "" "%VENV%\Scripts\pythonw.exe" "%~dp0main.py" --planner-profile deepseek --background-pointer --show-controls
  exit /b 0
)
if /I "%~1"=="--qwen" (
  start "" "%VENV%\Scripts\pythonw.exe" "%~dp0main.py" --qwen --background-pointer
  exit /b 0
)
if /I "%~1"=="--setup-qwen" (
  "%VENV%\Scripts\python.exe" -B -m galfdesk.qwen_setup
  pause
  exit /b
)
start "" "%VENV%\Scripts\pythonw.exe" "%~dp0main.py"
exit /b 0
:failed
echo Setup failed. Check Python 3.11 and your network, then reinstall requirements.txt.
pause
exit /b 1
