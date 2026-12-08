@echo off
@rem SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
@rem SPDX-License-Identifier: GPL-3.0-or-later
setlocal
cd /d "%~dp0"

set "CSC_EXE=C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC_EXE%" (
    echo Error: .NET Framework C# compiler not found at %CSC_EXE%
    exit /b 1
)

echo Compiling Nicotine+.exe (GUI launcher)...
"%CSC_EXE%" /nologo /target:winexe /optimize+ /win32icon:"build-aux\windows\icon.ico" /out:"Nicotine+.exe" "tools\NicotineLauncher.cs"
if %ERRORLEVEL% neq 0 (
    echo Failed to compile Nicotine+.exe
    exit /b %ERRORLEVEL%
)

echo Compiling nicotine.exe (Console/CLI launcher)...
"%CSC_EXE%" /nologo /target:exe /optimize+ /win32icon:"build-aux\windows\icon.ico" /out:"nicotine.exe" "tools\NicotineLauncher.cs"
if %ERRORLEVEL% neq 0 (
    echo Failed to compile nicotine.exe
    exit /b %ERRORLEVEL%
)

echo.
echo Successfully built Nicotine+.exe and nicotine.exe in root directory.
