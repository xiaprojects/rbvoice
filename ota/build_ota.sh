#!/bin/bash
# ota/build_ota.sh DEB [OUTDIR]: make the OTA package from the DEB. Prints its path.
set -euo pipefail
COMPONENT="voiceia"

HERE=$(cd "$(dirname "$0")" && pwd)
DEB=$(realpath "$1")
OUTDIR=$(realpath -m "${2:-dist}")
VERSION=$(tr -d '[:space:]' < "$HERE/$COMPONENT.version")
[[ "$VERSION" =~ ^[0-9]+$ ]] || { echo "$COMPONENT.version is not a whole number: $VERSION" >&2; exit 1; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
STAGE="$WORK/root"
dpkg-deb -x "$DEB" "$STAGE"

INSTALLED=$(tr -d '[:space:]' < "$STAGE/opt/stratux/$COMPONENT.version") || {
  echo "the DEB has no /opt/stratux/$COMPONENT.version" >&2; exit 1; }
[ "$INSTALLED" = "$VERSION" ] || { echo "the DEB has number $INSTALLED, ota/ has $VERSION" >&2; exit 1; }

# What a builder may edit is only in /opt/addons/rbvoice/defaults: nothing here replaces it
[ ! -e "$STAGE/boot" ] && [ ! -e "$STAGE/opt/addons/rbvoice/bin/rbvoice.sh" ] || {
  echo "the DEB carries files a builder may edit" >&2; exit 1; }

# Files and links only, never folders: see "What an OTA package must not do".
(cd "$STAGE" && find . \( -type f -o -type l \) -printf '%P\0' | sort -z) > "$WORK/files"
mkdir -p "$OUTDIR"
OUT="$OUTDIR/$COMPONENT-$VERSION-$(date -u +%Y%m%d).tgz"
tar -C "$STAGE" --null --no-recursion -T "$WORK/files" \
    --owner=0 --group=0 --numeric-owner -czf "$OUT"
echo "$OUT"
