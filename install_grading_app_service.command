#!/bin/zsh
set -euo pipefail
unsetopt BG_NICE 2>/dev/null || true

APP_DIR="${0:A:h}"
SERVICE_ROOT="$HOME/Library/Application Support/SDS192 Grading Desk"
RUNTIME_DIR="$SERVICE_ROOT/Runtime"
LOG_DIR="$SERVICE_ROOT/Logs"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_NAME="edu.smith.sds192.gradingdesk.plist"
PLIST_DEST="$LAUNCH_AGENTS_DIR/$PLIST_NAME"
SERVICE_LABEL="edu.smith.sds192.gradingdesk"
SERVICE_DOMAIN="gui/$(id -u)"
APP_URL="http://127.0.0.1:8501"
PYTHON_BIN=""
FALLBACK_PID_FILE="$SERVICE_ROOT/grading-desk.pid"

python_is_supported() {
  local candidate="$1"
  [[ -n "$candidate" && -x "$candidate" ]] || return 1
  "$candidate" -c '
import sys
version = sys.version_info
supported = (3, 9) <= version[:2] < (3, 15) and version[:3] != (3, 9, 7)
raise SystemExit(0 if supported else 1)
' >/dev/null 2>&1
}

find_supported_python() {
  local candidate
  local candidates=(
    "$(command -v python3.12 2>/dev/null || true)"
    "$(command -v python3.13 2>/dev/null || true)"
    "$(command -v python3.11 2>/dev/null || true)"
    "$(command -v python3.10 2>/dev/null || true)"
    "$(command -v python3.14 2>/dev/null || true)"
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3"
    "/usr/bin/python3"
    "$(command -v python3 2>/dev/null || true)"
  )
  for candidate in "${candidates[@]}"; do
    if python_is_supported "$candidate"; then
      print -r -- "$candidate"
      return 0
    fi
  done
  return 1
}

REQUIRED_APP_FILES=(
  "app.py"
  "requirements.txt"
  "manual_grading.py"
  "sync_grades.py"
  "github_grading.py"
  "local_profile.py"
  "slack_notifications.py"
  "$PLIST_NAME"
  "start_grading_app.command"
)

for required_file in "${REQUIRED_APP_FILES[@]}"; do
  if [[ ! -f "$APP_DIR/$required_file" ]]; then
    echo "Missing $required_file. Run this from the app folder."
    read "REPLY?Press Return to close..."
    exit 1
  fi
done

echo "Installing SDS192 Grading Desk background service..."

PYTHON_BIN="$(find_supported_python || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Need Python 3.9+ (not 3.9.7). Get 3.12 from python.org/downloads/macos."
  read "REPLY?Press Return to close..."
  exit 1
fi
echo "Using $PYTHON_BIN ($("$PYTHON_BIN" --version 2>&1))."

mkdir -p "$SERVICE_ROOT" "$LOG_DIR" "$LAUNCH_AGENTS_DIR"
chmod 700 "$SERVICE_ROOT" "$LOG_DIR"

# stop the old service first, otherwise rsync can leave a broken streamlit running
if launchctl print "$SERVICE_DOMAIN/$SERVICE_LABEL" >/dev/null 2>&1; then
  launchctl bootout "$SERVICE_DOMAIN/$SERVICE_LABEL" 2>/dev/null || true
fi

# kill the fallback process from a previous install (only if it's ours)
if [[ -f "$FALLBACK_PID_FILE" ]]; then
  fallback_pid="$(<"$FALLBACK_PID_FILE")"
  if [[ "$fallback_pid" == <-> ]] && kill -0 "$fallback_pid" 2>/dev/null; then
    fallback_command="$(ps -p "$fallback_pid" -o command= 2>/dev/null || true)"
    if [[ "$fallback_command" == *"$RUNTIME_DIR/app.py"* ]]; then
      kill "$fallback_pid" 2>/dev/null || true
    fi
  fi
  rm -f "$FALLBACK_PID_FILE"
fi

mkdir -p "$RUNTIME_DIR"
if [[ "$APP_DIR" != "$RUNTIME_DIR" ]]; then
  rsync -a --delete \
    --exclude '.venv' \
    --exclude '__pycache__' \
    --exclude '.git' \
    --exclude '.DS_Store' \
    "$APP_DIR/" "$RUNTIME_DIR/"
fi
chmod 755 "$RUNTIME_DIR/start_grading_app.command"

if [[ -x "$RUNTIME_DIR/.venv/bin/python" ]] && ! python_is_supported "$RUNTIME_DIR/.venv/bin/python"; then
  echo "Recreating .venv..."
  rm -rf "$RUNTIME_DIR/.venv"
fi
if [[ ! -x "$RUNTIME_DIR/.venv/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$RUNTIME_DIR/.venv"
fi
"$RUNTIME_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --upgrade pip setuptools wheel
"$RUNTIME_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: cryptography
"$RUNTIME_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -r "$RUNTIME_DIR/requirements.txt"

plutil -lint "$APP_DIR/$PLIST_NAME"
install -m 0644 "$APP_DIR/$PLIST_NAME" "$PLIST_DEST"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:0 $RUNTIME_DIR/.venv/bin/python" "$PLIST_DEST"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:4 $RUNTIME_DIR/app.py" "$PLIST_DEST"
/usr/libexec/PlistBuddy -c "Set :WorkingDirectory $RUNTIME_DIR" "$PLIST_DEST"
/usr/libexec/PlistBuddy -c "Set :StandardOutPath $LOG_DIR/grading-desk.out.log" "$PLIST_DEST"
/usr/libexec/PlistBuddy -c "Set :StandardErrorPath $LOG_DIR/grading-desk.err.log" "$PLIST_DEST"
xattr -c "$PLIST_DEST" 2>/dev/null || true

start_mode="login background service"
if launchctl bootstrap "$SERVICE_DOMAIN" "$PLIST_DEST" 2>/dev/null; then
  launchctl enable "$SERVICE_DOMAIN/$SERVICE_LABEL" 2>/dev/null || true
  launchctl kickstart -k "$SERVICE_DOMAIN/$SERVICE_LABEL" 2>/dev/null || true
else
  # launchctl sometimes fails with "Bootstrap failed: 5" on managed Macs.
  # keep the plist for next login and start streamlit in the background for now
  echo "launchctl failed, starting in background instead..."
  nohup "$RUNTIME_DIR/.venv/bin/python" -m streamlit run "$RUNTIME_DIR/app.py" \
    --server.address 127.0.0.1 \
    --server.port 8501 \
    --server.headless true \
    --server.showEmailPrompt false \
    --browser.gatherUsageStats false \
    >>"$LOG_DIR/grading-desk.out.log" \
    2>>"$LOG_DIR/grading-desk.err.log" \
    </dev/null &
  fallback_pid=$!
  echo "$fallback_pid" > "$FALLBACK_PID_FILE"
  disown "$fallback_pid" 2>/dev/null || true
  start_mode="independent background process"
fi

for _ in {1..80}; do
  if curl --silent --fail --max-time 1 "$APP_URL/_stcore/health" >/dev/null 2>&1; then
    echo "Installed and running ($start_mode)."
    open "$APP_URL" 2>/dev/null || true
    read "REPLY?Press Return to close..."
    exit 0
  fi
  sleep 0.25
done

echo "Installed, but the app didn't start. Error log:"
tail -40 "$LOG_DIR/grading-desk.err.log" 2>/dev/null || true
read "REPLY?Press Return to close..."
exit 1
