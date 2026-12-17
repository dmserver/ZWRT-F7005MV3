#!/usr/bin/env bash
# Sync selected upstream security/CVE package updates from coolsnowwolf/lede into a ZWRT tree:
#   - busybox   1.37.0 -> 1.38.0
#   - dropbear  -> 2026.94 (skipped if upstream ZWRT is already >= 2026.94, e.g. 2026.95)
#   - procd     2026-03-13 -> 2026-06-17 (preserving ZWRT @USE_SECCOMP and procd.sh)
#   - ppp       2.5.2 -> 2.5.3
#   - ethtool   6.15 -> 7.1
#
# Usage: bash scripts/apply_upstream_cve_updates.sh [ZWRT_DIR]
set -euo pipefail

ZWRT_DIR="${1:-.}"
LEDE_REPO="${LEDE_REPO:-https://github.com/coolsnowwolf/lede.git}"
LEDE_COMMIT="${LEDE_COMMIT:-e983c2b7bfd831f552a5b6f368d30fa7d55c58ad}"
LEDE_CACHE="${LEDE_CACHE:-/tmp/lede_pkgs/lede}"

SYNC_DIRS=(
  package/utils/busybox
  package/network/services/ppp
  package/network/utils/ethtool
)

if [ ! -f "$ZWRT_DIR/feeds.conf.default" ]; then
  echo "[ERROR] '$ZWRT_DIR' does not look like a ZWRT/OpenWrt source tree." >&2
  exit 1
fi

# Only pull dropbear from LEDE if upstream ZWRT is older than 2026.94
cur_dropbear="$(sed -n 's/^PKG_VERSION:=//p' "$ZWRT_DIR/package/network/services/dropbear/Makefile" 2>/dev/null | head -n1 || true)"
if [ -n "$cur_dropbear" ] && printf '%s\n%s\n' "2026.94" "$cur_dropbear" | sort -V -C 2>/dev/null; then
  echo "[*] Keeping upstream ZWRT dropbear ${cur_dropbear} (>= 2026.94)"
else
  SYNC_DIRS+=(package/network/services/dropbear)
fi

if [ ! -d "$LEDE_CACHE/.git" ] || [ "$(git -C "$LEDE_CACHE" rev-parse HEAD 2>/dev/null || true)" != "$LEDE_COMMIT" ]; then
  echo "[*] Sparse-cloning coolsnowwolf/lede@${LEDE_COMMIT:0:10} into $LEDE_CACHE"
  rm -rf "$LEDE_CACHE"
  mkdir -p "$(dirname "$LEDE_CACHE")"
  git clone --no-checkout --filter=blob:none --sparse "$LEDE_REPO" "$LEDE_CACHE"
  git -C "$LEDE_CACHE" fetch --depth 1 origin "$LEDE_COMMIT"
  git -C "$LEDE_CACHE" sparse-checkout set \
    package/utils/busybox \
    package/network/services/dropbear \
    package/network/services/ppp \
    package/network/utils/ethtool \
    package/system/procd
  git -C "$LEDE_CACHE" checkout -q "$LEDE_COMMIT"
else
  echo "[*] Reusing cached coolsnowwolf/lede@${LEDE_COMMIT:0:10} at $LEDE_CACHE"
fi

for rel in "${SYNC_DIRS[@]}"; do
  echo "[*] Syncing $rel"
  rm -rf "$ZWRT_DIR/$rel"
  mkdir -p "$(dirname "$ZWRT_DIR/$rel")"
  cp -a "$LEDE_CACHE/$rel" "$ZWRT_DIR/$rel"
done

cur_procd="$(sed -n 's/^PKG_SOURCE_DATE:=//p' "$ZWRT_DIR/package/system/procd/Makefile" 2>/dev/null | head -n1 || true)"
if [ -n "$cur_procd" ] && [[ "$cur_procd" < "2026-06-17" ]]; then
  echo "[*] Bumping package/system/procd ${cur_procd} -> 2026-06-17 (preserving ZWRT @USE_SECCOMP & procd.sh)"
  python3 - "$ZWRT_DIR/package/system/procd/Makefile" "$LEDE_CACHE/package/system/procd/Makefile" <<'PY'
import re, sys
from pathlib import Path

dst_p, src_p = Path(sys.argv[1]), Path(sys.argv[2])
dst = dst_p.read_text()
src = src_p.read_text()

for key in ("PKG_SOURCE_DATE", "PKG_SOURCE_VERSION"):
    m = re.search(rf"^{key}:=.*$", src, re.M)
    if not m:
        raise SystemExit(f"Missing {key} in {src_p}")
    dst, n = re.subn(rf"^{key}:=.*$", m.group(0), dst, count=1, flags=re.M)
    if n != 1:
        raise SystemExit(f"Failed to update {key} in {dst_p}")

# ZWRT (OpenWrt 25.12+) packs git checkouts as .tar.zst rather than LEDE's .tar.xz,
# so use the verified .tar.zst SHA-256 for procd 2026-06-17 (60fdbf00e924fff0a510c4ec31c520d35e69bfe1).
zst_hash = "bd9e510b303b58f1edb1bfc4629e523f9a96c80a5b66cf5c972f9245bfec5596"
dst, n = re.subn(r"^PKG_MIRROR_HASH:=.*$", f"PKG_MIRROR_HASH:={zst_hash}", dst, count=1, flags=re.M)
if n != 1:
    raise SystemExit(f"Failed to update PKG_MIRROR_HASH in {dst_p}")

dst_p.write_text(dst)
PY
else
  echo "[*] Keeping upstream ZWRT procd ${cur_procd} (>= 2026-06-17)"
fi

echo "[+] Upstream CVE package updates complete"
