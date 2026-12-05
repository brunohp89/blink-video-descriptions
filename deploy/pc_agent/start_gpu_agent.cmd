@echo off
rem Starts the GPU status agent from the repository root.
rem Put a shortcut to this file in shell:startup to run it at login.
cd /d "%~dp0..\.."
uv run python -m blink_describer.gpu_agent
