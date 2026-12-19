#!/bin/sh
# Nainštaluje Orchestrator ako používateľskú službu launchd (LaunchAgent).
# Beží pod tvojím účtom, keď si prihlásený, takže vidí prihlásenie `claude` CLI v keychaine.
#
#   scripts/install-launchd.sh            nainštaluje / reštartuje službu
#   scripts/install-launchd.sh uninstall  službu zastaví a odstráni
#
# Premenné: ORCH_LAUNCHD_LABEL (predvolene local.orchestrator), ORCH_ENV_FILE (predvolene <repo>/.env)
set -eu

REPO=$(cd "$(dirname "$0")/.." && pwd)
LABEL=${ORCH_LAUNCHD_LABEL:-local.orchestrator}
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/Orchestrator"
ENV_FILE=${ORCH_ENV_FILE:-$REPO/.env}
PYTHON="$REPO/.venv/bin/python"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true

if [ "${1:-}" = "uninstall" ]; then
  rm -f "$PLIST"
  echo "Služba $LABEL odstránená."
  exit 0
fi

[ -x "$PYTHON" ] || { echo "Chýba $PYTHON – najprv: uv venv && uv pip install -e ."; exit 1; }
[ -f "$ENV_FILE" ] || { echo "Chýba $ENV_FILE – skopíruj .env.example na .env a vyplň ho."; exit 1; }

mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
SVC_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
sed -e "s|@LABEL@|$LABEL|g" -e "s|@PYTHON@|$PYTHON|g" -e "s|@REPO@|$REPO|g" \
    -e "s|@PATH@|$SVC_PATH|g" -e "s|@ENV_FILE@|$ENV_FILE|g" -e "s|@LOG_DIR@|$LOG_DIR|g" \
    "$REPO/deploy/macos/orchestrator.plist.template" > "$PLIST"
chmod 600 "$PLIST"
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Služba $LABEL beží. Log: $LOG_DIR/orchestrator.log"
