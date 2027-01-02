@echo off
if not exist "%TEMP%\llama-slot-cache" mkdir "%TEMP%\llama-slot-cache"
llama-server -hf ggml-org/gemma-4-12B-it-GGUF:Q4_0 -c 4096 --port 8080 --parallel 1 --cache-ram 0 --slot-save-path "%TEMP%\llama-slot-cache/"
pause
