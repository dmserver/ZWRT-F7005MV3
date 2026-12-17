# shellcheck shell=bash
# Shared logic for wsl_build_f7005mv3.sh (Lite + transit initramfs) and
# wsl_build_f7005mv3_full.sh (Full iStore). Sourced by those scripts, not run directly.
#
# Mirrors .github/workflows/build-zwrt-f7005mv3.yml so a local WSL/Linux build produces
# the same firmware as CI, straight from a fresh clone of this repo:
#   1. installs the apt build dependencies (needs root or sudo; skipped once present)
#   2. compiles as a NON-root user (OpenWrt refuses to build as root)
#   3. clones / updates vhu231/ZWRT-Mod@next in a Linux-filesystem build dir
#   4. copies the images back into <this repo>/firmware/{lite,full}/ with the canonical
#      names the flashing scripts expect, and regenerates sha256sums
#
# Optional environment overrides:
#   ZWRT_SRC=/path    build from an existing local ZWRT tree (rsync'ed into BUILD_DIR)
#                     instead of cloning upstream, e.g. ZWRT_SRC=/mnt/c/src/ZWRT
#   ZWRT_REPO=url     source git URL       (default https://github.com/vhu231/ZWRT-Mod.git)
#   ZWRT_BRANCH=name  upstream branch      (default next)
#   BUILD_USER=name   non-root user to compile as when started as root (default: auto)
#   BUILD_DIR=/path   build tree, must be on a Linux filesystem (default ~BUILD_USER/zwrt-build)
#   SHARED_DL_DIR=/p  shared OpenWrt dl/ cache across build dirs (auto-used if ~BUILD_USER/zwrt-shared-dl exists)
#   SHARED_CCACHE_DIR shared OpenWrt .ccache/ dir across build dirs (auto-used if ~BUILD_USER/zwrt-shared-ccache exists)
#   JOBS=N            parallel make jobs   (default: nproc)
#   SKIP_DEPS=1       don't check / install apt build dependencies

# Windows PATH entries leaked into WSL (spaces, parentheses) break the OpenWrt build.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ZWRT_REPO="${ZWRT_REPO:-https://github.com/vhu231/ZWRT-Mod.git}"
ZWRT_BRANCH="${ZWRT_BRANCH:-next}"
ZWRT_SRC="${ZWRT_SRC:-}"
JOBS="${JOBS:-$(nproc)}"
# Marker inside .git/ proving BUILD_DIR is a clone this script manages (safe to reset).
ZWRT_MARKER=".git/zwrt-f7005mv3-build"
ZWRT_OUT_SUBDIR="bin/targets/zte/zx279133"
export REPO_DIR ZWRT_REPO ZWRT_BRANCH ZWRT_SRC JOBS ZWRT_MARKER ZWRT_OUT_SUBDIR

ZWRT_DEPS=(
  ack antlr3 asciidoc autoconf automake autopoint binutils bison build-essential
  bzip2 ccache clang cmake cpio curl device-tree-compiler fastjar flex gawk gettext
  git libgnutls28-dev gperf haveged help2man intltool libelf-dev libglib2.0-dev
  libgmp-dev libltdl-dev libmpc-dev libmpfr-dev libncurses-dev libpython3-dev
  libreadline-dev libssl-dev libtool libyaml-dev lld llvm lrzsz
  ninja-build p7zip p7zip-full patch pkgconf python3 python3-pip python3-ply
  python3-docutils python3-pyelftools qemu-utils re2c rsync scons squashfs-tools
  subversion swig texinfo unzip vim wget xmlto xxd zlib1g-dev zstd file
)

zwrt_log() { printf '\n=== %s ===\n' "$*"; }
zwrt_die() { printf '\n[ERROR] %s\n' "$*" >&2; exit 1; }

zwrt_as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    zwrt_die "Root is needed to install build dependencies. Re-run as root, e.g. from PowerShell in the repo folder:
    wsl -u root -- bash scripts/$(basename "$0")
  or set SKIP_DEPS=1 if they are already installed."
  fi
}

zwrt_install_deps() {
  if [ "${SKIP_DEPS:-0}" = "1" ]; then
    echo "[*] SKIP_DEPS=1: not checking build dependencies."
    return
  fi
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "[!] apt-get not found: install the OpenWrt build dependencies manually (see ZWRT_DEPS in $0)."
    return
  fi
  local pkgs=("${ZWRT_DEPS[@]}") missing=() avail=() p
  if [ "$(dpkg --print-architecture)" = "amd64" ]; then
    pkgs+=(gcc-multilib g++-multilib lib32gcc-s1 libc6-dev-i386)
  fi
  for p in "${pkgs[@]}"; do
    [ "$(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null)" = "installed" ] || missing+=("$p")
  done
  if [ "${#missing[@]}" -eq 0 ]; then
    echo "[+] All build dependencies are already installed."
    return
  fi
  zwrt_log "Installing ${#missing[@]} missing build dependencies"
  export DEBIAN_FRONTEND=noninteractive
  zwrt_as_root apt-get update -y
  for p in "${missing[@]}"; do
    if apt-cache show "$p" >/dev/null 2>&1; then avail+=("$p"); else echo "[!] Package not available on this distro, skipping: $p"; fi
  done
  if [ "${#avail[@]}" -gt 0 ]; then
    zwrt_as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${avail[@]}"
  fi
}

# Decide which non-root account compiles, and where.
zwrt_pick_build_user() {
  if [ "$(id -u)" -ne 0 ]; then
    BUILD_USER="$(id -un)"
  elif [ -z "${BUILD_USER:-}" ]; then
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
      BUILD_USER="$SUDO_USER"
    else
      BUILD_USER="$(getent passwd | sort -t: -k3,3n \
        | awk -F: '$3 >= 1000 && $3 < 60000 && $7 !~ /(nologin|false)$/ { print $1 ":" $6 }' \
        | while IFS=: read -r u h; do if [ -d "$h" ]; then echo "$u"; break; fi; done)"
    fi
    if [ -z "$BUILD_USER" ]; then
      BUILD_USER="zwrt"
      echo "[*] No regular user found: creating build user '$BUILD_USER'."
      useradd -m -s /bin/bash "$BUILD_USER"
    fi
  fi
  getent passwd "$BUILD_USER" >/dev/null || zwrt_die "BUILD_USER '$BUILD_USER' does not exist."
  [ "$(id -u "$BUILD_USER")" -ne 0 ] || zwrt_die "BUILD_USER must not be root (OpenWrt refuses to build as root)."
  BUILD_HOME="$(getent passwd "$BUILD_USER" | cut -d: -f6)"
  BUILD_DIR="${BUILD_DIR:-$BUILD_HOME/zwrt-build}"
  case "$BUILD_DIR" in
    /mnt/[a-zA-Z]/*|/mnt/[a-zA-Z])
      zwrt_die "BUILD_DIR=$BUILD_DIR is on a Windows drive. OpenWrt needs a case-sensitive Linux filesystem: use a path under your WSL home (the default ~/zwrt-build)." ;;
  esac
  export BUILD_USER BUILD_HOME BUILD_DIR
  if [ "$(id -u)" -eq 0 ] && [ ! -e "$BUILD_DIR" ]; then
    mkdir -p "$BUILD_DIR" && chown "$BUILD_USER": "$BUILD_DIR"
  fi
  echo "[+] Build user: $BUILD_USER   Build dir: $BUILD_DIR   Jobs: $JOBS"
}

zwrt_as_builder() {
  local script
  script="set -euo pipefail; umask 022; $(declare -f); $(printf '%s; ' "$@")"
  if [ "$(id -u)" -ne 0 ]; then
    bash -c "$script"
    return
  fi
  local envs=(
    "HOME=$BUILD_HOME" "USER=$BUILD_USER" "LOGNAME=$BUILD_USER" "PATH=$PATH"
    "REPO_DIR=$REPO_DIR" "BUILD_DIR=$BUILD_DIR" "JOBS=$JOBS" "ZWRT_SRC=$ZWRT_SRC" "ZWRT_REPO=$ZWRT_REPO"
    "ZWRT_BRANCH=$ZWRT_BRANCH" "ZWRT_MARKER=$ZWRT_MARKER" "ZWRT_OUT_SUBDIR=$ZWRT_OUT_SUBDIR"
    "LEDE_CACHE=${LEDE_CACHE:-}"
    "SHARED_DL_DIR=${SHARED_DL_DIR:-}" "SHARED_CCACHE_DIR=${SHARED_CCACHE_DIR:-}"
  )
  if command -v runuser >/dev/null 2>&1; then
    (cd / && runuser -u "$BUILD_USER" -- env -i "${envs[@]}" bash -c "$script")
  else
    (cd / && su -s /bin/bash "$BUILD_USER" -c "$(printf '%q ' env -i "${envs[@]}" bash -c "$script")")
  fi
}

# --- runs as BUILD_USER ---------------------------------------------------------------
zwrt_prepare_source() {
  mkdir -p "$BUILD_DIR"
  if [ -n "$ZWRT_SRC" ]; then
    echo "[*] Syncing local ZWRT tree $ZWRT_SRC -> $BUILD_DIR"
    [ -f "$ZWRT_SRC/feeds.conf.default" ] || { echo "[ERROR] ZWRT_SRC=$ZWRT_SRC is not a ZWRT source tree." >&2; exit 1; }
    rsync -a --delete --chmod=go-w \
      --exclude="/bin/" --exclude="/build_dir/" --exclude="/staging_dir/" --exclude="/tmp/" \
      --exclude="/dl/" --exclude="/feeds/" --exclude="/package/feeds/" --exclude="/.ccache/" \
      --exclude="/.config" --exclude="/.config.old" \
      --exclude="/private-key.pem" --exclude="/public-key.pem" \
      "${ZWRT_SRC%/}/" "$BUILD_DIR/"
    if git -C "$BUILD_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      echo "[*] Restoring git-recorded file permissions in $BUILD_DIR"
      python3 - "$BUILD_DIR" <<'PY'
import os, subprocess, sys
from pathlib import Path

root = Path(sys.argv[1])
out = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z", "-s"])
fixed = 0
for rec in out.split(b"\0"):
    if not rec:
        continue
    meta, rel = rec.split(b"\t", 1)
    mode_s = meta.split(b" ", 1)[0]
    if mode_s == b"100644":
        want = 0o644
    elif mode_s == b"100755":
        want = 0o755
    else:
        continue
    p = root / os.fsdecode(rel)
    if p.is_file() and not p.is_symlink():
        cur = p.stat().st_mode & 0o7777
        if cur != want:
            os.chmod(p, want)
            fixed += 1
print(f"[+] Normalized git file modes on {fixed} file(s)")
PY
    fi
  elif [ -f "$BUILD_DIR/$ZWRT_MARKER" ]; then
    echo "[*] Updating $BUILD_DIR to $ZWRT_REPO@$ZWRT_BRANCH (keeping dl/, staging_dir/ and build_dir/ for a faster rebuild)"
    git -C "$BUILD_DIR" fetch --depth 1 "$ZWRT_REPO" "$ZWRT_BRANCH"
    git -C "$BUILD_DIR" reset --hard FETCH_HEAD
    # Remove any untracked patch files or custom rootfs overlay left behind by previous runs
    git -C "$BUILD_DIR" clean -fd -e package/feeds package/
    rm -rf "$BUILD_DIR/files"
  elif [ -z "$(ls -A "$BUILD_DIR")" ]; then
    echo "[*] Cloning $ZWRT_REPO@$ZWRT_BRANCH into $BUILD_DIR"
    git clone --depth 1 -b "$ZWRT_BRANCH" "$ZWRT_REPO" "$BUILD_DIR"
    touch "$BUILD_DIR/$ZWRT_MARKER"
  else
    cat >&2 <<EOF
[ERROR] $BUILD_DIR already exists but was not created by this script, so it will not be
        overwritten. Either:
          - build from that tree:        ZWRT_SRC=/path/to/your/ZWRT  (it is rsync'ed in), or
          - use another directory:       BUILD_DIR=\$HOME/zwrt-build-f7005mv3, or
          - delete / rename $BUILD_DIR and run again.
EOF
    exit 1
  fi
  if git -C "$BUILD_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    echo "[+] ZWRT source: $(git -C "$BUILD_DIR" log -1 --format='%h %s (%cd)' --date=short)"
  fi

  # Link shared dl/ and .ccache/ across multi-board build directories when configured or present
  local sdl="${SHARED_DL_DIR:-}" scc="${SHARED_CCACHE_DIR:-}"
  if [ -z "$sdl" ] && [ -d "$HOME/zwrt-shared-dl" ]; then sdl="$HOME/zwrt-shared-dl"; fi
  if [ -z "$scc" ] && [ -d "$HOME/zwrt-shared-ccache" ]; then scc="$HOME/zwrt-shared-ccache"; fi
  if [ -n "$sdl" ]; then
    mkdir -p "$sdl"
    if [ -d "$BUILD_DIR/dl" ] && [ ! -L "$BUILD_DIR/dl" ]; then
      cp -rn "$BUILD_DIR/dl/." "$sdl/" 2>/dev/null || true
      rm -rf "$BUILD_DIR/dl"
    fi
    ln -snf "$sdl" "$BUILD_DIR/dl"
    echo "[+] Shared dl/ cache    : $BUILD_DIR/dl -> $sdl"
  fi
  if [ -n "$scc" ]; then
    mkdir -p "$scc"
    if [ -d "$BUILD_DIR/.ccache" ] && [ ! -L "$BUILD_DIR/.ccache" ]; then
      cp -rn "$BUILD_DIR/.ccache/." "$scc/" 2>/dev/null || true
      rm -rf "$BUILD_DIR/.ccache"
    fi
    ln -snf "$scc" "$BUILD_DIR/.ccache"
    CCACHE_DIR="$scc" ccache -M 10G >/dev/null 2>&1 || true
    echo "[+] Shared .ccache/ dir : $BUILD_DIR/.ccache -> $scc"
  fi
}

# ---------------------------------------------------------------------------------------

zwrt_collect() {  # $1 = edition dir, $2 = glob, $3 = canonical file name
  local out="$REPO_DIR/firmware/$1" matches
  mapfile -t matches < <(compgen -G "$BUILD_DIR/$ZWRT_OUT_SUBDIR/$2" || true)
  [ "${#matches[@]}" -ge 1 ] || zwrt_die "Build finished but no '$2' was produced in $BUILD_DIR/$ZWRT_OUT_SUBDIR"
  [ "${#matches[@]}" -eq 1 ] || echo "[!] Several files match '$2', using ${matches[-1]##*/}"
  mkdir -p "$out"
  cp -f "${matches[-1]}" "$out/$3"
  echo "[+] firmware/$1/$3  <-  ${matches[-1]##*/}"
}

zwrt_finish_collect() {  # $1 = edition dir
  local out="$REPO_DIR/firmware/$1"
  (cd "$out" && sha256sum zwrt-* > sha256sums)
  if [ "$(id -u)" -eq 0 ]; then
    chown --reference="$REPO_DIR" "$out" "$out"/* 2>/dev/null || true
  fi
  ls -lh "$out"
}

zwrt_main() {
  local log_name="$1" build_fn="$2" collect_fn="$3"
  case "$(uname -s)" in
    Linux) ;;
    *) zwrt_die "Run this inside WSL (Debian/Ubuntu) or Linux, not $(uname -s). From PowerShell in the repo folder:
    wsl -u root -- bash scripts/$(basename "$0")" ;;
  esac
  LOG="$REPO_DIR/$log_name"
  : > "$LOG"
  exec > >(tee -a "$LOG") 2>&1
  trap 'rc=$?; [ "$rc" -eq 0 ] || printf "\n[ERROR] Build failed (exit %s). Full log: %s\n" "$rc" "$LOG" >&2' EXIT
  echo "[*] Repo: $REPO_DIR   Log: $LOG"

  zwrt_log "[1/4] Build dependencies"
  zwrt_install_deps
  zwrt_pick_build_user

  zwrt_log "[2/4] ZWRT source"
  zwrt_as_builder zwrt_prepare_source

  zwrt_log "[3/4] Configure & build (this takes a while; first build downloads several GB)"
  zwrt_as_builder "$build_fn"

  zwrt_log "[4/4] Copying images into firmware/"
  "$collect_fn"
  zwrt_log "BUILD COMPLETE"
}
