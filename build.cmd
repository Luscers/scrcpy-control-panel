@echo off
chcp 65001 >nul
title 打包 scrcpy 控制面板
cd /d "%~dp0"

echo ========================================
echo   打包 scrcpy 控制面板
echo ========================================
echo.

rem 虚拟环境建在仓库内，不碰系统 Python
set "VENV=%~dp0build-env"
set "VPY=%VENV%\Scripts\python.exe"

if not exist "%VPY%" (
    echo [1/4] 创建虚拟环境...
    python -m venv "%VENV%"
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败，请确认已安装 Python 3.10+ 并加入 PATH
        pause
        exit /b 1
    )
) else (
    echo [1/4] 虚拟环境已存在，跳过
)

echo.
echo [2/4] 安装依赖...
"%VPY%" -m pip install --quiet --disable-pip-version-check --upgrade pip
"%VPY%" -m pip install --quiet --disable-pip-version-check -r requirements.txt pyinstaller
if errorlevel 1 (
    echo [错误] 依赖安装失败
    pause
    exit /b 1
)

echo.
echo [3/4] 打包...
"%VPY%" -m PyInstaller ^
    --noconfirm --onefile --windowed ^
    --name "scrcpy控制面板" ^
    --icon "%~dp0icon.ico" ^
    --distpath "%~dp0dist" ^
    --workpath "%~dp0build" ^
    --specpath "%~dp0" ^
    --hidden-import pystray ^
    --hidden-import PIL ^
    --hidden-import PIL.Image ^
    --hidden-import PIL.ImageDraw ^
    "%~dp0panel.py"
if errorlevel 1 (
    echo [错误] 打包失败
    pause
    exit /b 1
)

echo.
echo [4/4] 完成
echo.
echo   产物: %~dp0dist\scrcpy控制面板.exe
echo.
pause
