#!/bin/sh
# Inštalátor Node agenta orchestrátora (macOS a Linux).
#
# Spusti na počítači, ktorý má byť uzlom (pod účtom, kde je prihlásené `claude`):
#   curl -fsSL http://SERVER:8000/node/install.sh | sh -s -- http://SERVER:8000 TOKEN_UZLA
#
# Token uzla vytvoríš na serveri v Nastavenia > Počítače v LAN. Opätovné spustenie
# bez tokenu agenta len aktualizuje (ponechá uložený token a priečinky).
#   ... | sh -s -- uninstall      agenta zastaví a odstráni
#
# Čo urobí:
#   - nájde Python 3.11+ (alebo ho získa cez `uv`, ak je nainštalované),
#   - stiahne moduly agenta zo servera do ~/.local/share/orchestrator-node,
#   - zapíše konfiguráciu do ~/.config/orchestrator-node/env (práva 600),
#   - overí spojenie a zaregistruje službu: macOS LaunchAgent, Linux systemd --user.
# Agent sa len pripája na server; na tomto počítači neotvára žiadny port.
set -eu

DATA=${XDG_DATA_HOME:-$HOME/.local/share}/orchestrator-node
CONF_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/orchestrator-node
ENV_FILE=$CONF_DIR/env
LABEL=local.orchestrator-node
UNIT=orchestrator-node.service
OS=$(uname -s)

say() { printf '%s\n' "$*"; }
die() { printf 'Chyba: %s\n' "$*" >&2; exit 1; }

stop_service() {
  if [ "$OS" = Darwin ]; then
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  elif command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now "$UNIT" 2>/dev/null || true
  fi
}

if [ "${1:-}" = "uninstall" ]; then
  stop_service
  rm -f "$HOME/Library/LaunchAgents/$LABEL.plist" "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$UNIT"
  rm -rf "$DATA"
  say "Node agent odstránený. Konfigurácia ostala v $ENV_FILE (zmaž ju, ak ju už nechceš)."
  exit 0
fi

SERVER=${1:-${ORCH_SERVER_URL:-}}
TOKEN=${2:-${ORCH_NODE_TOKEN:-}}
if [ -z "$SERVER" ] && [ -f "$ENV_FILE" ]; then
  SERVER=$(sed -n 's/^ORCH_SERVER_URL=//p' "$ENV_FILE" | tail -n 1)
fi
[ -n "$SERVER" ] || die "zadaj adresu servera: ... | sh -s -- http://mac.local:8000 TOKEN"
SERVER=${SERVER%/}

# --- Python 3.11+ ---------------------------------------------------------------
PY=""
for c in python3.14 python3.13 python3.12 python3.11 python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY=$(command -v "$c"); break
  fi
done
if [ -z "$PY" ]; then
  UV=$(command -v uv || true)
  [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV=$HOME/.local/bin/uv
  if [ -n "$UV" ]; then
    say "Python 3.11+ nenájdený, získavam ho cez uv…"
    "$UV" python install 3.12 >/dev/null 2>&1 || true
    PY=$("$UV" python find '>=3.11' 2>/dev/null || true)
  fi
fi
[ -n "$PY" ] || die "chýba Python 3.11+. Nainštaluj ho (macOS: brew install python, Linux: balík python3.11+)
alebo uv (curl -LsSf https://astral.sh/uv/install.sh | sh) a spusti inštalátor znova."

# --- Claude Code ------------------------------------------------------------------
CLAUDE=$(command -v claude || true)
for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude" /opt/homebrew/bin/claude /usr/local/bin/claude; do
  [ -z "$CLAUDE" ] && [ -x "$c" ] && CLAUDE=$c
done
[ -n "$CLAUDE" ] || say "Upozornenie: príkaz claude som nenašiel. Agent pobeží, ale relácie spustí až po inštalácii Claude Code (potom spusti inštalátor znova)."

# --- Súbory agenta ------------------------------------------------------------------
mkdir -p "$DATA"
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
curl -fsSL "$SERVER/node/agent.tar.gz" -o "$TMP" || die "zo servera $SERVER sa nepodarilo stiahnuť agenta"
rm -rf "$DATA/orchestrator"
tar -xzf "$TMP" -C "$DATA"

# --- Konfigurácia ---------------------------------------------------------------------
old() { [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 || true; }
[ -n "$TOKEN" ] || TOKEN=$(old ORCH_NODE_TOKEN)
[ -n "$TOKEN" ] || die "chýba token uzla (vytvor ho na serveri v Nastavenia > Počítače v LAN)"
WORKDIRS=${ORCH_NODE_WORKDIRS:-$(old ORCH_NODE_WORKDIRS)}
[ -n "$WORKDIRS" ] || WORKDIRS=$HOME
[ -n "$CLAUDE" ] || CLAUDE=$(old ORCH_CLAUDE_BIN)
mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"
umask 077
cat > "$ENV_FILE" <<EOF
# Node agent orchestrátora – lokálna konfigurácia tohto počítača (nezdieľať).
ORCH_SERVER_URL=$SERVER
ORCH_NODE_TOKEN=$TOKEN
# Priečinky, v ktorých smie server spustiť novú reláciu Claude Code (oddelené dvojbodkou).
ORCH_NODE_WORKDIRS=$WORKDIRS
ORCH_CLAUDE_BIN=$CLAUDE
EOF
chmod 600 "$ENV_FILE"

say "Overujem spojenie so serverom…"
PYTHONPATH=$DATA ORCH_ENV_FILE=$ENV_FILE "$PY" -m orchestrator.node_agent --check \
  || die "spojenie zlyhalo (skontroluj adresu servera a token)"

# --- Služba --------------------------------------------------------------------------------
SVC_PATH="$(dirname "${CLAUDE:-/usr/bin/true}"):$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
stop_service
if [ "$OS" = Darwin ]; then
  LOG_DIR=$HOME/Library/Logs/Orchestrator
  PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
  mkdir -p "$LOG_DIR" "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>-m</string><string>orchestrator.node_agent</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONPATH</key><string>$DATA</string>
    <key>ORCH_ENV_FILE</key><string>$ENV_FILE</string>
    <key>PATH</key><string>$SVC_PATH</string>
  </dict>
  <key>WorkingDirectory</key><string>$HOME</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG_DIR/node-agent.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/node-agent.log</string>
</dict></plist>
EOF
  chmod 600 "$PLIST"
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  say "Hotovo: Node agent beží ako služba $LABEL. Log: $LOG_DIR/node-agent.log"
elif command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  UDIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
  mkdir -p "$UDIR"
  cat > "$UDIR/$UNIT" <<EOF
[Unit]
Description=Node agent orchestratora (relacie Claude Code)
After=network-online.target

[Service]
ExecStart=$PY -m orchestrator.node_agent
Environment=PYTHONPATH=$DATA
Environment=ORCH_ENV_FILE=$ENV_FILE
Environment=PATH=$SVC_PATH
WorkingDirectory=$HOME
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now "$UNIT"
  say "Hotovo: Node agent beží ako služba systemd --user ($UNIT). Log: journalctl --user -u $UNIT -f"
  if command -v loginctl >/dev/null 2>&1 && [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != "yes" ]; then
    say "Aby agent bežal aj bez prihlásenia, spusti raz: sudo loginctl enable-linger $(id -un)"
  fi
else
  say "Službu sa nepodarilo zaregistrovať (chýba systemd --user). Agenta spustíš ručne:"
  say "  PYTHONPATH=$DATA ORCH_ENV_FILE=$ENV_FILE nohup $PY -m orchestrator.node_agent >/tmp/orchestrator-node.log 2>&1 &"
fi
