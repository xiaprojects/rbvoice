#!/bin/bash
# install-defaults.sh [ROOT]: puts each file of defaults/ in its place when the unit has none, and
# never touches one that is there. Run by `make install` and by the DEB. An OTA package cannot run it.
set -e
APP="${1:-}/opt/addons/rbvoice"
RB="${1:-}/boot/firmware/rb"
mkdir -p "$RB"
for default in "$APP"/defaults/*; do
  name=$(basename "$default")
  target="$RB/$name"
  [ "$name" = rbvoice.sh ] && target="$APP/bin/$name"
  if [ ! -e "$target" ]; then
    cp "$default" "$target"
    [ "$name" = rbvoice.sh ] && chmod 755 "$target"
    echo "installed $target"
  elif ! cmp -s "$default" "$target"; then
    echo "kept $target, which differs from $default"
  fi
done
exit 0
