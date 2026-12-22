@echo off
rem ROB RUN overlay launcher: pythonw (no console window), runs a fresh copy
rem from a neutral per-user cache directory under a generic file name
rem ("app.py") so the command line / working directory carry no cheat names.
setlocal
set "HERE=%~dp0"
set "RUN=%LOCALAPPDATA%\Microsoft\Windows\Caches"
if not exist "%RUN%" mkdir "%RUN%"
for %%f in (reader.py krw.py kmem_client.py kmem_tag.py) do copy /Y /B "%HERE%%%f" "%RUN%\%%f" >nul
copy /Y /B "%HERE%esp_gdi.py" "%RUN%\app.py" >nul
if exist "%HERE%entry.json" copy /Y /B "%HERE%entry.json" "%RUN%\entry.json" >nul
cd /d "%RUN%"
set "PYW=pythonw"
where pythonw >nul 2>nul || set "PYW=python"
start "" /b %PYW% app.py --fov 60 --fps 120 %* > "%HERE%esp.log" 2>&1
echo overlay started (log: %HERE%esp.log)
