#!/bin/bash
# Remove the rave screensaver and return to the stock Omarchy one.
set -euo pipefail
AUTOSTART="$HOME/.config/hypr/autostart.lua"
if [[ -f $AUTOSTART ]]; then
  sed -i '/^-- >>> rave-screensaver >>>$/,/^-- <<< rave-screensaver <<<$/d' "$(readlink -f "$AUTOSTART")"
fi
rm -rf "$HOME/.local/share/rave-screensaver"
hyprctl reload >/dev/null || true
echo "Removed. Log out and back in so every app forgets the old PATH."
