#!/usr/bin/env bash
# Build ZWRT for ZTE ZXHN F7005MV3 from source: Full edition (no iStore, SquashFS 1M, Mesh + tuning).
# Only sysupgrade.bin is built; Stage 1 flashing uses the transit initramfs.itb.
#
# Usage (PowerShell, in the folder where you cloned this repo):
#   wsl -u root -- bash scripts/wsl_build_f7005mv3_full.sh
# Root is only used to apt-install build dependencies; compiling runs as your normal WSL user.
# Results go to firmware/. Options (ZWRT_SRC, BUILD_DIR, ...): see wsl_build_common.sh.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/wsl_build_common.sh"

build_full() {
  cd "$BUILD_DIR"

  echo "[*] Applying upstream CVE package updates (busybox 1.38.0, procd 2026-06-17, ppp 2.5.3, ethtool 7.1)"
  bash "$REPO_DIR/scripts/apply_upstream_cve_updates.sh" "$BUILD_DIR"

  echo "[*] Ensuring Linux 7.3.x kmod-fs-netfs / kmod-fs-cifs packaging"
  python3 - <<'PY'
from pathlib import Path
p = Path("package/kernel/linux/modules/fs.mk")
s = p.read_text()
if "+kmod-fs-netfs\nendef" not in s:
    s = s.replace("    +kmod-dnsresolver\nendef", "    +kmod-dnsresolver \\\n    +kmod-fs-netfs\nendef")
s = s.replace("FILES:=$(if $(K618),,$(LINUX_DIR)/fs/netfs/netfs.ko)", "FILES:=$(LINUX_DIR)/fs/netfs/netfs.ko")
s = s.replace("AUTOLOAD:=$(if $(K618),,$(call AutoLoad,28,netfs))", "AUTOLOAD:=$(call AutoLoad,28,netfs)")
p.write_text(s)
PY

  echo "[*] Staging custom rootfs overlay (95-zwrt-f7005mv3-tuning & LAN br-lan multicast NOTRACK)"
  rm -rf "$BUILD_DIR/files" "$BUILD_DIR/package/luci-theme-winbox"
  if [ -d "$REPO_DIR/files" ]; then
    cp -a "$REPO_DIR/files" "$BUILD_DIR/files"
    find "$BUILD_DIR/files" -type f -exec sed -i 's/\r$//' {} +
    find "$BUILD_DIR/files" -type d -exec chmod 0755 {} +
    find "$BUILD_DIR/files" -type f -exec chmod 0644 {} +
    if [ -d "$BUILD_DIR/files/etc/uci-defaults" ]; then
      find "$BUILD_DIR/files/etc/uci-defaults" -type f -exec chmod 0755 {} +
    fi
  fi
  rm -rf build_dir/target-*/linux-*/base-files bin/targets/*/*/packages/base-files*.apk

  echo "[*] Adding extension feed for luci-app-filetransfer & luci-app-argon-config (no iStore feed)"
  if ! grep -q '^src-git third ' feeds.conf.default; then
    cat >> feeds.conf.default <<'EOF'
src-git third https://github.com/jjm2473/openwrt-third.git;main
EOF
  fi
  echo "[*] Updating & installing feeds"
  ./scripts/feeds update -a

  echo "[*] Upgrading luci-app-openvpn-server to 3.0.1-r4 (coolsnowwolf/luci@openwrt-25.12: LuCI 25.12 JS, APK-clean, non-blocking PKI)"
  local ovpn_luci_cache="/tmp/lede_luci_ovpn"
  if [ ! -d "$ovpn_luci_cache/.git" ]; then
    rm -rf "$ovpn_luci_cache"
    git clone --depth 1 --no-checkout --filter=blob:none --sparse -b openwrt-25.12 https://github.com/coolsnowwolf/luci.git "$ovpn_luci_cache"
    git -C "$ovpn_luci_cache" sparse-checkout set applications/luci-app-openvpn-server
    git -C "$ovpn_luci_cache" checkout -q
  fi
  rm -rf feeds/luci/applications/luci-app-openvpn-server
  cp -a "$ovpn_luci_cache/applications/luci-app-openvpn-server" feeds/luci/applications/luci-app-openvpn-server
  rm -f bin/packages/*/luci/luci-app-openvpn-server*.apk bin/packages/*/luci/luci-i18n-openvpn-server*.apk

  ./scripts/feeds update -i luci
  ./scripts/feeds install -a

  echo "[*] Configuring zte_f7005mv3 Full (no iStore, SquashFS 1024K, EasyMesh controller + extra apps)"
  cat > .config <<'EOF'
CONFIG_TARGET_zte=y
CONFIG_TARGET_zte_zx279133=y
CONFIG_TARGET_zte_zx279133_DEVICE_zte_f7005mv3=y
# Transit initramfs.itb is built separately by wsl_build_f7005mv3.sh
# CONFIG_TARGET_ROOTFS_INITRAMFS is not set
# 1 MiB SquashFS XZ block size (~8%-12% smaller rootfs, more free /overlay space)
CONFIG_TARGET_SQUASHFS_BLOCK_SIZE=1024
CONFIG_DEVEL=y
CONFIG_CCACHE=y

# Theme & storage/NAS LuCI apps (no iStore)
CONFIG_PACKAGE_luci-theme-argon=y
CONFIG_PACKAGE_luci-app-argon-config=y
CONFIG_PACKAGE_luci-i18n-argon-config-zh-cn=y
CONFIG_PACKAGE_luci-app-diskman=y
CONFIG_PACKAGE_luci-i18n-diskman-zh-cn=y
CONFIG_PACKAGE_luci-app-filetransfer=y
CONFIG_PACKAGE_luci-i18n-filetransfer-zh-cn=y
CONFIG_PACKAGE_luci-app-samba4=y
CONFIG_PACKAGE_luci-i18n-samba4-zh-cn=y
CONFIG_PACKAGE_luci-app-cifs-mount=y
CONFIG_PACKAGE_luci-i18n-cifs-mount-zh-cn=y
CONFIG_PACKAGE_luci-app-vsftpd=y
CONFIG_PACKAGE_luci-i18n-vsftpd-zh-cn=y
CONFIG_PACKAGE_vsftpd=y
CONFIG_PACKAGE_luci-compat=y
CONFIG_PACKAGE_luci-lib-ipkg=y
CONFIG_PACKAGE_luci-ssl-openssl=y

# ZWRT built-in & router apps (no Mesh packages on F7005MV3)
CONFIG_PACKAGE_luci-app-zte-iptv=y
CONFIG_PACKAGE_luci-i18n-zte-iptv-zh-cn=y
CONFIG_PACKAGE_luci-app-prism=y
CONFIG_PACKAGE_luci-app-flowproxy=y
CONFIG_PACKAGE_luci-app-fwupdate=y
CONFIG_PACKAGE_luci-app-zte-audit=y
CONFIG_PACKAGE_luci-app-lumen=y
CONFIG_PACKAGE_luci-app-cpufreq=y
CONFIG_PACKAGE_luci-i18n-cpufreq-zh-cn=y
CONFIG_PACKAGE_luci-app-ramfree=y
CONFIG_PACKAGE_luci-i18n-ramfree-zh-cn=y
CONFIG_PACKAGE_luci-app-ttyd=y
CONFIG_PACKAGE_luci-i18n-ttyd-zh-cn=y
CONFIG_PACKAGE_luci-app-ddns=y
CONFIG_PACKAGE_luci-i18n-ddns-zh-cn=y
CONFIG_PACKAGE_ddns-scripts-services=y
CONFIG_PACKAGE_luci-app-upnp=y
CONFIG_PACKAGE_luci-i18n-upnp-zh-cn=y
CONFIG_PACKAGE_luci-app-wol=y
CONFIG_PACKAGE_luci-i18n-wol-zh-cn=y
CONFIG_PACKAGE_luci-app-vlmcsd=y
CONFIG_PACKAGE_luci-i18n-vlmcsd-zh-cn=y
CONFIG_PACKAGE_vlmcsd=y

# OpenVPN Server (NOTE: do NOT select kmod-tun explicitly; ZWRT kmod-npu-tun PROVIDES kmod-tun with NPU XDP acceleration.
# Also disable out-of-tree ovpn-dco backport which fails against Linux 7.3.x and is superseded by kmod-npu-tun.)
CONFIG_PACKAGE_luci-app-openvpn-server=y
CONFIG_PACKAGE_luci-i18n-openvpn-server-zh-cn=y
CONFIG_PACKAGE_openvpn-openssl=y
# CONFIG_OPENVPN_openssl_ENABLE_DCO is not set
CONFIG_PACKAGE_openvpn-easy-rsa=y
CONFIG_PACKAGE_openssl-util=y
CONFIG_PACKAGE_kmod-crypto-chacha20poly1305=y

# Memory & diagnostics
CONFIG_PACKAGE_zram-swap=y
CONFIG_PACKAGE_kmod-zram=y
CONFIG_PACKAGE_kmod-inet-diag=y
CONFIG_PACKAGE_kmod-tcp-bbr=y
CONFIG_PACKAGE_ucode-mod-socket=y
CONFIG_PACKAGE_ss=y

# USB storage & filesystems (F7005MV3 has USB 3.0 + USB 2.0)
CONFIG_PACKAGE_kmod-usb-storage=y
CONFIG_PACKAGE_kmod-usb-storage-extras=y
CONFIG_PACKAGE_kmod-usb-storage-uas=y
CONFIG_PACKAGE_kmod-fs-ext4=y
CONFIG_PACKAGE_kmod-fs-exfat=y
CONFIG_PACKAGE_kmod-fs-ntfs3=y
CONFIG_PACKAGE_kmod-fs-vfat=y
CONFIG_PACKAGE_kmod-fs-cifs=y
CONFIG_PACKAGE_ntfs3-mount=y
CONFIG_PACKAGE_automount=y
CONFIG_PACKAGE_autosamba=y

# CLI & runtime utilities
CONFIG_PACKAGE_bash=y
CONFIG_PACKAGE_unzip=y
CONFIG_PACKAGE_coreutils-timeout=y
CONFIG_PACKAGE_curl=y
CONFIG_PACKAGE_htop=y
CONFIG_PACKAGE_iperf3=y
CONFIG_PACKAGE_openssh-sftp-server=y
CONFIG_PACKAGE_nano=y
CONFIG_PACKAGE_lsblk=y
CONFIG_PACKAGE_blkid=y

#add app info
CONFIG_PACKAGE_kmod-usb-net-rndis=y
CONFIG_PACKAGE_luci-app-dufs=y
CONFIG_PACKAGE_luci-app-smartdns=y
CONFIG_PACKAGE_luci-app-adguardhome=y
EOF
  make defconfig
  rm -f "$ZWRT_OUT_SUBDIR"/*f7005mv3*

  echo "[*] Downloading sources & building (-j$JOBS)"
  make download -j"$JOBS"
  if compgen -G "staging_dir/toolchain-*/bin/*-gcc" >/dev/null; then
    (set +o pipefail; yes "" | make target/linux/compile -j"$JOBS") || make target/linux/compile -j"$JOBS" < /dev/null
  fi
  (set +o pipefail; yes "" | make -j"$JOBS") || make -j"$JOBS" < /dev/null
}

collect_full() {
  zwrt_collect . '*f7005mv3*squashfs-sysupgrade.bin' zwrt-zte-zx279133-zte_f7005mv3-squashfs-sysupgrade.bin
  zwrt_collect . '*f7005mv3*.manifest'               zwrt-zte-zx279133-zte_f7005mv3.manifest
  zwrt_finish_collect .
}

zwrt_main build_f7005mv3_full.log build_full collect_full
