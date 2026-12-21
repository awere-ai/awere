#!/usr/bin/env bash
set -eu
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
if [[ -n ${AWERE_ZENSICAL_PYTHON:-} ]]; then
  exec "$AWERE_ZENSICAL_PYTHON" "$root/docs/_tools/build_zensical.py" "$@"
fi
exec uv run --no-project --python "${UV_PYTHON:-3.12}" --with-requirements "$root/docs/_tools/zensical-requirements.txt" \
  python "$root/docs/_tools/build_zensical.py" "$@"
