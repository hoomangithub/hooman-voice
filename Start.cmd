@echo off
setlocal
pushd "%~dp0" || goto failed
if not exist ".venv\Scripts\pythonw.exe" goto setup
for %%F in ("runtime\gpu-probe.exe" "runtime\whisper\cpu\whisper-server.exe" "runtime\whisper\vulkan\whisper-server.exe" "runtime\llama\cpu\llama-server.exe" "runtime\llama\vulkan\llama-server.exe") do if not exist "%%~F" goto setup
goto launch

:setup
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup.ps1" -InstallLocalSdk
if errorlevel 1 goto failed

:launch
start "" ".venv\Scripts\pythonw.exe" -m hooman_voice
if errorlevel 1 goto failed
popd
exit /b 0

:failed
echo Hooman Voice setup or launch failed. See the error above.
pause
exit /b 1
