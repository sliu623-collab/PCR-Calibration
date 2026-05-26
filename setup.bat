@echo off
chcp 65001 >nul
title PCR校准系统 - 安装

echo ============================================
echo   PCR仪温度校准系统 - 环境安装
echo   Windows 10/11 64位
echo ============================================
echo.

:: 检查Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 未找到 Python，请安装 Python 3.10+
    pause
    exit /b 1
)

echo [1/3] 升级 pip...
python -m pip install --upgrade pip

echo.
echo [2/3] 安装依赖包...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [错误] 依赖安装失败
    pause
    exit /b 1
)

echo.
echo [3/3] 初始化数据库...
python -c "from src.database.models import init_db; init_db(); print('数据库已初始化')"

echo.
echo ============================================
echo   安装完成!
echo.
echo   启动程序: python main.py
echo   运行测试: python tests\test_engine.py
echo ============================================
pause
