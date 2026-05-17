@echo off
echo Starting Portfolio Tracker...
echo.
echo Make sure ANTHROPIC_API_KEY is set as an environment variable.
echo.
cd /d "%~dp0"
python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
