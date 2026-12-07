@echo off
chcp 65001 >nul
cd /d D:\bofangqi
python player.py
if errorlevel 1 pause
