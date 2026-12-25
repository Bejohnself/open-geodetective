@echo off
setlocal
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

set "APP=%~dp0app.py"
set "PY="
set "RESTART="
set "PY_HINT="

call :find_python
if not defined PY goto :nopython
goto :run

:find_python
if defined PY_HINT if exist "%PY_HINT%" set "PY=%PY_HINT%"
if defined PY goto :found
for /f "delims=" %%i in ('where python 2^>nul') do (set "PY=%%i" & goto :found)
if defined PY goto :found
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python39\python.exe"
    "C:\Python313\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
    "C:\Python310\python.exe"
    "C:\Python39\python.exe"
    "C:\Anaconda3\python.exe"
    "C:\ProgramData\Anaconda3\python.exe"
    "%USERPROFILE%\anaconda3\python.exe"
    "%USERPROFILE%\miniconda3\python.exe"
    "D:\Anaconda3\python.exe"
) do (if not defined PY if exist %%~P set "PY=%%~P")
if defined PY goto :found
for /f "delims=" %%i in ('where py 2^>nul') do (set "PY=%%i" & goto :found)
exit /b 0

:found
echo   [python] %PY%
exit /b 0

:nopython
echo.
echo   [ERROR] Python not found.
echo.
echo   1. Install Python 3.9+ from python.org, or
echo   2. Edit the PY path at the top of this file.
echo.
pause
exit /b 1

:run
echo.
echo   GeoDetective launcher
echo   python: %PY%
echo   app   : %APP%
echo.
"%PY%" -u "%APP%" %* %RESTART%
set "CODE=%ERRORLEVEL%"

echo.
echo   Server stopped.
set "AGAIN="
set /p "AGAIN=Restart? [r] reload, any other key exits: "
if /i "%AGAIN%"=="r" (
    set "RESTART=--no-browser"
    goto :run
)
exit /b %CODE%
