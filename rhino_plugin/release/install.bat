@echo off
rem Dreihoch Metaverse - Rhino plug-in installer.
rem Installs the package from the "package" folder next to this file into every Rhino (9, 8, 7) found on this computer.
setlocal
set "HERE=%~dp0"
set "SRC=%HERE%package"
set FOUND=0

if not exist "%SRC%\*.yak" (
  echo Package not found: "%SRC%"
  echo Please extract the whole ZIP first, then run install.bat from the extracted folder.
  goto :end
)

for %%V in (9 8 7) do call :one %%V

if "%FOUND%"=="0" (
  echo No Rhino 7, 8 or 9 found under "%ProgramFiles%".
) else (
  echo.
  echo Done. Start Rhino again and type:  Publish
)
goto :end

:one
set "YAK=%ProgramFiles%\Rhino %1\System\Yak.exe"
if not exist "%YAK%" goto :eof
set FOUND=1
echo.
echo === Rhino %1 ===
"%YAK%" install --source="%SRC%" dreihoch-metaverse
goto :eof

:end
echo.
pause
