@echo off
setlocal
cd /d "%~dp0"

echo [1/2] Building desktop app with PyInstaller...
".venv\Scripts\pyinstaller.exe" ^
  --noconfirm ^
  --clean ^
  --onedir ^
  --windowed ^
  --name Yuketang2API ^
  --collect-all playwright ^
  --collect-submodules uvicorn ^
  --hidden-import=fastapi ^
  --hidden-import=starlette ^
  --hidden-import=pydantic ^
  --hidden-import=httpx ^
  --hidden-import=anyio ^
  --hidden-import=sniffio ^
  --hidden-import=app_config ^
  --hidden-import=server ^
  --hidden-import=auto_login ^
  --hidden-import=tool_bridge ^
  gui_app.py

if errorlevel 1 (
    echo [ERROR] PyInstaller build failed!
    exit /b 1
)

set "MAKENSIS="
where makensis.exe >nul 2>nul && set "MAKENSIS=makensis.exe"
if not defined MAKENSIS if exist "%ProgramFiles(x86)%\NSIS\makensis.exe" set "MAKENSIS=%ProgramFiles(x86)%\NSIS\makensis.exe"
if not defined MAKENSIS if exist "D:\GCC\bin\makensis.exe" set "MAKENSIS=D:\GCC\bin\makensis.exe"

if not defined MAKENSIS (
    echo [ERROR] makensis.exe not found! Please install NSIS or add it to PATH.
    exit /b 1
)

echo [2/2] Building Windows installer with NSIS (%MAKENSIS%)...
"%MAKENSIS%" /INPUTCHARSET UTF8 installer.nsi
if errorlevel 1 (
    echo [ERROR] NSIS installer build failed!
    exit /b 1
)

echo.
echo [DONE] Installer ready: dist\Yuketang2API-Setup.exe
