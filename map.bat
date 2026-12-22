@echo off
rem Map driver\kmem7.sys with kdmapper in --indPages mode.
rem The game MUST be closed (EAC blocks kdmapper with 0xc0000022 while it runs).
cd /d "%~dp0"
tasklist /FI "IMAGENAME eq ROB RUN.exe" 2>nul | find /I "ROB RUN.exe" >nul
if not errorlevel 1 (
    echo ROB RUN.exe is running - close the game before mapping.
    pause
    exit /b 1
)
if not exist "driver\kmem7.sys" (
    echo driver\kmem7.sys not found - run driver\build.bat first.
    pause
    exit /b 1
)
tools\kdmapper.exe --indPages driver\kmem7.sys
pause
