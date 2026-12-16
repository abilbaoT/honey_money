#!/usr/bin/env bash
set -euo pipefail

REPO_URL="git+https://github.com/abilbao1/honey_money.git"
PYTHON_VER="3.12"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo ""
echo "============================================================"
echo "  Honey Money - Instalacion automatica (macOS / Linux)"
echo "============================================================"
echo ""

SOURCE="$REPO_URL"
if [[ -f "$SCRIPT_DIR/pyproject.toml" && -f "$SCRIPT_DIR/src/cli.py" ]]; then
    SOURCE="$SCRIPT_DIR"
    echo "[1/3] Repositorio local detectado: se instalara desde $SCRIPT_DIR"
else
    echo "[1/3] Se instalara la ultima version desde GitHub."
fi

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "[2/3] Instalando uv (descargara Python $PYTHON_VER automaticamente)..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
else
    echo "[2/3] uv ya esta disponible: $(command -v uv)"
fi

echo "[3/3] Instalando Honey Money en un entorno aislado con Python $PYTHON_VER..."
uv tool install --python "$PYTHON_VER" --force "$SOURCE"
uv tool update-shell >/dev/null 2>&1 || true

if [[ "$(uname -s)" == "Darwin" ]]; then
    HOME_DIR="$HOME/Library/Application Support/HoneyMoney"
else
    HOME_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/honey-money"
fi

echo ""
echo "============================================================"
echo "  Instalacion completada"
echo "============================================================"
echo ""
echo "Abre una nueva terminal y ejecuta:"
echo ""
echo "  honey_money demo    # abre la app con datos de ejemplo"
echo "  honey_money ui      # abre tu espacio de trabajo en http://127.0.0.1:8000"
echo ""
echo "Tus datos y cartera se guardaran en:"
echo "  $HOME_DIR/data"
echo ""
echo "Para descargar datos reales de la SEC, crea el archivo:"
echo "  $HOME_DIR/.env"
echo "con la linea:"
echo "  SEC_USER_AGENT=TuNombre tu_correo@ejemplo.com"
echo ""
