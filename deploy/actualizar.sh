#!/bin/sh
# Updates /opt/tadaa from GitHub (fast-forward only) and reinstalls the package.
# Run by tadaa-agent (as user tadaa) for the "update" order, or by hand.
set -eu
cd /opt/tadaa
# Script permissions changed on the Pi (chmod +x) must not block the update.
git config core.fileMode false
git fetch --quiet origin main
git merge --ff-only origin/main
/opt/tadaa/venv/bin/pip install --quiet --disable-pip-version-check .
git log -1 --format='Now at %h %cs %s'
