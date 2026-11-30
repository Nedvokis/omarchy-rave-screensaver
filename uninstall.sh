#!/bin/bash
# Remove the rave screensaver and return to the stock Omarchy one.
# Only what install.sh added is removed; your own settings stay as they are.
set -euo pipefail
DEST="$HOME/.local/share/rave-screensaver"
AUTOSTART="$HOME/.config/hypr/autostart.lua"

# Close a running rave screensaver and give back "stay awake" if it was holding it for music.
pkill -f "$DEST/rave.py" 2>/dev/null || true
mark="${XDG_RUNTIME_DIR:-/tmp}/rave-idle-held"
if [[ -e $mark ]]; then
  omarchy-shell -q idle enable || true
  rm -f "$mark"
fi

if [[ -f $AUTOSTART ]]; then
  file="$(readlink -f "$AUTOSTART")"
  sed -i '/^-- >>> rave-screensaver >>>$/,/^-- <<< rave-screensaver <<<$/d' "$file"
  # install.sh adds an empty line before its block; drop it if the file now ends with one.
  sed -i -e :a -e '/^\n*$/{$d;N;ba' -e '}' "$file"
  if [[ -e $DEST/.created-autostart && ! -s $file ]]; then
    rm -f "$AUTOSTART"
  fi
fi

rm -rf "$DEST"
hyprctl reload >/dev/null 2>&1 || true

# Check that the stock screensaver is what Omarchy will start now.
if [[ $(command -v omarchy-screensaver || true) == "$DEST/bin/omarchy-screensaver" ]]; then
  echo "Warning: this shell still finds the rave screensaver; open a new terminal." >&2
fi
echo "Removed. The stock Omarchy screensaver is back."
