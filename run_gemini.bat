@echo off
cd /d %~dp0
call .venv\Scripts\activate.bat
REM Force Google Translate web model to match CLI default ("advanced")
set "GT_MODEL=advanced"
REM Force Playwright (headed) so you can see the browser window
set "GT_ENGINE=browser"
set "GT_HEADLESS=0"
REM 启动时预热并打开标签页
set "GT_WARMUP=1"
set "GT_WARMUP_SL=en"
set "GT_WARMUP_TL=zh-CN"
set "GT_BROWSER_POOL_SIZE=5"
python app_gemini.py
pause
