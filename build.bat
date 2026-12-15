@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================
echo   寻仙自动副本助手 - 一键打包脚本
echo ============================================
echo.

echo [1/6] 查找可用的 Python 3.10+ ...
set "PY="
for %%C in ("py -3" "python") do (
    if not defined PY (
        %%~C -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY=%%~C"
    )
)
if not defined PY (
    for %%P in ("%LOCALAPPDATA%\Programs\Python\Python312\python.exe" "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" "%ProgramFiles%\Python312\python.exe" "%ProgramFiles%\Python311\python.exe") do (
        if not defined PY (
            if exist %%P (
                %%~P -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
                if not errorlevel 1 set "PY=%%~P"
            )
        )
    )
)
if not defined PY (
    echo [错误] 未找到 Python 3.10 以上版本。
    echo        如需安装，可运行：winget install Python.Python.3.12
    if /i not "%~1"=="--auto" pause
    exit /b 1
)
echo     使用解释器：%PY%

echo [2/6] 检查依赖...
%PY% -c "import PySide6, cv2, numpy, mss, windows_capture, win32api, PyInstaller, wx_ocr; from importlib.metadata import version; assert version('windows-capture') == '2.0.1'" 2>nul
if errorlevel 1 (
    echo [提示] 缺少依赖，正在安装 requirements.txt ...
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络后重试。
if /i not "%~1"=="--auto" pause
        exit /b 1
    )
)

echo [3/6] 保留你在程序里调好的配置与素材，并清理旧产物...
rem 只在 dist 里的配置/图片比工程目录更新时才回同步，避免覆盖手工修正的值
if exist "dist\自动副本助手\config\config.json" xcopy /Y /D "dist\自动副本助手\config\config.json" "config\" >nul
if exist "dist\自动副本助手\images" if exist "images" xcopy /E /I /Y /D "dist\自动副本助手\images" "images" >nul
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [4/6] 使用 PyInstaller 打包（窗口模式，单目录）...
%PY% -m PyInstaller --noconfirm --clean --windowed --onedir ^
    --name 自动副本助手 ^
    --paths source ^
    --hidden-import win32timezone ^
    --hidden-import windows_capture.windows_capture ^
    --collect-all wx_ocr ^
    --collect-submodules google.protobuf ^
    --exclude-module PySide6.QtWebEngineCore ^
    --exclude-module PySide6.QtWebEngineWidgets ^
    --exclude-module PySide6.QtWebChannel ^
    --exclude-module PySide6.QtQml ^
    --exclude-module PySide6.QtQuick ^
    --exclude-module PySide6.QtQuick3D ^
    --exclude-module PySide6.QtQuickWidgets ^
    --exclude-module PySide6.Qt3DCore ^
    --exclude-module PySide6.QtCharts ^
    --exclude-module PySide6.QtDataVisualization ^
    --exclude-module PySide6.QtMultimedia ^
    --exclude-module PySide6.QtMultimediaWidgets ^
    --exclude-module PySide6.QtPdf ^
    --exclude-module PySide6.QtPdfWidgets ^
    --exclude-module PySide6.QtDesigner ^
    --exclude-module PySide6.QtUiTools ^
    --exclude-module tkinter ^
    source\main.py
if errorlevel 1 (
    echo [错误] 打包失败，请查看上方日志。
if /i not "%~1"=="--auto" pause
    exit /b 1
)

echo [5/6] 复制识图素材与说明文件...
if not exist "dist\自动副本助手\images" mkdir "dist\自动副本助手\images"
if not exist "dist\自动副本助手\config" mkdir "dist\自动副本助手\config"
if not exist "dist\自动副本助手\logs" mkdir "dist\自动副本助手\logs"
if not exist "dist\自动副本助手\screenshots" mkdir "dist\自动副本助手\screenshots"

rem dist 的配置与素材已在打包前回同步到工程目录，这里直接分发
xcopy /E /I /Y /D images "dist\自动副本助手\images" >nul
if exist "config\config.json" copy /Y "config\config.json" "dist\自动副本助手\config\" >nul
if exist "使用说明.txt" copy /Y "使用说明.txt" "dist\自动副本助手\" >nul
if exist "requirements.txt" copy /Y "requirements.txt" "dist\自动副本助手\" >nul

echo [6/6] 同步到运行目录（脚本）...
rem 运行目录固定为本目录同级的「脚本」，config/logs/screenshots 保留现场不覆盖
set "RUNDIR=%~dp0..\脚本"
if not exist "%RUNDIR%" (
    echo     未找到运行目录：%RUNDIR%，已跳过同步
    goto :finished
)
robocopy "dist\自动副本助手" "%RUNDIR%" /E /XD config logs screenshots images /NFL /NDL /NJH /NJS /R:1 /W:1 >nul
if errorlevel 8 (
    echo [错误] 同步失败，多为程序正在运行占用了文件。
    echo        请先关闭「自动副本助手.exe」，再重新运行本脚本。
    goto :finished
)
if not exist "%RUNDIR%\images" mkdir "%RUNDIR%\images"
rem 素材用 /D 只覆盖更旧的文件，避免冲掉你在运行目录里新抓/新裁的图
xcopy /E /I /Y /D "images" "%RUNDIR%\images" >nul
if exist "使用说明.txt" copy /Y "使用说明.txt" "%RUNDIR%\" >nul
if exist "requirements.txt" copy /Y "requirements.txt" "%RUNDIR%\" >nul
echo     已同步到：%RUNDIR%
:finished

echo.
echo ============================================
echo   打包完成！
echo   输出目录：%~dp0dist\自动副本助手
echo   可执行文件：dist\自动副本助手\自动副本助手.exe
echo   运行目录：%~dp0..\脚本（配置、日志、截图保留）
echo ============================================
if /i not "%~1"=="--auto" pause
