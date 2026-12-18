@echo off
setlocal
cd /d "%~dp0"

set "EDGEBOT_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%EDGEBOT_PYTHON%" (
    set "BASE_PY="
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3.13 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 13) else 1)" >nul 2>nul
        if not errorlevel 1 set "BASE_PY=py -3.13"
    )
    if not defined BASE_PY (
        where python >nul 2>nul
        if not errorlevel 1 (
            python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 13) else 1)" >nul 2>nul
            if not errorlevel 1 set "BASE_PY=python"
        )
    )
    if not defined BASE_PY (
        echo Python 3.13 ou superior nao foi localizado. Instale Python 3.13+ e tente novamente.
        goto :failed
    )
    echo Criando ambiente local .venv...
    %BASE_PY% -m venv .venv
    if errorlevel 1 (
        echo Nao foi possivel criar .venv. Confirme a instalacao do Python 3.13+.
        goto :failed
    )
)

"%EDGEBOT_PYTHON%" -c "import pydantic, pypdf, websockets, mcp" >nul 2>nul
if errorlevel 1 (
    echo Instalando dependencias fixadas do EdgeBot...
    "%EDGEBOT_PYTHON%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Falha ao instalar dependencias. Verifique a conexao de rede e tente novamente.
        goto :failed
    )
)

"%EDGEBOT_PYTHON%" edgebot_web.py --host 127.0.0.1 --port 8765
if errorlevel 1 (
    echo O EdgeBot encerrou com erro. Verifique se a porta 8765 esta ocupada e revise a mensagem acima.
    goto :failed
)
exit /b 0

:failed
echo.
pause
exit /b 1
