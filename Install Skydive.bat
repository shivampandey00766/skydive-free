@echo off
title Antigravity Skydive Setup
echo Installing universal "skydive" command...
python "%~dp0src\cli.py" install-shim
echo.
echo Checking Skydive health...
python "%~dp0src\cli.py" doctor
echo.
echo Opening "Connect Coding Agents" window...
start "" pythonw "%~dp0src\connect_ui.py"
exit /b 0
