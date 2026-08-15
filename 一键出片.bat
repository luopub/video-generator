@echo off
rem ============================================================
rem  One-click video pipeline launcher
rem  1) Drag a storyboard HTML onto this file -> render that product.
rem  2) Double-click with no args -> render all boards in BOARDS_DIR.
rem  Output videos go to the "outputs" folder next to this file.
rem ============================================================
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---- edit this to your storyboard folder ----
set "BOARDS_DIR=D:\boards"

rem ---- optional: set this to choose where final videos are saved ----
rem ---- leave empty to use the "outputs" folder next to this file ----
set "OUTPUT_DIR="

rem ---- locate python (prefer the project venv created by uv) ----
set "RUN="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "RUN=%~dp0.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if not errorlevel 1 (
        set "RUN=python"
    ) else (
        where py >nul 2>nul
        if not errorlevel 1 (
            set "RUN=py -3"
        )
    )
)
if not defined RUN (
    echo [ERROR] Python not found. Please install Python 3 and tick "Add to PATH".
    pause
    exit /b 1
)

if not "%~1"=="" (
    echo [INFO] Processing: %*
    if not "%OUTPUT_DIR%"=="" (
        echo [INFO] Output folder: %OUTPUT_DIR%
        %RUN% batch_video_pipeline.py %* --output-dir "%OUTPUT_DIR%"
    ) else (
        %RUN% batch_video_pipeline.py %*
    )
) else (
    if exist "%BOARDS_DIR%" (
        echo [INFO] Batch processing boards folder: %BOARDS_DIR%
        if not "%OUTPUT_DIR%"=="" (
            echo [INFO] Output folder: %OUTPUT_DIR%
            %RUN% batch_video_pipeline.py "%BOARDS_DIR%" --output-dir "%OUTPUT_DIR%"
        ) else (
            %RUN% batch_video_pipeline.py "%BOARDS_DIR%"
        )
    ) else (
        echo [WARN] Boards folder not found: %BOARDS_DIR%
        echo [WARN] This launcher looks for storyboards in that folder by default.
        echo [WARN] Two ways to use it:
        echo [WARN]   Option 1: drag a storyboard HTML file onto this .bat icon.
        echo [WARN]   Option 2: edit this file and change BOARDS_DIR.
    )
)

echo.
echo Done. Output videos are in the "outputs" folder.
echo If you have not configured an API key, the script will ask you to type it now.
pause
endlocal
