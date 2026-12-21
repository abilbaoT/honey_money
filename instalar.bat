@echo off
setlocal EnableExtensions
chcp 65001 >nul

echo.
echo ============================================================
echo   Honey Money - Instalacion automatica para Windows
echo ============================================================
echo.

set "REPO_URL=git+https://github.com/abilbaoT/honey_money.git"
set "PYTHON_VER=3.12"
set "SCRIPT_DIR=%~dp0"
set "SOURCE=%REPO_URL%"

if exist "%SCRIPT_DIR%pyproject.toml" (
    if exist "%SCRIPT_DIR%src\cli.py" (
        set "SOURCE=%SCRIPT_DIR%"
        echo [1/3] Repositorio local detectado: se instalara desde esta carpeta.
    )
)
if "%SOURCE%"=="%REPO_URL%" (
    echo [1/3] Se instalara la ultima version desde GitHub.
)

set "UV_EXE="
where uv >nul 2>&1 && set "UV_EXE=uv"
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe"

if not defined UV_EXE (
    echo [2/3] Instalando uv ^(gestor ligero que descargara Python %PYTHON_VER% automaticamente^)...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    if errorlevel 1 (
        echo.
        echo [ERROR] No se pudo instalar uv automaticamente.
        echo Comprueba tu conexion a Internet o instalalo desde https://docs.astral.sh/uv/
        goto :fail
    )
    if exist "%USERPROFILE%\.local\bin\uv.exe" (
        set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
        set "PATH=%USERPROFILE%\.local\bin;%PATH%"
    ) else if exist "%USERPROFILE%\.cargo\bin\uv.exe" (
        set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe"
        set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
    ) else (
        set "UV_EXE=uv"
    )
) else (
    echo [2/3] uv ya esta disponible: %UV_EXE%
)

echo [3/3] Instalando Honey Money en un entorno aislado con Python %PYTHON_VER%...
"%UV_EXE%" tool install --python %PYTHON_VER% --force "%SOURCE%"
if errorlevel 1 (
    echo.
    echo [ERROR] Fallo la instalacion de Honey Money.
    echo Si instalas desde GitHub, asegurate de tener Git instalado ^(https://git-scm.com/^).
    goto :fail
)

"%UV_EXE%" tool update-shell >nul 2>&1

echo.
echo ============================================================
echo   Instalacion completada
echo ============================================================
echo.
echo Abre una nueva ventana de terminal ^(PowerShell o CMD^) y ejecuta:
echo.
echo   honey_money demo    ^(abre la app con datos de ejemplo^)
echo   honey_money ui      ^(abre tu espacio de trabajo en http://127.0.0.1:8000^)
echo.
echo Tus datos y cartera se guardaran en:
echo   %LOCALAPPDATA%\HoneyMoney\data
echo.
echo Para descargar datos reales de la SEC, crea el archivo:
echo   %LOCALAPPDATA%\HoneyMoney\.env
echo con la linea:
echo   SEC_USER_AGENT=TuNombre tu_correo@ejemplo.com
echo.
if not defined HONEY_MONEY_NO_PAUSE pause
exit /b 0

:fail
echo.
if not defined HONEY_MONEY_NO_PAUSE pause
exit /b 1
