@echo off
setlocal
if not defined LOCALAPPDATA (
  echo LOCALAPPDATA is not set. 1>&2
  exit /b 1
)
set "SLOT_CACHE_DIR=%LOCALAPPDATA%\llama-slot-cache"
if not exist "%SLOT_CACHE_DIR%\." (
  mkdir "%SLOT_CACHE_DIR%" 2>nul
  if errorlevel 1 (
    if not exist "%SLOT_CACHE_DIR%\." (
      echo Could not create slot cache directory: "%SLOT_CACHE_DIR%" 1>&2
      exit /b 1
    )
  )
)
if not exist "%SLOT_CACHE_DIR%\." (
  echo Slot cache path is not a directory: "%SLOT_CACHE_DIR%" 1>&2
  exit /b 1
)
llama-server -hf ggml-org/gemma-4-12B-it-GGUF:Q4_0 -c 4096 --port 8080 --parallel 1 --cache-ram 0 --slot-save-path "%SLOT_CACHE_DIR%"
set "LLAMA_EXIT_CODE=%ERRORLEVEL%"
pause
exit /b %LLAMA_EXIT_CODE%
