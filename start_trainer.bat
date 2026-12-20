@echo off
rem Starts the trainer and starts it again if it ever stops
cd /d "%~dp0"
:loop
python gold_ml_trainer.py
echo Stopped. Starting again in 60 seconds...
timeout /t 60 /nobreak >nul
goto loop
