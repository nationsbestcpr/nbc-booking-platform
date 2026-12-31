#!/usr/bin/env sh
# Install the app's Python packages into the project's own environment (.venv).
#
# Replit's Python lives in the read-only Nix store and its pip is set up for
# "--user" installs, so a plain `pip install` fails there. A project .venv
# avoids both. Safe to run again: it only installs what's missing.
#
# The package list is requirements/app.txt, not requirements.txt at the root:
# Replit's publish step runs its own `pip install -r requirements.txt` when it
# finds that file, and that fails the same way.
#
#   sh scripts/replit-setup.sh
#   . .venv/bin/activate            # then `flask`, `pytest` etc. use .venv
set -e
cd "$(dirname "$0")/.."
export PIP_USER=false PIP_DISABLE_PIP_VERSION_CHECK=1
if [ ! -x .venv/bin/python ]; then
  echo "Creating .venv ..."
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --quiet -r requirements/app.txt
echo "Python packages ready in .venv"
# Which commit this copy is, for /healthz and error pages (the published copy may have no .git).
# 12/31: the newest GitHub commit in this build, not the Repl's own HEAD. Pulling in the Repl makes a merge commit
# and each publish adds "Published your App"; neither ever reaches GitHub, so their ids can't be looked up there.
(git merge-base HEAD origin/main 2>/dev/null || git rev-parse HEAD) | cut -c1-7 > .version 2>/dev/null || true
