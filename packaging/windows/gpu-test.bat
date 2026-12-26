@echo off
rem Local AI check: which GPU llama.cpp sees, then for each model here whether it fits whole on the GPU and how fast
rem it writes. Works in llm\ (CUDA) and llm\vulkan\ (Vulkan; the models are one folder up).
set "H=%~dp0"
set "D=%~dp0"
if not exist "%D%*.gguf" set "D=%~dp0..\"
echo === GPU list ===
"%H%llama-server.exe" --list-devices
for %%f in ("%D%*.gguf") do call :one "%%~ff" "%%~nxf"
echo.
pause
goto :eof

:one
echo %~2| findstr /i /b "mmproj" >nul && goto :eof
echo.
echo === %~2 ===
echo -- fit: "-ngl -1" = the whole model on the GPU, a number = that many layers on the GPU, the rest on the CPU --
"%H%llama-fit-params.exe" -m %1 -c 8192 -np 2 -fitt 512 2>nul
echo -- speed (1-2 min): tg128 = words (tokens) per second when writing, pp512 = when reading --
"%H%llama-bench.exe" -m %1 -fitt 512 -p 512 -n 128
goto :eof
