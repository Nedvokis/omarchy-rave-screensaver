#!/bin/bash
# Install the rave screensaver for Omarchy.
# Run from a clone of this repository: ./install.sh
set -euo pipefail

DEST="$HOME/.local/share/rave-screensaver"
SRC="$(cd "$(dirname "$0")" && pwd)"
AUTOSTART="$HOME/.config/hypr/autostart.lua"
BEGIN="-- >>> rave-screensaver >>>"
END="-- <<< rave-screensaver <<<"

for cmd in python3 parec kitty hyprctl; do
  command -v "$cmd" >/dev/null || { echo "Missing: $cmd" >&2; exit 1; }
done

if [[ $SRC != "$DEST" ]]; then
  mkdir -p "$DEST/bin"
  install -m 644 "$SRC/rave.py" "$DEST/rave.py"
  install -m 755 "$SRC/bin/omarchy-screensaver" "$DEST/bin/omarchy-screensaver"
fi
chmod +x "$DEST/bin/omarchy-screensaver"

echo "Creating Python environment with numpy..."
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install --quiet --upgrade numpy

# Put our omarchy-screensaver in front of the stock one for everything Hyprland starts.
mkdir -p "$(dirname "$AUTOSTART")"
if [[ ! -e $AUTOSTART ]]; then
  touch "$AUTOSTART" "$DEST/.created-autostart"   # uninstall removes the file again
fi
if ! grep -qF -- "$BEGIN" "$AUTOSTART"; then
  cp "$(readlink -f "$AUTOSTART")" "$DEST/autostart.lua.before-rave"   # copy of your file as it was
  cat >>"$AUTOSTART" <<LUA

$BEGIN
local rave_bin = os.getenv("HOME") .. "/.local/share/rave-screensaver/bin"
local rave_path = { rave_bin }
for entry in (os.getenv("PATH") or ""):gmatch("[^:]+") do
  if entry ~= rave_bin then table.insert(rave_path, entry) end
end
hl.env("PATH", table.concat(rave_path, ":"))
$END
LUA
fi
hyprctl reload >/dev/null || true

term=$(xdg-terminal-exec --print-id 2>/dev/null || true)
[[ $term == *kitty* ]] || echo "Note: your default terminal is not kitty ($term). The rave screensaver only runs in kitty; Omarchy will keep showing the stock one."

echo "Installed. Try it now: omarchy-launch-screensaver force"
