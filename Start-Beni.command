#!/bin/zsh
set -eu
BENI_PROJECT_DIR="${0:A:h}"
if [[ "${1:-}" == --no-open ]]; then
  export BENI_NO_OPEN=1
  shift
fi
exec /bin/zsh "$BENI_PROJECT_DIR/family/start.sh" "$@"
