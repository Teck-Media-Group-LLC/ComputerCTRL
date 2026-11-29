#!/usr/bin/env bash
# Launch a watchable desktop-in-a-container for computerctrl development.
# The agent drives it via `podman exec`; you watch live at http://127.0.0.1:6080/
#
# Two options:
#   1. dorowu LXDE image (default) — works out of the box, pulled from Docker Hub.
#   2. Fedora XFCE — build from sandbox/Containerfile.fedora-* (see bottom).
set -euo pipefail

NAME=${1:-ubud}
OUT=${2:-$PWD}            # host dir mounted at /out (screenshots land here)

# 1) LXDE image (noVNC served on container port 80 -> host 6080)
podman run -d --rm --name "$NAME" --shm-size=1g \
  -p 127.0.0.1:6080:80 \
  -v "$OUT":/out \
  docker.io/dorowu/ubuntu-desktop-lxde-vnc:latest

echo "waiting for desktop..."; sleep 8

# 2) Install the computerctrl runtime deps inside the container
podman exec "$NAME" bash -lc '
  apt-get update -q >/dev/null 2>&1 || true
  apt-get install -y -q xdotool imagemagick tesseract-ocr python3 python3-gi >/dev/null 2>&1
  echo "deps: $(which xdotool import tesseract python3 | tr "\n" " ")"
'

# 3) Drop the tool in
podman cp "$(dirname "$0")/../computerctrl.py" "$NAME":/root/computerctrl.py

cat <<EOF

sandbox '$NAME' up.
  watch:  http://127.0.0.1:6080/
  drive:  podman exec $NAME bash -lc 'cd /root && \\
            DISPLAY=:1 COMPUTERCTRL_BACKEND=x11 python3 computerctrl.py scan /out/scan.png'
  stop:   podman stop $NAME
EOF

# --- Fedora XFCE alternative (heavier; wnck can be finicky) -------------------
#   podman build -t computerctrl-sandbox-base -f sandbox/Containerfile.fedora-base .
#   podman build -t computerctrl-sandbox-vnc  -f sandbox/Containerfile.fedora-vnc  .
#   podman build -t computerctrl-sandbox-xfce -f sandbox/Containerfile.fedora-xfce .
