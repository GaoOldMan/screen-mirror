@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
title ScreenMirror - PC Receiver

cd /d "%~dp0pc-receiver"
if not exist main.py (
    echo.
    echo [ERROR] main.py not found in: %CD%
    echo         Put this script in the screen-mirror root folder.
    pause
    exit /b 2
)

where python >nul 2>nul
if errorlevel 1 (
    echo.
    echo [ERROR] Python not found on PATH.
    echo         Install Python 3.8+ and tick "Add python.exe to PATH".
    echo         https://www.python.org/downloads/
    pause
    exit /b 1
)

echo [1/2] Checking environment...
python preflight.py %*
set "RC=!ERRORLEVEL!"
if "!RC!"=="0" goto run
if "!RC!"=="1" goto fix_deps
if "!RC!"=="3" goto fix_gui
goto fail_other

:fix_deps
echo.
echo [2/2] Installing required packages, 1-3 min, Aliyun mirror...
python -m pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
if errorlevel 1 goto fail_install
goto recheck

:fix_gui
echo.
echo [2/2] OpenCV has NO window support ^(headless build^). Fixing...
python -m pip install -U opencv-python -i https://mirrors.aliyun.com/pypi/simple/
if errorlevel 1 goto fail_install
echo [2/2] Installing zeroconf for auto-discovery...
python -m pip install -U zeroconf -i https://mirrors.aliyun.com/pypi/simple/
goto recheck

:recheck
echo.
echo [3/3] Re-checking...
python preflight.py %*
set "RC=!ERRORLEVEL!"
if "!RC!"=="0" goto run
echo.
echo [ERROR] Still not usable after auto-repair. Exit code !RC!
goto fail_install

:fail_other
echo.
echo [ERROR] Environment check returned unexpected code !RC!
pause
exit /b !RC!

:fail_install
echo.
echo Run these two commands manually, then start again:
echo     python -m pip install -r requirements.txt
echo     python -m pip install -U opencv-python zeroconf
echo.
pause
exit /b 1

:run
echo.
echo ============================================================
echo   Receiver is ready. Connect your phone to the IP below.
echo   Keys: q=quit   +/-=quality   f=frame rate
echo   No window needed? run: start.bat --headless
echo ============================================================
echo.
python -u main.py %*
set "RC=!ERRORLEVEL!"
echo.
echo [EXIT] Receiver stopped. Exit code: !RC!
if not "!RC!"=="0" (
    echo.
    echo [HINT] 3 = OpenCV has no window support
    echo        1 = port in use or python error ^(see lines above^)
    echo        4 = display window failed to start
    echo        Fallback: start.bat --headless
)
pause
exit /b !RC!
