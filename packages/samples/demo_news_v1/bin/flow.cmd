@echo off
setlocal
set "PKG_DIR=%~dp0.."
set "PYTHONPATH=%PKG_DIR%\src"
python -m runner.cli %* --package "%PKG_DIR%"
exit /b %ERRORLEVEL%
