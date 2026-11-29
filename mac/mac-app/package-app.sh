#!/bin/zsh
set -euo pipefail

SCRIPT_DIR="${0:A:h}"
PROJECT_ROOT="${SCRIPT_DIR:h}"
APP_PATH="${1:-${SCRIPT_DIR}/ComputerCTRL.app}"
APP_PATH="${APP_PATH:a}"
BUILD_PATH="${SCRIPT_DIR}/.build/release/ComputerCTRLHost"
APP_PARENT="${APP_PATH:h}"
APP_NAME="${APP_PATH:t}"
STAGING_PATH="${APP_PATH}.staging.$$"

if [[ "$APP_NAME" != *.app || "$APP_PARENT" == "/" || -L "$APP_PATH" ]]; then
  print -u2 "Refusing unsafe app output path: $APP_PATH"
  exit 2
fi
if [[ -e "$STAGING_PATH" || -L "$STAGING_PATH" ]]; then
  print -u2 "Refusing to overwrite existing staging path: $STAGING_PATH"
  exit 2
fi

function report_staging_artifact {
  if [[ -e "$STAGING_PATH" ]]; then
    print -u2 "Packaging did not complete; staging bundle preserved at $STAGING_PATH"
  fi
}
trap report_staging_artifact EXIT

cd "$SCRIPT_DIR"
swift build -c release

mkdir -p "$APP_PARENT"
mkdir -p "$STAGING_PATH/Contents/MacOS" "$STAGING_PATH/Contents/Resources/computerctrl"
cp "$BUILD_PATH" "$STAGING_PATH/Contents/MacOS/ComputerCTRL"
cp "$SCRIPT_DIR/Resources/Info.plist" "$STAGING_PATH/Contents/Info.plist"

for file in \
  computerctrl-actions.mjs \
  computerctrl-computer-use.mjs \
  computerctrl-mcp.mjs \
  computerctrl-openai.mjs \
  computerctrl.py \
  macos_native.py \
  macos_app_client.py \
  input_style.py \
  hud_overlay.py \
  kill_hotkey.py \
  session_lock.py
do
  cp "$PROJECT_ROOT/$file" "$STAGING_PATH/Contents/Resources/computerctrl/$file"
done

chmod 755 \
  "$STAGING_PATH/Contents/MacOS/ComputerCTRL" \
  "$STAGING_PATH/Contents/Resources/computerctrl/computerctrl-actions.mjs" \
  "$STAGING_PATH/Contents/Resources/computerctrl/computerctrl-computer-use.mjs" \
  "$STAGING_PATH/Contents/Resources/computerctrl/computerctrl-mcp.mjs" \
  "$STAGING_PATH/Contents/Resources/computerctrl/computerctrl-openai.mjs" \
  "$STAGING_PATH/Contents/Resources/computerctrl/computerctrl.py"
chmod 644 "$STAGING_PATH/Contents/Info.plist"
SIGN_IDENTITY="${COMPUTERCTRL_SIGN_IDENTITY:--}"
if [[ "$SIGN_IDENTITY" == "-" ]]; then
  print -u2 "Warning: ad-hoc signing can cause macOS permission records to change between builds."
fi
plutil -lint "$STAGING_PATH/Contents/Info.plist" >/dev/null
codesign --force --deep --options runtime --sign "$SIGN_IDENTITY" "$STAGING_PATH"
codesign --verify --deep --strict "$STAGING_PATH"

BACKUP_PATH=""
if [[ -e "$APP_PATH" || -L "$APP_PATH" ]]; then
  BACKUP_PATH="${APP_PATH}.previous.$(date +%Y%m%d-%H%M%S).$$"
  mv "$APP_PATH" "$BACKUP_PATH"
fi
if ! mv "$STAGING_PATH" "$APP_PATH"; then
  if [[ -n "$BACKUP_PATH" && ! -e "$APP_PATH" ]]; then mv "$BACKUP_PATH" "$APP_PATH"; fi
  exit 1
fi
trap - EXIT
print "Built $APP_PATH"
if [[ -n "$BACKUP_PATH" ]]; then print "Previous bundle preserved at $BACKUP_PATH"; fi
print "Open it with: open '$APP_PATH'"
