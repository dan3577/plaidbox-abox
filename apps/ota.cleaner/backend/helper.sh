#!/bin/bash
# PlaidBox L4 Helper: ota.cleaner (Switch Center / Bridge Exec)
set -u
exec 6>&- 7>&- 8>&- 9>&- 2>/dev/null || true

ACT="${1:-status}"
APP_ID="ota.cleaner"
APP_DIR="/opt/games/usr/appstore/webapps/${APP_ID}"
CORE="$APP_DIR/service/otactl.py"
STATUSBAR_FILE="/run/appstore/statusbar/${APP_ID}.json"

find_py() {
    for c in /usr/bin/python3 /usr/local/bin/python3 /bin/python3 python3; do
        if command -v "$c" >/dev/null 2>&1; then command -v "$c"; return 0; fi
    done
    return 1
}

core() {
    local py
    py="$(find_py)" || { echo '{"ok":false,"error":"python3 unavailable"}'; return 1; }
    [ -f "$CORE" ] || { echo '{"ok":false,"error":"otactl.py missing"}'; return 1; }
    "$py" "$CORE" "$@"
}

case "$ACT" in
  auth-token)
    echo ""
    ;;
  status|status-full)
    core status --full
    ;;
  scan)
    core scan
    ;;
  delete)
    shift || true
    if [ $# -ge 1 ]; then core delete "$1"; else echo '{"ok":false,"error":"missing version"}'; fi
    ;;
  patches)
    core patches
    ;;
  patch-apply)
    shift || true
    if [ $# -ge 1 ]; then core patch-apply "$@"; else echo '{"ok":false,"error":"missing features"}'; fi
    ;;
  patch-revert)
    core patch-revert
    ;;
  statusbar-refresh)
    core statusbar
    ;;
  exec)
    # 供 PlaidBox Bridge /api/v2/bridge/exec 的 helper_args 调用，仅放行白名单子命令
    shift || true
    sub="${1:-status}"
    case "$sub" in
      status) core status --full ;;
      scan) core scan ;;
      delete) [ $# -ge 2 ] && core delete "$2" || echo '{"ok":false,"error":"missing version"}' ;;
      patches) core patches ;;
      patch-apply)
        if [ $# -ge 2 ]; then shift 2; core patch-apply "$@"; else echo '{"ok":false,"error":"missing features"}'; fi
        ;;
      patch-revert) core patch-revert ;;
      *) echo '{"ok":false,"error":"command not allowed"}' ;;
    esac
    ;;
  on-stop|on-uninstall|disable|stop)
    rm -f "$STATUSBAR_FILE"
    echo '{"ok":true,"action":"cleaned"}'
    ;;
  diagnostic-ping)
    echo "[helper] ${APP_ID} v2.0.0 uid=$(id -u) host=$(hostname) time=$(date -Iseconds 2>/dev/null || date)"
    ;;
  *)
    echo '{"ok":false,"error":"unknown action"}'
    exit 1
    ;;
esac
