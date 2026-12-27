#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

exec 9<setup.sh
flock 9

if [[ ! -x venv/bin/python ]]; then
    python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Suto requires Python 3.12 or newer.")'
    python3 -m venv venv
fi
venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "The existing venv needs Python 3.12 or newer.")'
venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
venv/bin/python -m application.setup_local
