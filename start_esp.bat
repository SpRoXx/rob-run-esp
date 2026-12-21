@echo off
rem ROB RUN external ESP - GDI overlay launcher
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% esp_gdi.py --fov 60 --fps 120 %*
pause
