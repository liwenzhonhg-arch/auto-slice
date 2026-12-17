@echo off
chcp 65001 >nul
title 检测这台电脑能不能用
echo ==================================================
echo   请把这个窗口截图发给负责人（Win+Shift+S 截图）
echo ==================================================
echo.
echo [显卡]
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>nul
if errorlevel 1 (
    echo 没有检测到 NVIDIA 显卡（或没装显卡驱动）。
    echo 这台电脑上看到的显卡是：
    powershell -NoProfile -Command "Get-CimInstance Win32_VideoController | ForEach-Object { '  ' + $_.Name }"
)
echo.
echo [内存]
powershell -NoProfile -Command "'  共 ' + [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB) + ' GB'"
echo.
echo [硬盘剩余空间]
powershell -NoProfile -Command "Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Used -ne $null } | ForEach-Object { '  ' + $_.Name + ' 盘剩余 ' + [math]::Round($_.Free/1GB) + ' GB' }"
echo.
echo [是否已装好的软件]
where ffmpeg >nul 2>nul && (echo   ffmpeg：已装) || (echo   ffmpeg：没装)
where python >nul 2>nul && (echo   Python：已装) || (echo   Python：没装)
where ollama >nul 2>nul && (echo   Ollama：已装) || (echo   Ollama：没装)
echo.
echo ==================================================
echo   说明：需要 NVIDIA 显卡，且显存在 8GB 左右或以上。
echo ==================================================
echo.
pause
