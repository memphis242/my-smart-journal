#!/usr/bin/env bash
# Install the debug client or reconnect its loopback tunnel after unplugging.
set -euo pipefail
cd "$(dirname "$0")/.."
export JAVA_HOME="${JAVA_HOME:-/usr/lib/jvm/java-25-openjdk}"
export ANDROID_HOME="${ANDROID_HOME:-/workspace/Android/Sdk}"
export MSJ_ANDROID_BUILD_ROOT="${MSJ_ANDROID_BUILD_ROOT:-/workspace/build/my-smart-journal-phone}"
readonly ADB="$ANDROID_HOME/platform-tools/adb"
msj_die() { echo "ERROR: $*" >&2; exit 1; }

case "${1:-}" in
    install|connect) ;;
    *) msj_die "Usage: $0 install|connect [local API port, default 8765]" ;;
esac
port=${2-8765}
[[ $# -le 2 && $port =~ ^[1-9][0-9]{0,4}$ ]] && ((port <= 65535)) ||
    msj_die "Expected one TCP port in 1..65535, got '${*:2}'."
[[ -x $ADB ]] || msj_die "Missing $ADB. Set ANDROID_HOME to the SDK containing platform-tools."
serial=$("$ADB" -d get-serialno) ||
    msj_die "Connect one unlocked USB phone, enable USB debugging and authorize this computer. Check '$ADB devices -l'."
device=("$ADB" -s "$serial")
if [[ $1 == install ]]; then
    ./gradlew --parallel :app:assembleDebug
    "${device[@]}" install -r "$MSJ_ANDROID_BUILD_ROOT/gradle/app/outputs/apk/debug/app-debug.apk" ||
        msj_die "Install failed on $serial. Check the ADB error above. Uninstalling deletes unsent entries."
fi

url="http://127.0.0.1:$port"
if ! curl --noproxy '*' -fsS --max-time 5 "$url/api/v1/health" >/dev/null; then
    msj_die "Journal health check failed at $url/api/v1/health. Start msj serve on that port, then run $0 connect $port."
fi
tunnels=$("${device[@]}" reverse --list)
if ! grep -Eq "^[^ ]+ tcp:$port tcp:$port$" <<< "$tunnels"; then
    "${device[@]}" reverse --no-rebind "tcp:$port" "tcp:$port" ||
        msj_die "Cannot forward phone port $port. Inspect '$ADB -s $serial reverse --list' for conflicts."
fi
"${device[@]}" shell am start -W -n dev.msj.journal.debug/dev.msj.journal.MainActivity
echo "In Journal use $url and your existing API token. After reconnecting USB run $0 connect $port."
