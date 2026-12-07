@echo off
setlocal
cd /d "%~dp0"
title Anderson Biblioteca - Local
set DATABASE_MODE=local
set COOKIE_SECURE=false
set FLASK_DEBUG=true

echo.
echo ============================================
echo       ANDERSON BIBLIOTECA CBTIS 272
echo ============================================
echo.
where py >nul 2>&1
if errorlevel 1 (
  echo ERROR: No se encontro Python Launcher (py).
  echo Instala Python 3.12 y vuelve a intentarlo.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creando entorno virtual...
  py -m venv .venv
  if errorlevel 1 goto error
) else (
  echo [1/3] Entorno virtual encontrado.
)
if not exist ".env" (
  echo [2/3] Creando .env desde .env.example...
  copy /Y ".env.example" ".env" >nul
) else (
  echo [2/3] Conservando .env existente.
)
echo [3/3] Instalando dependencias...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto error
echo.
echo Abriendo http://127.0.0.1:5000
echo Modo local SQLite - no se necesita MongoDB Atlas.
echo Admin de prueba: brocoly / 4
echo Los datos se guardan en instance\biblioteca.local.sqlite3
echo.
".venv\Scripts\python.exe" app.py
goto end
:error
echo.
echo No se pudo preparar el entorno. Revisa el mensaje anterior.
pause
:end
endlocal
