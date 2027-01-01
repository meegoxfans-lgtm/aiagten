@echo off
REM ============================================================
REM  Local AI Stack - one-click startup
REM  1) llama-server : OpenAI-compatible API on port 8081
REM     (serves MiniCPM5-2B locally)
REM  2) new-agten    : chat app on port 8000
REM  Usage: double-click this file, or run: start-all.bat
REM ============================================================

set MODEL=D:\ai-models\models\MiniCPM5-2B-Q4_K_M.gguf
set LLAMA=D:\ai-models\llama.cpp\llama-server.exe
set APP_DIR=D:\langai\new-agten

echo.
echo === Local AI Stack Startup ===

REM ---------- Step 1: llama-server (port 8081) ----------
netstat -ano | findstr ":8081" | findstr "LISTENING" >nul
if not errorlevel 1 (
    echo [SKIP] llama-server already running on port 8081
    goto llama_done
)
echo [START] llama-server (MiniCPM5-2B, port 8081) ...
start "llama-server" cmd /k "%LLAMA%" -m "%MODEL%" --host 127.0.0.1 --port 8081 --ctx-size 4096
echo [WAIT]  loading model, please wait ...
:wait_model
timeout /t 3 >nul
curl -s -m 2 http://127.0.0.1:8081/v1/models >nul 2>nul
if errorlevel 1 goto wait_model
echo [OK]    llama-server ready
:llama_done

REM ---------- Step 2: new-agten app (port 8000) ----------
netstat -ano | findstr ":8000" | findstr "LISTENING" >nul
if not errorlevel 1 (
    echo [SKIP] app already running on port 8000
    goto app_done
)
echo [START] new-agten app (port 8000) ...
start "new-agten" cmd /k "cd /d %APP_DIR% && python app.py"
echo [WAIT]  starting app ...
:wait_app
timeout /t 2 >nul
curl -s -m 2 http://127.0.0.1:8000/api/health >nul 2>nul
if errorlevel 1 goto wait_app
echo [OK]    app ready
:app_done

echo.
echo ============================================================
echo   All services started!
echo   Open http://localhost:8000  in your browser
echo   Tip: switch model in the top-left button (local/cloud)
echo   Close the two cmd windows to stop the services.
echo ============================================================
pause
