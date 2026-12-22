@echo off
rem Build kmem7.sys with MSVC Build Tools (x64). No WDK required: only ntoskrnl imports.
rem Rotates the object tag + DACL (gen_tag.py writes kmem_tag.h here and kmem_tag.py
rem one level up) - the Python client must be used from the same build.
setlocal
cd /d "%~dp0"

set "VSDIR="
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
    for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSDIR=%%i"
)
if not defined VSDIR (
    if exist "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat" set "VSDIR=C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools"
)
if not defined VSDIR (
    echo Could not find Visual Studio Build Tools. Install the C++ x64 workload.
    exit /b 1
)
call "%VSDIR%\VC\Auxiliary\Build\vcvars64.bat" >nul || exit /b 1

set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% ..\gen_tag.py || exit /b 1

lib /nologo /def:ntoskrnl7.def /machine:x64 /out:ntoskrnl7.lib || exit /b 1
cl /nologo /c /O2 /GS- /Gs- /Oi /std:c11 /D_CRT_SECURE_NO_WARNINGS /D_WIN64 /DAMD64 kmem7.c || exit /b 1
ml64 /nologo /c chkstk.asm || exit /b 1
link /nologo /DRIVER /SUBSYSTEM:NATIVE /ENTRY:DriverEntry /NODEFAULTLIB /OUT:kmem7.sys kmem7.obj chkstk.obj ntoskrnl7.lib || exit /b 1
%PY% patch_pe.py kmem7.sys || exit /b 1
echo BUILD_OK
