#!/bin/zsh
set -e
unsetopt BG_NICE 2>/dev/null || true
SCRIPT_DIR="${0:A:h}"
APP_URL="http://127.0.0.1:8501"
SERVICE_LABEL="edu.smith.sds192.gradingdesk"
SERVICE_DOMAIN="gui/$(id -u)"
SERVICE_ROOT="$HOME/Library/Application Support/SDS192 Grading Desk"
INSTALLED_RUNTIME="$SERVICE_ROOT/Runtime"
LOG_DIR="$SERVICE_ROOT/Logs"
PID_FILE="$SERVICE_ROOT/grading-desk.pid"

# use the installed Runtime if it exists, otherwise run from this folder
if [[ -x "$INSTALLED_RUNTIME/.venv/bin/python" && -f "$INSTALLED_RUNTIME/app.py" ]]; then
  APP_DIR="$INSTALLED_RUNTIME"
else
  APP_DIR="$SCRIPT_DIR"
fi
PYTHON_BIN="$APP_DIR/.venv/bin/python"

if ! curl --silent --fail --max-time 2 "$APP_URL/_stcore/health" >/dev/null 2>&1; then
  launchctl kickstart -k "$SERVICE_DOMAIN/$SERVICE_LABEL" >/dev/null 2>&1 || true
  for _ in {1..40}; do
    if curl --silent --fail --max-time 1 "$APP_URL/_stcore/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
fi

if curl --silent --fail --max-time 2 "$APP_URL/_stcore/health" >/dev/null 2>&1; then
  open "$APP_URL" 2>/dev/null || true
  exit 0
fi

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "No .venv found. Run install_grading_app_service.command first."
  read "REPLY?Press Return to close..."
  exit 1
fi

mkdir -p "$LOG_DIR"
chmod 700 "$SERVICE_ROOT" "$LOG_DIR" 2>/dev/null || true

# fallback when launchd isn't available
nohup "$PYTHON_BIN" -m streamlit run "$APP_DIR/app.py" \
  --server.address 127.0.0.1 \
  --server.port 8501 \
  --server.headless true \
  --server.showEmailPrompt false \
  --browser.gatherUsageStats false \
  >>"$LOG_DIR/grading-desk.out.log" \
  2>>"$LOG_DIR/grading-desk.err.log" \
  </dev/null &
app_pid=$!
echo "$app_pid" > "$PID_FILE"
disown "$app_pid" 2>/dev/null || true

for _ in {1..80}; do
  if curl --silent --fail --max-time 1 "$APP_URL/_stcore/health" >/dev/null 2>&1; then
    open "$APP_URL" 2>/dev/null || true
    exit 0
  fi
  sleep 0.25
done

echo "The app didn't start. Error log:"
tail -40 "$LOG_DIR/grading-desk.err.log" 2>/dev/null || true
read "REPLY?Press Return to close..."
exit 1
