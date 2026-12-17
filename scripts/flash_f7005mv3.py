#!/usr/bin/env python3
"""
ZTE ZXHN F7005MV3 No-TTL (Pure Telnet -> bootweb + ZWRT Initramfs -> Sysupgrade) Flasher
Two-stage safe flashing workflow:
  Stage 0: Ensure full MTD backup exists (runs backup_all_mtd.py if needed) & validate firmware
  Stage 1: Over stock Telnet:
           - Verify F7005MV3 /proc/mtd layout (40 MiB kernel1 @ 0x01700000, 40 MiB kernel2 @ 0x03f00000)
           - Detect active stock rootfs slot (mtdblock12=rootfs1 or mtdblock13=rootfs2) and pick the IDLE kernel slot
           - Check U-Boot fingerprint (mtd1[0:0x20000] SHA-256) against bootweb whitelist (N19/N22):
             if matched & others tail (mtd2 @ 0x1c0000) is clean, flash bootweb-f7005.img (256 KiB @ 0x4c0000)
             with bad-block scan + full readback verify for brick-proof Reset-button web recovery (192.168.9.1)
           - Erase & write initramfs.itb (<20 MiB) to the idle slot using static mtd_flash_aarch64 (bad-block safe)
             with full readback hash verification
           - Update ONLY the single 128 KiB U-Boot env block at /dev/mtd1 @ 0x280000 with CRC32 & readback verify:
               [nand read 0x93000000 0x4c0000 0x40000; bootm 0x93000000;]
               nand read 0x88000000 0x700000 0x1000000; bootm 0x88000000;
               nand read 0x88000000 0x<initramfs_addr> 0x<initramfs_len>; bootm 0x88000000; zxboot
           - Reboot into ZWRT initramfs
  Stage 2: Over ZWRT initramfs SSH (root@192.168.1.1):
           - Verify board_name=zte,f7005mv3 and 5-partition layout: mtd3=kernel (16 MiB) / mtd4=ubi (233 MiB)
           - Upload squashfs-sysupgrade.bin, verify SHA-256
           - Run ubidetach -m 4; ubiformat /dev/mtd4 -y && sysupgrade -n /tmp/sysupgrade.bin
             (writes permanent FIT kernel to mtd3 @ 0x700000 and UBI rootfs/overlay to mtd4 @ 0x1700000)
  Stage 3: Wait for permanent ZWRT boot & run board / storage / PON DDM / zwrt-ppu-selftest --quick
"""

import argparse
import hashlib
import re
import socket
import struct
import subprocess
import sys
import time
import traceback
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_all_mtd import (
    REPO_ROOT,
    SimpleTFTPServer,
    TelnetClient,
    detect_remote_hash,
    get_local_ip_for,
    open_telnet_via_zteonu,
)


# F7005MV3 5-partition ZWRT layout (mtd0..mtd4, 249 MiB usable: 16 MiB kernel + 233 MiB UBI)
ZWRT_MTDPARTS = (
    "mtdparts=spi-nand0:3m@0x0(u-boot),2m@0x300000(others),"
    "2m@0x500000(parameter tags),16m@0x700000(kernel),233m@0x1700000(ubi)"
)
ZWRT_KERNEL_ADDR = 0x00700000
ZWRT_KERNEL_READ_LEN = 0x01000000

# bootweb web-recovery image stored in the unused tail of mtd2 ("others" @ 0x300000 + 0x1c0000 = 0x4c0000)
BOOTWEB_MTD = "/dev/mtd2"
BOOTWEB_REL_OFFSET = 0x1C0000
BOOTWEB_ABS_OFFSET = 0x4C0000
BOOTWEB_MAX_SIZE = 0x40000
BOOTWEB_BOOT_CMD = "nand read 0x93000000 0x4c0000 0x40000; bootm 0x93000000"
BOOTWEB_SERVE_VAR = "nand read 0x93000000 0x4c0000 0x40000; bootm 0x93000000 serve"
BOOTWEB_FP_SIZE = 0x20000
BOOTWEB_KNOWN_UBOOT_FP = {
    "becab8d8baae720bfd80600863f9272bf2431632aa5245935bc27df861539ae0": "U-Boot V2.0.0P1N19",
    "8b8a9c40d6a3834b01900cb551d4c5194e27b226f6a9fb6ed9dee474ae7b4940": "U-Boot V2.0.0P1N22",
}

ENV_OFFSET = 0x280000
ENV_SIZE = 0x20000
ERASE_SIZE = 0x20000
WRITE_SIZE = 2048
MAX_INITRAMFS_SIZE = 20 * 1024 * 1024


def make_bootcmd(initramfs_flash_addr: int, initramfs_read_len: int, with_bootweb: bool = False) -> str:
    """Build F7005MV3 U-Boot bootcmd (verified on F7005MV3 U-Boot V2.0.0P1N19/N22).

    When with_bootweb=True, starts by probing bootweb (0x4c0000): if Reset is not held,
    bootweb immediately returns and continues to the permanent ZWRT kernel at 0x700000,
    then Stage 1 initramfs.itb in the idle kernel slot, and finally stock zxboot.
    """
    prefix = f"{BOOTWEB_BOOT_CMD}; " if with_bootweb else ""
    return (
        f"{prefix}"
        f"nand read 0x88000000 0x{ZWRT_KERNEL_ADDR:x} 0x{ZWRT_KERNEL_READ_LEN:x}; bootm 0x88000000; "
        f"nand read 0x88000000 0x{initramfs_flash_addr:x} 0x{initramfs_read_len:x}; "
        f"bootm 0x88000000; zxboot"
    )


def build_uboot_env_block(orig_env_bytes: bytes, bootcmd: str, with_bootweb: bool = False) -> bytes:
    if len(orig_env_bytes) != ENV_SIZE:
        raise ValueError(f"Expected {ENV_SIZE} bytes for U-Boot env, got {len(orig_env_bytes)}")
    stored_crc = struct.unpack("<I", orig_env_bytes[:4])[0]
    calc_crc = zlib.crc32(orig_env_bytes[4:]) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        raise RuntimeError(
            f"Current U-Boot env CRC32 mismatch! stored=0x{stored_crc:08x}, calc=0x{calc_crc:08x}. Aborting for safety."
        )

    body = orig_env_bytes[4:]
    end_idx = body.find(b"\x00\x00")
    if end_idx == -1:
        raise RuntimeError("Could not find double-NUL terminator in U-Boot env. Aborting.")
    raw_entries = [e.decode("ascii") for e in body[:end_idx].split(b"\x00") if e]

    env_map = {}
    for item in raw_entries:
        if "=" in item:
            k, v = item.split("=", 1)
            env_map[k] = v

    env_map["mtdparts"] = ZWRT_MTDPARTS
    # Keep relocated initrd below 0x8f800000 (ipsec_reserved @ 0x8f800000, U-Boot ~0x9ee5cc50, secmon @ 0x9ff70000)
    env_map["initrd_high"] = "0x8f800000"
    env_map["bootcmd"] = bootcmd
    if with_bootweb:
        env_map["bootweb"] = BOOTWEB_SERVE_VAR

    encoded = b"\x00".join(f"{k}={env_map[k]}".encode("ascii") for k in sorted(env_map.keys())) + b"\x00\x00"
    if len(encoded) > ENV_SIZE - 4:
        raise RuntimeError("New U-Boot env exceeds 128 KiB block size.")

    padded_body = encoded + b"\x00" * (ENV_SIZE - 4 - len(encoded))
    new_crc = zlib.crc32(padded_body) & 0xFFFFFFFF
    return struct.pack("<I", new_crc) + padded_body


def wait_for_tcp(host: str, port: int, timeout: float = 120.0, label: str = "", bind_ip: str = ""):
    print(f"[*] Waiting for {host}:{port} {label} (bind={bind_ip or 'auto'}, timeout {int(timeout)}s)...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            if bind_ip:
                s.bind((bind_ip, 0))
            s.connect((host, port))
            print(f"[+] {host}:{port} is reachable!")
            return True
        except OSError:
            time.sleep(2.0)
        finally:
            s.close()
    return False


def ssh_cmd(host: str, command: str, timeout: float = 120.0, stdin_data: bytes = None, bind_ip: str = "") -> subprocess.CompletedProcess:
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=10",
        "-o", "BatchMode=yes",
    ]
    if bind_ip:
        cmd.extend(["-b", bind_ip])
    cmd.extend([f"root@{host}", command])
    return subprocess.run(cmd, input=stdin_data, capture_output=True, timeout=timeout)


def hash_bytes(data: bytes, algo: str) -> str:
    return hashlib.new(algo, data).hexdigest()


# Chinese menu shown when launched via 一键刷机_F7005MV3.bat (--menu).
MENU_BANNER = """\
============================================================
  ZTE ZXHN F7005MV3  ZWRT 一键免拆备份 + 刷机工具（含 bootweb）
============================================================

[刷前必做前提]
 1. 仅限中国移动 ZTE ZXHN F7005MV3（vid=5，256 MiB SPI-NAND），严禁跨机型刷写！
 2. 已拔掉光猫光纤，网线直连电脑与光猫千兆 LAN2 / LAN3 / LAN4 口
    （注意：进入内存引导 initramfs 阶段插 2.5G 口 lan1 可能会闪断，建议全程插千兆口）
 3. 电脑直连网卡（如 以太网 2）物理 MAC 已改为 000729553557
 4. 必须先给直连网卡设置静态 IP：
    IP: 192.168.1.100 / 掩码: 255.255.255.0 / 网关: 192.168.1.1
    （若电脑另一张网卡下也有 192.168.1.1，可留空网关避免默认路由冲突）
 5. 若本机 U-Boot 指纹匹配 N19/N22，脚本会自动顺带写入 bootweb 网页救砖
    （以后上电按住 Reset 3-4 秒即可访问 http://192.168.9.1 免拆救砖）
 6. 刷写期间切勿断电或拔网线！
"""


def confirm_start():
    print("确认以上前提已完成，按回车键开始全分区备份并刷入高大全版固件 (Ctrl+C 取消): ", end="", flush=True)
    try:
        input()
    except EOFError:
        pass


def main():
    parser = argparse.ArgumentParser(description="F7005MV3 No-TTL Telnet Flasher (with bootweb rescue)")
    parser.add_argument("--ip", default="192.168.1.1")
    parser.add_argument("--http-port", type=int, default=80)
    parser.add_argument("--web-user", default="CMCCAdmin")
    parser.add_argument("--web-pass", default="aDm8H%MdA")
    parser.add_argument("--client-mac", default="", help="Optional client MAC override for zteOnu (-m)")
    parser.add_argument("--telnet-user", default="")
    parser.add_argument("--telnet-pass", default="")
    parser.add_argument("--zteonu", default=str(REPO_ROOT / "tools" / "zteOnu.exe"))
    parser.add_argument("--mtd-flash", default=str(REPO_ROOT / "tools" / "mtd_flash_aarch64"))
    parser.add_argument("--bootweb", default=str(REPO_ROOT / "tools" / "bootweb-f7005.img"), help="Path to bootweb uImage for F7005MV3")
    parser.add_argument("--no-bootweb", action="store_true", help="Skip installing bootweb web-recovery into others tail (0x4c0000)")
    parser.add_argument("--fw-dir", default=str(REPO_ROOT / "firmware"))
    parser.add_argument("--backup-dir", default="", help="Existing verified backup dir (if empty, runs backup_all_mtd.py first)")
    parser.add_argument("--out-root", default=str(REPO_ROOT / "backups"), help="Root dir for the automatic Stage 0 backup")
    parser.add_argument("--tftp-port", type=int, default=6970)
    parser.add_argument("--bind-ip", default="", help="Local IP to bind SSH/TCP (auto-detected from route to ONU)")
    parser.add_argument("--stage2-only", action="store_true", help="Skip Stage 1 (device already booted into ZWRT initramfs)")
    parser.add_argument("--menu", action="store_true", help="Show the interactive Chinese pre-flash checklist (used by the .bat launcher)")
    args = parser.parse_args()

    if args.menu:
        print(MENU_BANNER)
        confirm_start()
        print()

    local_ip = args.bind_ip or get_local_ip_for(args.ip)
    ssh_bind_ip = args.bind_ip  # only pin SSH/TCP source IP when explicitly requested (so DHCP renewals work)
    print(f"[+] Local TFTP IP: {local_ip} (SSH bind: {ssh_bind_ip or 'auto'})")

    fw_dir = Path(args.fw_dir)
    initramfs_candidates = sorted(
        list(fw_dir.glob("*f7005mv3*initramfs*.itb"))
        + list((fw_dir / "transit").glob("*f7005mv3*initramfs*.itb"))
    )
    sysupgrade_candidates = sorted(
        list(fw_dir.glob("*f7005mv3*squashfs-sysupgrade.bin"))
        + list((fw_dir / "full").glob("*f7005mv3*squashfs-sysupgrade.bin"))
    )
    if not initramfs_candidates or not sysupgrade_candidates:
        raise FileNotFoundError(
            f"Missing firmware files in {fw_dir}. "
            "Expected *f7005mv3*initramfs*.itb and *f7005mv3*squashfs-sysupgrade.bin in firmware/"
        )
    initramfs_path = initramfs_candidates[-1]
    sysupgrade_path = sysupgrade_candidates[-1]

    initramfs_bytes = initramfs_path.read_bytes()
    if initramfs_bytes[:4] != b"\xd0\x0d\xfe\xed":
        raise RuntimeError(f"{initramfs_path.name} is not a valid FIT/FDT image (bad magic {initramfs_bytes[:4].hex()})")
    if len(initramfs_bytes) > MAX_INITRAMFS_SIZE:
        raise RuntimeError(f"{initramfs_path.name} is {len(initramfs_bytes)} bytes (> 20 MiB)! Aborting.")

    print(f"[+] Initramfs : {initramfs_path.name} ({len(initramfs_bytes)} bytes, {len(initramfs_bytes)/1048576:.2f} MiB)")
    print(f"[+] Sysupgrade: {sysupgrade_path.name} ({sysupgrade_path.stat().st_size} bytes, {sysupgrade_path.stat().st_size/1048576:.2f} MiB)")

    bootweb_installed = False

    if not args.stage2_only:
        # Step 0: Open Telnet if needed
        t_user, t_pass = args.telnet_user, args.telnet_pass
        if not t_user:
            t_user, t_pass = open_telnet_via_zteonu(
                Path(args.zteonu), args.ip, args.http_port, args.web_user, args.web_pass, args.client_mac
            )

        # Ensure mandatory full MTD backup exists
        if not args.backup_dir:
            print("\n=== [Stage 0] Running mandatory full MTD backup first ===")
            backup_cmd = [
                sys.executable,
                str(Path(__file__).resolve().parent / "backup_all_mtd.py"),
                "--ip", args.ip,
                "--telnet-user", t_user,
                "--telnet-pass", t_pass,
                "--out-root", args.out_root,
            ]
            subprocess.run(backup_cmd, check=True)
            backups_root = Path(args.out_root)
            dirs = sorted([d for d in backups_root.iterdir() if d.is_dir()], key=lambda p: p.stat().st_mtime)
            backup_dir = dirs[-1]
        else:
            backup_dir = Path(args.backup_dir)

        uboot_backup = backup_dir / "mtd1_u-boot.bin"
        if not uboot_backup.is_file():
            raise FileNotFoundError(f"Missing {uboot_backup}; refusing to flash without verified u-boot backup!")

        uboot_raw = uboot_backup.read_bytes()
        orig_env = uboot_raw[ENV_OFFSET : ENV_OFFSET + ENV_SIZE]
        uboot_fp = hashlib.sha256(uboot_raw[:BOOTWEB_FP_SIZE]).hexdigest()
        print(f"[+] Device U-Boot fingerprint (0x0..0x20000): {uboot_fp}")

        # Sanity check: ensure OEM mtd4_wlan @ 0x700000 does not accidentally start with a FIT/uImage magic
        wlan_backup = backup_dir / "mtd4_wlan.bin"
        if wlan_backup.is_file():
            wlan_magic = wlan_backup.read_bytes()[:4]
            if wlan_magic in (b"\xd0\x0d\xfe\xed", b"\x27\x05\x19\x56"):
                raise RuntimeError(
                    f"Unexpected FIT/uImage header ({wlan_magic.hex()}) at 0x700000 (mtd4_wlan)! "
                    f"Is ZWRT already installed on this device? Aborting for safety."
                )

        work_dir = backup_dir / "flash_staging"
        work_dir.mkdir(exist_ok=True)

        # Prepare bootweb candidate (only if U-Boot fingerprint is in whitelist & others tail is safe)
        want_bootweb = False
        padded_bw = b""
        bw_pad_len = 0
        bw_path = Path(args.bootweb)
        if args.no_bootweb:
            print("[*] --no-bootweb specified: skipping bootweb web-recovery installation.")
        elif not bw_path.is_file():
            print(f"[!] bootweb image not found at {bw_path}: skipping bootweb installation.")
        elif uboot_fp not in BOOTWEB_KNOWN_UBOOT_FP:
            print(
                f"[!] WARNING: U-Boot fingerprint {uboot_fp[:16]}... is NOT in bootweb whitelist (N19/N22)!\n"
                "    Skipping bootweb for safety and continuing with standard ZWRT bootcmd."
            )
        else:
            bw_bytes = bw_path.read_bytes()
            if bw_bytes[:4] != b"\x27\x05\x19\x56" or len(bw_bytes) > BOOTWEB_MAX_SIZE:
                raise RuntimeError(f"Invalid bootweb image {bw_path.name} (magic={bw_bytes[:4].hex()}, len={len(bw_bytes)})")
            others_backup = backup_dir / "mtd2_others.bin"
            others_safe = True
            if others_backup.is_file():
                others_tail = others_backup.read_bytes()[BOOTWEB_REL_OFFSET : BOOTWEB_REL_OFFSET + BOOTWEB_MAX_SIZE]
                is_empty = all(b == 0xFF for b in others_tail)
                is_uimage = others_tail[:4] == b"\x27\x05\x19\x56"
                if not (is_empty or is_uimage):
                    print(
                        f"[!] WARNING: mtd2_others @ 0x{BOOTWEB_REL_OFFSET:x} contains unexpected non-0xFF data "
                        f"(head={others_tail[:8].hex()}); skipping bootweb for safety."
                    )
                    others_safe = False
            if others_safe:
                bw_pad_len = ((len(bw_bytes) + WRITE_SIZE - 1) // WRITE_SIZE) * WRITE_SIZE
                padded_bw = bw_bytes + b"\xff" * (bw_pad_len - len(bw_bytes))
                (work_dir / "bootweb_padded.img").write_bytes(padded_bw)
                want_bootweb = True
                print(
                    f"[+] U-Boot matched {BOOTWEB_KNOWN_UBOOT_FP[uboot_fp]} -> will install bootweb "
                    f"({len(bw_bytes)} B -> padded {bw_pad_len} B) to {BOOTWEB_MTD} @ 0x{BOOTWEB_REL_OFFSET:x} (abs 0x{BOOTWEB_ABS_OFFSET:x})"
                )

        # Pad initramfs to 2048-byte NAND page boundary (with 0xFF)
        pad_len = ((len(initramfs_bytes) + WRITE_SIZE - 1) // WRITE_SIZE) * WRITE_SIZE
        erase_len = ((pad_len + ERASE_SIZE - 1) // ERASE_SIZE) * ERASE_SIZE
        padded_itb = initramfs_bytes + b"\xff" * (pad_len - len(initramfs_bytes))
        staged_itb = work_dir / "initramfs_padded.itb"
        staged_itb.write_bytes(padded_itb)

        mtd_flash_src = Path(args.mtd_flash)
        if not mtd_flash_src.is_file():
            raise FileNotFoundError(f"Missing static aarch64 flasher helper: {mtd_flash_src}")
        staged_helper = work_dir / "mtd_flash_aarch64"
        helper_bytes = mtd_flash_src.read_bytes()
        staged_helper.write_bytes(helper_bytes)

        print(f"\n=== [Stage 1] Flashing bootweb + initramfs.itb & updating U-Boot env @ 0x280000 ===")
        tc = TelnetClient(args.ip)
        tc.login(t_user, t_pass)

        hash_algo, hash_cmd, _ = detect_remote_hash(tc)
        have_mtd_debug = "YES" in tc.cmd("which mtd_debug >/dev/null 2>&1 && echo YES || echo NO", timeout=15.0)
        print(f"[+] ONU remote hash={hash_cmd}, mtd_debug={'yes' if have_mtd_debug else 'no (using dd)'}")

        helper_hash = hash_bytes(helper_bytes, hash_algo)
        itb_hash = hash_bytes(padded_itb, hash_algo)
        bw_hash = hash_bytes(padded_bw, hash_algo) if want_bootweb else ""

        tftp = SimpleTFTPServer(local_ip, work_dir, port=args.tftp_port)
        tftp.start()

        try:
            # Verify stock F7005MV3 /proc/mtd and detect active rootfs slot
            proc_mtd = tc.cmd("cat /proc/mtd")
            cmdline = tc.cmd("cat /proc/cmdline")
            if (
                'mtd1: 00300000 00020000 "u-boot"' not in proc_mtd
                or 'mtd2: 00200000 00020000 "others"' not in proc_mtd
                or 'mtd3: 00200000 00020000 "parameter tags"' not in proc_mtd
                or 'mtd4: 00200000 00020000 "wlan"' not in proc_mtd
                or 'mtd5: 00800000 00020000 "usercfg"' not in proc_mtd
                or 'mtd6: 00600000 00020000 "middle"' not in proc_mtd
                or 'mtd7: 02800000 00020000 "kernel1"' not in proc_mtd
                or 'mtd8: 02800000 00020000 "kernel2"' not in proc_mtd
            ):
                raise RuntimeError(
                    "Unexpected /proc/mtd layout! This tool is ONLY for ZTE ZXHN F7005MV3 "
                    f"(40 MiB kernel1 @ 0x01700000, 40 MiB kernel2 @ 0x03f00000). Aborting:\n{proc_mtd}"
                )

            if "root=/dev/mtdblock12" in cmdline:
                target_mtd = "/dev/mtd8"
                target_base = 0x03F00000
                target_size = 0x02800000
                target_desc = "mtd8 (kernel2 @ 0x03f00000, idle while running rootfs1)"
                print(f"[+] Active stock rootfs is rootfs1 (mtdblock12) -> flashing initramfs to IDLE {target_desc}")
            elif "root=/dev/mtdblock13" in cmdline:
                target_mtd = "/dev/mtd7"
                target_base = 0x01700000
                target_size = 0x02800000
                target_desc = "mtd7 (kernel1 @ 0x01700000, idle while running rootfs2)"
                print(f"[+] Active stock rootfs is rootfs2 (mtdblock13) -> flashing initramfs to IDLE {target_desc}")
            else:
                raise RuntimeError(f"Unrecognized active rootfs in /proc/cmdline! Aborting:\n{cmdline}")

            # Stock F7005MV3 mounts /tmp at only 15 MiB (15360k), which is too tight for a ~15 MiB initramfs.itb.
            # Expand /tmp tmpfs to 64 MiB (board has 512 MiB DDR3 with >200 MiB free) before uploading staging files.
            tc.cmd("mount -o remount,size=64m /tmp 2>/dev/null || true", timeout=15.0)

            # Upload static aarch64 mtd_flash helper to /tmp
            tc.cmd("rm -f /tmp/itb.bin /tmp/bw.img /tmp/env.bin /tmp/verify.bin /tmp/verify_bw.bin /tmp/verify_env.bin /tmp/mtd_flash")
            out = tc.cmd(
                f"tftp -g -r mtd_flash_aarch64 -l /tmp/mtd_flash {local_ip} {tftp.port} && chmod +x /tmp/mtd_flash && {hash_cmd} /tmp/mtd_flash",
                timeout=60.0,
            )
            if helper_hash not in out.lower():
                raise RuntimeError(f"mtd_flash TFTP {hash_algo} mismatch! Expected {helper_hash}, got:\n{out}")
            print(f"[+] /tmp/mtd_flash {hash_algo.upper()} verified ({helper_hash[:16]}...)")

            # Step 1a: Flash bootweb into unused tail of mtd2 ("others" @ 0x1c0000 = abs 0x4c0000)
            if want_bootweb:
                print(f"[*] Transferring bootweb_padded.img ({bw_pad_len} bytes) to ONU /tmp...")
                out = tc.cmd(
                    f"tftp -g -r bootweb_padded.img -l /tmp/bw.img {local_ip} {tftp.port} && {hash_cmd} /tmp/bw.img",
                    timeout=60.0,
                )
                if bw_hash not in out.lower():
                    raise RuntimeError(f"bootweb TFTP {hash_algo} mismatch! Expected {bw_hash}, got:\n{out}")
                print(f"[+] /tmp/bw.img {hash_algo.upper()} verified ({bw_hash[:16]}...)")

                print(f"[*] Flashing bootweb to {BOOTWEB_MTD} @ 0x{BOOTWEB_REL_OFFSET:x} (abs 0x{BOOTWEB_ABS_OFFSET:x}, bad-block safe)...")
                out = tc.cmd(f"/tmp/mtd_flash write {BOOTWEB_MTD} 0x{BOOTWEB_REL_OFFSET:x} /tmp/bw.img", timeout=60.0)
                print(f"    {out}")
                if "MTD_FLASH_OK:" in out:
                    if have_mtd_debug:
                        bw_read_cmd = f"mtd_debug read {BOOTWEB_MTD} 0x{BOOTWEB_REL_OFFSET:x} 0x{bw_pad_len:x} /tmp/verify_bw.bin"
                    else:
                        bw_read_cmd = (
                            f"dd if={BOOTWEB_MTD} of=/tmp/verify_bw.bin bs={WRITE_SIZE} "
                            f"skip={BOOTWEB_REL_OFFSET // WRITE_SIZE} count={bw_pad_len // WRITE_SIZE}"
                        )
                    out = tc.cmd(
                        f"rm -f /tmp/bw.img && {bw_read_cmd} && {hash_cmd} /tmp/verify_bw.bin && rm -f /tmp/verify_bw.bin",
                        timeout=60.0,
                    )
                    if bw_hash not in out.lower():
                        raise RuntimeError(
                            f"CRITICAL: bootweb readback {hash_algo.upper()} mismatch! Aborting BEFORE touching U-Boot env!\n"
                            f"Expected: {bw_hash}\nGot:\n{out}"
                        )
                    bootweb_installed = True
                    print(f"[+] bootweb @ 0x{BOOTWEB_ABS_OFFSET:x} readback 100% VERIFIED ({bw_hash[:16]}...)")
                elif "bad block detected" in out:
                    print("[!] Bad block in others tail (0x4c0000..0x500000); skipping bootweb and continuing with standard ZWRT bootcmd.")
                    tc.cmd("rm -f /tmp/bw.img", timeout=15.0)
                else:
                    raise RuntimeError(f"mtd_flash {BOOTWEB_MTD} failed! Aborting BEFORE touching U-Boot env:\n{out}")

            # Step 1b: Upload & flash initramfs_padded.itb to idle kernel slot
            print(f"[*] Transferring initramfs_padded.itb ({pad_len} bytes) to ONU /tmp...")
            out = tc.cmd(
                f"tftp -g -r initramfs_padded.itb -l /tmp/itb.bin {local_ip} {tftp.port} && {hash_cmd} /tmp/itb.bin",
                timeout=180.0,
            )
            if itb_hash not in out.lower():
                raise RuntimeError(f"initramfs TFTP {hash_algo} mismatch! Expected {itb_hash}, got:\n{out}")
            print(f"[+] /tmp/itb.bin {hash_algo.upper()} verified ({itb_hash[:16]}...)")

            # Pre-scan bad blocks, automatically advance past any bad block to find a contiguous clean window
            mtd_offset = 0
            while True:
                if mtd_offset + erase_len > target_size:
                    raise RuntimeError(
                        f"No contiguous {erase_len:#x}-byte bad-block-free window found in {target_mtd} (size {target_size:#x})! "
                        f"Aborting BEFORE touching U-Boot env."
                    )
                print(f"[*] Flashing /tmp/itb.bin to {target_mtd} @ 0x{mtd_offset:x} (len=0x{pad_len:x}, bad-block safe)...")
                out = tc.cmd(f"/tmp/mtd_flash write {target_mtd} 0x{mtd_offset:x} /tmp/itb.bin", timeout=240.0)
                print(f"    {out}")
                if "MTD_FLASH_OK:" in out:
                    break
                m_bb = re.search(r"bad block detected at 0x([0-9a-fA-F]+)", out)
                if m_bb:
                    bb_off = int(m_bb.group(1), 16)
                    next_off = ((bb_off // ERASE_SIZE) + 1) * ERASE_SIZE
                    print(f"[!] Bad block at {target_mtd}+0x{bb_off:x}; skipping to clean window starting at 0x{next_off:x}")
                    mtd_offset = next_off
                    continue
                raise RuntimeError(f"mtd_flash {target_mtd} failed! Aborting BEFORE touching U-Boot env:\n{out}")

            # Free /tmp/itb.bin before readback verify so /tmp only needs ~16 MiB free
            print(f"[*] Double-checking {target_mtd} @ 0x{mtd_offset:x} readback {hash_algo.upper()}...")
            if have_mtd_debug:
                read_cmd = f"mtd_debug read {target_mtd} 0x{mtd_offset:x} 0x{pad_len:x} /tmp/verify.bin"
            else:
                skip_pages = mtd_offset // WRITE_SIZE
                cnt_pages = pad_len // WRITE_SIZE
                read_cmd = f"dd if={target_mtd} of=/tmp/verify.bin bs={WRITE_SIZE} skip={skip_pages} count={cnt_pages}"
            out = tc.cmd(
                f"rm -f /tmp/itb.bin && {read_cmd} && {hash_cmd} /tmp/verify.bin && rm -f /tmp/verify.bin",
                timeout=180.0,
            )
            if itb_hash not in out.lower():
                raise RuntimeError(
                    f"CRITICAL: {target_mtd} readback {hash_algo.upper()} mismatch! Aborting BEFORE touching U-Boot env!\n"
                    f"Expected: {itb_hash}\nGot:\n{out}"
                )
            print(f"[+] {target_mtd} @ 0x{mtd_offset:x} readback 100% VERIFIED ({itb_hash[:16]}...)")

            # Step 1c: Build & upload U-Boot env block
            initramfs_flash_addr = target_base + mtd_offset
            bootcmd_to_write = make_bootcmd(initramfs_flash_addr, erase_len, with_bootweb=bootweb_installed)
            print(f"[+] Setting bootcmd (bootweb={'ON' if bootweb_installed else 'OFF'}, initramfs @ 0x{initramfs_flash_addr:x}):")
            print(f"    {bootcmd_to_write}")
            new_env_bytes = build_uboot_env_block(orig_env, bootcmd=bootcmd_to_write, with_bootweb=bootweb_installed)
            staged_env = work_dir / "new_uboot_env.bin"
            staged_env.write_bytes(new_env_bytes)
            env_hash = hash_bytes(new_env_bytes, hash_algo)

            out = tc.cmd(
                f"tftp -g -r new_uboot_env.bin -l /tmp/env.bin {local_ip} {tftp.port} && {hash_cmd} /tmp/env.bin",
                timeout=60.0,
            )
            if env_hash not in out.lower():
                raise RuntimeError(f"new_uboot_env.bin TFTP {hash_algo} mismatch! Expected {env_hash}, got:\n{out}")
            print(f"[+] /tmp/env.bin {hash_algo.upper()} verified ({env_hash[:16]}...)")

            # Erase, write & verify ONLY the single 128 KiB env block at /dev/mtd1 @ 0x280000
            print(f"[*] Updating U-Boot env block /dev/mtd1 @ 0x{ENV_OFFSET:x} (len=0x{ENV_SIZE:x})...")
            out = tc.cmd(f"/tmp/mtd_flash write /dev/mtd1 0x{ENV_OFFSET:x} /tmp/env.bin", timeout=60.0)
            print(f"    {out}")
            if "MTD_FLASH_OK:" not in out:
                raise RuntimeError(f"mtd_flash /dev/mtd1 0x280000 failed:\n{out}")

            if have_mtd_debug:
                env_read_cmd = f"mtd_debug read /dev/mtd1 0x{ENV_OFFSET:x} 0x{ENV_SIZE:x} /tmp/verify_env.bin"
            else:
                env_read_cmd = f"dd if=/dev/mtd1 of=/tmp/verify_env.bin bs={ERASE_SIZE} skip={ENV_OFFSET // ERASE_SIZE} count=1"
            out = tc.cmd(
                f"{env_read_cmd} && {hash_cmd} /tmp/verify_env.bin && rm -f /tmp/verify_env.bin /tmp/env.bin",
                timeout=60.0,
            )
            if env_hash not in out.lower():
                raise RuntimeError(f"U-Boot env readback {hash_algo.upper()} mismatch! Expected {env_hash}, got:\n{out}")
            print(f"[+] U-Boot env @ 0x280000 readback 100% VERIFIED ({env_hash[:16]}...)")

            print("[*] Syncing and rebooting into ZWRT initramfs...")
            tc.cmd("sync; reboot", timeout=10.0)
        finally:
            tftp.stop()
            tc.close()

        # Wait for device to go down and come back up on SSH port 22
        time.sleep(25)
        if not wait_for_tcp(args.ip, 22, timeout=120.0, label="(ZWRT initramfs SSH)", bind_ip=ssh_bind_ip):
            raise RuntimeError("Timed out waiting for ZWRT initramfs SSH on port 22!")
        time.sleep(5)

    # === Stage 2: Inside ZWRT initramfs, format UBI (mtd4) & run sysupgrade -n ===
    print("\n=== [Stage 2] Formatting UBI (mtd4, 233 MiB) & flashing permanent sysupgrade.bin ===")
    r = ssh_cmd(args.ip, "cat /tmp/sysinfo/board_name; echo ---; cat /proc/mtd", bind_ip=ssh_bind_ip)
    if r.returncode != 0:
        raise RuntimeError(f"SSH to ZWRT initramfs failed: {r.stderr.decode(errors='replace')}")
    info_txt = r.stdout.decode(errors="replace")
    print(info_txt)
    if (
        "f7005mv3" not in info_txt
        or 'mtd3: 01000000 00020000 "kernel"' not in info_txt
        or 'mtd4: 0e900000 00020000 "ubi"' not in info_txt
    ):
        raise RuntimeError(
            "Unexpected ZWRT initramfs board/mtd state! Expected zte,f7005mv3 with "
            f'mtd3="kernel" (16 MiB) and mtd4="ubi" (233 MiB). Aborting:\n{info_txt}'
        )

    sysup_bytes = sysupgrade_path.read_bytes()
    sysup_sha = hashlib.sha256(sysup_bytes).hexdigest()
    print(f"[*] Uploading {sysupgrade_path.name} ({len(sysup_bytes)} bytes) to /tmp/sysupgrade.bin via SSH...")
    r = ssh_cmd(
        args.ip,
        "cat > /tmp/sysupgrade.bin && sha256sum /tmp/sysupgrade.bin",
        timeout=180.0,
        stdin_data=sysup_bytes,
        bind_ip=ssh_bind_ip,
    )
    out = r.stdout.decode(errors="replace")
    if r.returncode != 0 or sysup_sha not in out.lower():
        raise RuntimeError(f"Upload/SHA-256 failed! rc={r.returncode}, out={out}, err={r.stderr.decode(errors='replace')}")
    print(f"[+] /tmp/sysupgrade.bin uploaded & SHA-256 verified ({sysup_sha[:16]}...)")

    print("[*] Running ubidetach -m 4; ubiformat /dev/mtd4 -y && sysupgrade -n /tmp/sysupgrade.bin ...")
    r = ssh_cmd(
        args.ip,
        "ubidetach -m 4 2>/dev/null || true; ubiformat /dev/mtd4 -y && sysupgrade -n /tmp/sysupgrade.bin",
        timeout=180.0,
        bind_ip=ssh_bind_ip,
    )
    print(r.stdout.decode(errors="replace"))
    if r.stderr:
        print(r.stderr.decode(errors="replace"))

    # === Stage 3: Wait for permanent ZWRT boot & verify ===
    print("\n=== [Stage 3] Waiting for permanent ZWRT boot & running selftest ===")
    time.sleep(30)
    if not wait_for_tcp(args.ip, 22, timeout=150.0, label="(Permanent ZWRT SSH)", bind_ip=ssh_bind_ip):
        raise RuntimeError("Timed out waiting for permanent ZWRT SSH on port 22!")
    time.sleep(8)

    r = ssh_cmd(
        args.ip,
        (
            "cat /etc/os-release; "
            "echo ===BOARD===; cat /tmp/sysinfo/model /tmp/sysinfo/board_name; "
            "echo ===MTD===; cat /proc/mtd; "
            "echo ===DF===; df -h / /overlay; "
            "echo ===PON_DDM===; zte-ponctl ddm 2>&1 || true; "
            "echo ===SELFTEST===; zwrt-ppu-selftest --quick 2>&1 || true"
        ),
        timeout=60.0,
        bind_ip=ssh_bind_ip,
    )
    print(r.stdout.decode(errors="replace"))
    print("\n[SUCCESS] ZTE ZXHN F7005MV3 flashed to ZWRT successfully! Web UI: http://192.168.1.1 (root / no password)")
    if bootweb_installed:
        print("[SUCCESS] bootweb web-recovery installed @ 0x4c0000: hold Reset 3-4s on boot -> PC 192.168.9.2/24 -> http://192.168.9.1")
    if args.menu:
        print("\n[完成] 本台 F7005MV3 已成功刷入 ZWRT 高大全版！管理地址: http://192.168.1.1")
        if bootweb_installed:
            print("[救砖] bootweb 已一并安装：以后上电按住 Reset 3-4 秒、电脑设 192.168.9.2/24 访问 http://192.168.9.1 即可网页救砖！")


if __name__ == "__main__":
    if "--menu" not in sys.argv[1:]:
        main()
    else:
        try:
            main()
        except (Exception, KeyboardInterrupt):
            traceback.print_exc()
            print("\n[错误] 流程未完成，请检查上方报错信息。")
            sys.exit(1)
