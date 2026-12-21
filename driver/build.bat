@echo off
rem Build kmem6.sys with MSVC Build Tools (x64). No WDK required: only ntoskrnl imports.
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

lib /nologo /def:ntoskrnl6.def /machine:x64 /out:ntoskrnl6.lib || exit /b 1
cl /nologo /c /O2 /GS- /Gs- /Oi /std:c11 /D_CRT_SECURE_NO_WARNINGS /D_WIN64 /DAMD64 kmem6.c || exit /b 1
ml64 /nologo /c chkstk.asm || exit /b 1
link /nologo /DRIVER /SUBSYSTEM:NATIVE /ENTRY:DriverEntry /NODEFAULTLIB /OUT:kmem6.sys kmem6.obj chkstk.obj ntoskrnl6.lib || exit /b 1
echo BUILD_OK
