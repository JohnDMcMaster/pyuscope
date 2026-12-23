#!/usr/bin/env bash
# Installs ShineStacker (focus stacking, see CONFIG.MD) in its own environment
# PySide6 + OpenCV are over 1 GB, so it isn't a pyuscope dependency

set -ex

PREFIX=/opt/shinestacker

UV=$(command -v uv || true)
if [ -z "$UV" ] && [ -x "${HOME}/.local/bin/uv" ] ; then
    UV="${HOME}/.local/bin/uv"
fi
if [ -z "$UV" ] ; then
    echo "uv is required, run ./install.sh first" >&2
    exit 1
fi

sudo mkdir -p "$PREFIX"
sudo chown "$(id -u):$(id -g)" "$PREFIX"
# Keep a uv downloaded Python under $PREFIX, not in this user's home
export UV_PYTHON_INSTALL_DIR="$PREFIX/python"
"$UV" venv --allow-existing --python 3.12 "$PREFIX"
"$UV" pip install --python "$PREFIX/bin/python" --upgrade shinestacker
"$PREFIX/bin/python" -c "import shinestacker.algorithms.stack"

echo ""
echo "ShineStacker installed to $PREFIX"
echo "Restart Argus, then select it: Panorama => Post-processing => Stack with"
