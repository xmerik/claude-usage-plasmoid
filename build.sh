#!/bin/bash
# Pack the widget, install it, and restart Plasma.
#   ./build.sh              pack, install, restart plasmashell
#   ./build.sh --no-restart pack and install
#   ./build.sh --pack       write the .plasmoid only
set -euo pipefail

cd "$(dirname "$0")"

pack_only=0
restart=1
for arg in "$@"; do
    case "$arg" in
        --pack) pack_only=1; restart=0 ;;
        --no-restart) restart=0 ;;
        -h|--help)
            echo "Usage: ./build.sh [--pack | --no-restart]"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            echo "Usage: ./build.sh [--pack | --no-restart]" >&2
            exit 2
            ;;
    esac
done

meta=$(python3 -c 'import json; m=json.load(open("package/metadata.json")); print(m["KPlugin"]["Version"]); print(m["KPlugin"]["Id"])')
version=$(printf '%s\n' "$meta" | sed -n '1p')
plugin=$(printf '%s\n' "$meta" | sed -n '2p')
out="$PWD/claude-usage-$version.plasmoid"

# A fresh archive, so a file removed from package/ is not left over from last time.
rm -f "$out"
(
    cd package
    zip -r -q "$out" . -x '*__pycache__*' '*.pyc' '*~' '*.qmlc' '*.jsc'
)
echo "Built $(basename "$out")"

if [[ "$pack_only" -eq 1 ]]; then
    exit 0
fi

# Upgrade copies new files over the old install and leaves deleted ones behind.
if kpackagetool6 -t Plasma/Applet -l | grep -qx "$plugin"; then
    kpackagetool6 -t Plasma/Applet -r "$plugin"
fi
kpackagetool6 -t Plasma/Applet -i "$out"

if [[ "$restart" -eq 1 ]]; then
    echo "Restarting plasma-plasmashell"
    systemctl --user restart plasma-plasmashell
fi
echo "Done"
