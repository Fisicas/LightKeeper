#!/bin/sh
set -eu

entry_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python=${LIGHTKEEPER_PYTHON:-"${VIRTUAL_ENV:-${XDG_DATA_HOME:-$HOME/.local/share}/lightkeeper/venv}/bin/python"}
if [ ! -x "$python" ]; then
    printf 'LightKeeper Python unavailable at %s\nSee docs/linux.md for setup.\n' "$python" >&2
    exit 1
fi
export LIGHTKEEPER_PYTHON="$python"
exec "$python" -X utf8 "$entry_dir/LightKeeper.py" "$@"
