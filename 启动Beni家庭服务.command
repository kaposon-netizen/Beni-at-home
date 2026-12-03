#!/bin/zsh
set -eu
BENI_PROJECT_DIR="${0:A:h}"
exec /bin/zsh "$BENI_PROJECT_DIR/family/start.sh" "$@"
