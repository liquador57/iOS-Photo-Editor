@echo off
python -c "import rawpy, numpy, PIL" 2>nul
if errorlevel 1 (
  echo Something is missing. Install Python, then run this in the editor's folder:
  echo   pip install -r requirements.txt
  pause
  exit /b 1
)
start "" pythonw "%~dp0server.py"
