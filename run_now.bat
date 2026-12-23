@echo off
chcp 65001 >nul
where python >nul 2>nul
if %errorlevel% neq 0 (
    echo 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
)
python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
start "" pythonw edge_note.py
