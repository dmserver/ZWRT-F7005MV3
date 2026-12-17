#!/usr/bin/env bash
# Build Stage-1 compact transit initramfs.itb for ZTE ZXHN F7005MV3 from source.
#
# Usage (PowerShell, in the folder where you cloned this repo):
#   wsl -u root -- bash scripts/wsl_build_f7005mv3.sh
# Root is only used to apt-install build dependencies; compiling runs as your normal WSL user.
# Results go to firmware/. Options (ZWRT_SRC, BUILD_DIR, ...): see wsl_build_common.sh.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/wsl_build_common.sh"

build_transit() {
  cd "$BUILD_DIR"
  echo "[*] Updating & installing feeds"
  ./scripts/feeds update -a
  ./scripts/feeds install -a

  echo "[*] Configuring zte_f7005mv3 compact transit initramfs"
  cat > .config <<'EOF'
CONFIG_TARGET_zte=y
CONFIG_TARGET_zte_zx279133=y
CONFIG_TARGET_zte_zx279133_DEVICE_zte_f7005mv3=y
CONFIG_TARGET_ROOTFS_INITRAMFS=y
CONFIG_CCACHE=y
EOF
  make defconfig
  make tools/missing-macros/clean
  rm -f "$ZWRT_OUT_SUBDIR"/*f7005mv3*

  echo "[*] Downloading sources & building (-j$JOBS)"
  make download -j"$JOBS"
  (set +o pipefail; yes "" | make target/linux/compile -j"$JOBS") || make target/linux/compile -j"$JOBS" < /dev/null
  make -j"$JOBS" < /dev/null
}

collect_transit() {
  zwrt_collect . '*f7005mv3*initramfs*.itb' zwrt-zte-zx279133-zte_f7005mv3-initramfs.itb
  zwrt_finish_collect .
}

zwrt_main build_f7005mv3.log build_transit collect_transit
