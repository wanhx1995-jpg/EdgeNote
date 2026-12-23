@echo off
chcp 65001 >nul
title EdgeNote 一键打包成 Windows EXE

echo ==========================================
echo   EdgeNote Windows EXE 自动打包工具
echo ==========================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先到 https://www.python.org/downloads/ 下载安装 Python 3.10+
    echo 安装时请务必勾选 "Add Python to PATH"！
    echo.
    pause
    exit /b 1
)

echo [1/3] 正在安装运行依赖 (PySide6, requests, pyinstaller)...
python -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
python -m pip install -r requirements.txt pyinstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
if %errorlevel% neq 0 (
    echo [错误] 依赖安装失败，请检查网络连接后重试。
    pause
    exit /b 1
)

echo.
echo [2/3] 正在打包生成独立无黑框 EdgeNote.exe（约需 1-2 分钟）...
python -m PyInstaller --noconsole --onefile --clean --name EdgeNote edge_note.py
if %errorlevel% neq 0 (
    echo [错误] 打包失败。
    pause
    exit /b 1
)

echo.
echo [3/3] 打包完成！文件位置：dist\EdgeNote.exe
echo 即将自动打开所在目录，双击 EdgeNote.exe 即可使用！
explorer dist
pause
