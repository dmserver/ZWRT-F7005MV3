@echo off
rem ---------------------------------------------------------------------------
rem  Keep this file PURE ASCII with CRLF line endings (enforced by .gitattributes).
rem  cmd.exe parses .bat files using the system code page (GBK/936 on Chinese
rem  Windows), so UTF-8 Chinese text here gets garbled, swallows line breaks and
rem  ends up as "'...' is not recognized as a command" errors. All Chinese text
rem  is printed by the Python scripts instead.
rem ---------------------------------------------------------------------------
setlocal
chcp 65001 >nul
title ZTE ZXHN F7005MV3 Full MTD Backup

rem Locate Python 3: "python" (may be the Microsoft Store stub) or the "py" launcher
set "PY=python"
%PY% --version >nul 2>&1
if errorlevel 1 set "PY=py -3"
%PY% --version >nul 2>&1
if errorlevel 1 goto :nopython

echo ============================================================
echo   ZTE ZXHN F7005MV3  Full MTD backup (SHA-256 verified)
echo ============================================================
echo.
%PY% -u "%~dp0scripts\backup_all_mtd.py" %*
set "RC=%errorlevel%"
echo.
pause
exit /b %RC%

:nopython
echo [ERROR] Python 3 not found. Please install it from https://www.python.org/downloads/
echo         and tick "Add python.exe to PATH" in the installer, then run this again.
pause
exit /b 1
