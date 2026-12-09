@echo off
rem Starts the GPU status agent from the repository root.
rem One-off run in a console window. To start it hidden at every logon use
rem install_autostart.ps1 in this folder instead.
cd /d "%~dp0..\.."
uv run python -m blink_describer.gpu_agent
