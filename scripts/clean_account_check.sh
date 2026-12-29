#!/bin/bash
# Clean-account install check for PDF改字.app (run inside the new standard user).
#
#   scripts/clean_account_check.sh [path/to/PDF改字.app]
#
# Default: /Applications/PDF改字.app, else ~/Applications/PDF改字.app.
# Read-only: changes nothing on the system, opens no PDF, deletes nothing, sends
# nothing anywhere (the only network request is to the app's own /health on
# 127.0.0.1). It does start the app (open), and leaves it running for the manual
# steps that follow. Does not run python3: on a Mac without the command line
# tools /usr/bin/python3 is a stub whose first run pops up the installer.
#
# Prints PASS / INFO / FAIL per check. Exit 0 when no check FAILed.
# macOS /bin/bash is 3.2: no associative arrays, no mapfile.

set -u

APP_NAME="PDF改字"
FIRST_PORT=7788
LAST_PORT=7837
WAIT_SECONDS=${CLEAN_CHECK_WAIT:-30}                 # tests/test_clean_account_check.py shortens it
LOG_FILE="$HOME/Library/Logs/$APP_NAME/server.log"

fails=0
pass() { printf 'PASS  %s\n' "$*"; }
info() { printf 'INFO  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; fails=$((fails + 1)); }

if [ $# -ge 1 ]; then
    APP="$1"
elif [ -d "/Applications/$APP_NAME.app" ]; then
    APP="/Applications/$APP_NAME.app"
else
    APP="$HOME/Applications/$APP_NAME.app"
fi
if [ ! -d "$APP" ]; then
    fail "app not found: $APP"
    exit 1
fi
info "app: $APP"
info "macOS $(sw_vers -productVersion 2>/dev/null) ($(uname -m)), user $(id -un)"

# 1. no command line tools
if clt=$(xcode-select -p 2>/dev/null); then
    fail "xcode-select -p: command line tools / Xcode installed at $clt"
else
    pass "xcode-select -p fails: no command line tools"
fi

# 2. python3: only the system stub (not run)
py=$(command -v python3 || true)
if [ -z "$py" ]; then
    pass "no python3 on PATH"
elif [ "$py" = "/usr/bin/python3" ]; then
    pass "python3 is only the system stub /usr/bin/python3 (not run)"
else
    fail "python3 found at $py: not a clean account"
fi

# 3. download mark (information only)
if q=$(xattr -p com.apple.quarantine "$APP" 2>/dev/null); then
    info "quarantine: $q"
else
    info "quarantine: none on the app"
fi

# 4. ad-hoc signature, intact
sig=$(codesign -dv "$APP" 2>&1)
if printf '%s\n' "$sig" | grep -q '^Signature=adhoc'; then
    pass "codesign -dv: Signature=adhoc"
else
    fail "codesign -dv: not ad-hoc: $(printf '%s' "$sig" | grep '^Signature' || echo 'no Signature line')"
fi
if out=$(codesign --verify --deep --strict "$APP" 2>&1); then
    pass "codesign --verify --deep --strict"
else
    fail "codesign --verify --deep --strict: $out"
fi

# 5. start it; find the port of *this* process (not another instance or program)
# from lsof, then ask that port's /health
EXE="$APP/Contents/MacOS/"
app_pids() { pgrep -U "$(id -u)" -f "$EXE" | tr '\n' ',' | sed 's/,$//'; }
before=$(app_pids)
if [ -n "$before" ]; then
    fail "$APP_NAME is already running (pid $before): quit it first, so this launch is the one checked"
    exit 1
fi
log_before=0
[ -f "$LOG_FILE" ] && log_before=$(wc -l < "$LOG_FILE" | tr -d ' ')
if ! open "$APP"; then
    fail "open $APP"
    exit 1
fi
pids=""
listen=""
port=""
health=""
deadline=$(( $(date +%s) + WAIT_SECONDS ))
while [ "$(date +%s)" -lt "$deadline" ]; do
    pids=$(app_pids)
    if [ -n "$pids" ]; then
        listen=$(lsof -nP -a -p "$pids" -iTCP -sTCP:LISTEN 2>/dev/null | awk 'NR > 1 {print $9}')
        p=$(printf '%s\n' "$listen" | sed -n '1s/.*:\([0-9][0-9]*\)$/\1/p')
        if [ -n "$p" ]; then
            h=$(curl -s --noproxy '*' --max-time 1 "http://127.0.0.1:$p/health" 2>/dev/null)
            case "$h" in
                *'"fonts_missing"'*) port=$p; health=$h; break ;;
            esac
        fi
    fi
    sleep 1
done
if [ -z "$pids" ]; then
    fail "no process of $EXE after ${WAIT_SECONDS} s"
elif [ -z "$port" ]; then
    fail "pid $pids: no /health on a port it listens on within ${WAIT_SECONDS} s (listening: ${listen:-nothing})"
else
    info "pid $pids listens on port $port"
    if [ "$port" -lt $FIRST_PORT ] || [ "$port" -gt $LAST_PORT ]; then
        fail "port $port is outside $FIRST_PORT-$LAST_PORT"
    fi
    # FastAPI's compact JSON: {"version":"…","port":N,"fonts_missing":[…]}. Anything
    # that does not parse is a FAIL, never an empty list.
    version=$(printf '%s' "$health" | sed -n 's/.*"version":"\([^"]*\)".*/\1/p')
    hport=$(printf '%s' "$health" | sed -n 's/.*"port":\([0-9][0-9]*\).*/\1/p')
    missing=$(printf '%s' "$health" | sed -n 's/.*"fonts_missing":\(\[[^]]*\]\).*/\1/p')
    if [ -z "$version" ] || [ -z "$hport" ] || [ -z "$missing" ]; then
        fail "/health on port $port does not parse: $health"
    else
        info "/health on port $port: version $version"
        if [ "$hport" != "$port" ]; then
            fail "/health says port $hport, the process listens on $port"
        fi
        if [ "$missing" = "[]" ]; then
            pass "fonts_missing: none"
        else
            fail "fonts_missing: $missing"
        fi
    fi
fi

# 6. log has the start line, written by this launch (lines after the ones already there)
if [ -n "$port" ] && [ -f "$LOG_FILE" ] && \
        tail -n +"$((log_before + 1))" "$LOG_FILE" | grep -q "started on port $port "; then
    pass "log: started on port $port, written by this launch ($LOG_FILE)"
else
    fail "log: no new 'started on port ${port:-?}' line in $LOG_FILE"
fi

# 7. listens on 127.0.0.1 only (every listening socket of this process)
if [ -z "$listen" ]; then
    fail "lsof: pid ${pids:-?} listens on nothing"
elif printf '%s\n' "$listen" | grep -qv '^127\.0\.0\.1:[0-9][0-9]*$'; then
    fail "lsof: pid $pids listens on $(printf '%s' "$listen" | tr '\n' ' ')"
else
    pass "lsof: pid $pids listens only on $(printf '%s' "$listen" | tr '\n' ' ')"
fi

info "the app is left running for the manual steps (quit: menu bar 改 → 退出)"
if [ $fails -eq 0 ]; then
    echo "all automatic checks passed"
    exit 0
fi
echo "$fails check(s) failed"
exit 1
