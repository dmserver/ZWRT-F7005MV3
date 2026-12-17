#!/usr/bin/env python3
"""
ZTE ZXHN F7005MV3 Full MTD Partition Backup Tool
- Connects via Telnet (supports auto-opening via zteOnu.exe, fallback to existing root/Zte521, or direct credentials)
- Starts an embedded TFTP server on the host (no external TFTP app needed)
- Dumps all non-overlapping MTD partitions (mtd1..mtd11 = 256 MiB) with dual-side hash verification
- Extracts U-Boot environment from mtd1 @ 0x280000 for inspection and recovery
"""

import argparse
import hashlib
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path

# Repository root (parent of scripts/): default tool/backup paths are resolved relative to it,
# so the toolkit works wherever the user extracted/cloned it.
REPO_ROOT = Path(__file__).resolve().parent.parent


class SimpleTFTPServer:
    """Minimal RFC 1350 + RFC 2348 (blksize) TFTP server supporting WRQ (upload from ONU) and RRQ (download to ONU)."""

    def __init__(self, bind_ip: str, root_dir: Path, port: int = 0):
        self.bind_ip = bind_ip
        self.root_dir = Path(root_dir)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind_ip, port))
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = None
        self.last_error = None

    def start(self):
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.sock.close()

    def _serve(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 4:
                continue
            opcode = struct.unpack("!H", data[:2])[0]
            parts = data[2:].split(b"\x00")
            filename = parts[0].decode("utf-8", errors="replace")
            opts = {}
            idx = 2
            while idx + 1 < len(parts) and parts[idx]:
                opts[parts[idx].decode("ascii", errors="ignore").lower()] = parts[idx + 1].decode("ascii", errors="ignore")
                idx += 2

            if opcode == 2:  # WRQ (client uploading to server)
                threading.Thread(
                    target=self._handle_wrq,
                    args=(addr, filename, opts),
                    daemon=True,
                ).start()
            elif opcode == 1:  # RRQ (client downloading from server)
                threading.Thread(
                    target=self._handle_rrq,
                    args=(addr, filename, opts),
                    daemon=True,
                ).start()

    def _handle_wrq(self, addr, filename, opts):
        safe_name = os.path.basename(filename)
        out_path = self.root_dir / safe_name
        blksize = min(int(opts.get("blksize", 512)), 1468) if "blksize" in opts else 512
        tsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tsock.bind((self.bind_ip, 0))
        tsock.settimeout(10.0)
        try:
            if "blksize" in opts:
                oack = struct.pack("!H", 6) + b"blksize\x00" + str(blksize).encode() + b"\x00"
                tsock.sendto(oack, addr)
            else:
                tsock.sendto(struct.pack("!HH", 4, 0), addr)

            expected_block = 1
            with open(out_path, "wb") as f:
                while True:
                    pkt, paddr = tsock.recvfrom(blksize + 16)
                    if len(pkt) < 4:
                        continue
                    op, blk = struct.unpack("!HH", pkt[:4])
                    if op == 3:  # DATA
                        if blk == (expected_block & 0xFFFF):
                            payload = pkt[4:]
                            f.write(payload)
                            tsock.sendto(struct.pack("!HH", 4, blk), paddr)
                            expected_block += 1
                            if len(payload) < blksize:
                                break
                        elif blk == ((expected_block - 1) & 0xFFFF):
                            tsock.sendto(struct.pack("!HH", 4, blk), paddr)
                    elif op == 5:  # ERROR
                        self.last_error = pkt[4:].decode("utf-8", errors="replace")
                        break
        except Exception as e:
            self.last_error = f"WRQ {safe_name}: {e}"
        finally:
            tsock.close()

    def _handle_rrq(self, addr, filename, opts):
        safe_name = os.path.basename(filename)
        in_path = self.root_dir / safe_name
        blksize = min(int(opts.get("blksize", 512)), 1468) if "blksize" in opts else 512
        tsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tsock.bind((self.bind_ip, 0))
        tsock.settimeout(10.0)
        try:
            if not in_path.is_file():
                err = struct.pack("!HH", 5, 1) + b"File not found\x00"
                tsock.sendto(err, addr)
                return
            if "blksize" in opts:
                oack = struct.pack("!H", 6) + b"blksize\x00" + str(blksize).encode() + b"\x00"
                tsock.sendto(oack, addr)
                pkt, _ = tsock.recvfrom(512)
                op, blk = struct.unpack("!HH", pkt[:4])
                if op != 4 or blk != 0:
                    return
            block = 1
            with open(in_path, "rb") as f:
                while True:
                    chunk = f.read(blksize)
                    pkt = struct.pack("!HH", 3, block & 0xFFFF) + chunk
                    for _ in range(5):
                        tsock.sendto(pkt, addr)
                        try:
                            ack, _ = tsock.recvfrom(512)
                            op, ablk = struct.unpack("!HH", ack[:4])
                            if op == 4 and ablk == (block & 0xFFFF):
                                break
                        except socket.timeout:
                            continue
                    else:
                        raise TimeoutError("ACK timeout")
                    block += 1
                    if len(chunk) < blksize:
                        break
        except Exception as e:
            self.last_error = f"RRQ {safe_name}: {e}"
        finally:
            tsock.close()


class TelnetClient:
    def __init__(self, host: str, port: int = 23, timeout: float = 10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(1.0)

    def _read_until(self, patterns, timeout: float = 10.0) -> str:
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                text = buf.decode("utf-8", errors="replace")
                for p in patterns:
                    if p in text:
                        return text
            except socket.timeout:
                text = buf.decode("utf-8", errors="replace")
                for p in patterns:
                    if p in text:
                        return text
        return buf.decode("utf-8", errors="replace")

    def login(self, user: str, password: str):
        out = self._read_until(["Login:", "login:", "# "], timeout=8.0)
        if "Login:" in out or "login:" in out:
            self.sock.sendall((user + "\n").encode())
            out += self._read_until(["Password:", "password:"], timeout=5.0)
            self.sock.sendall((password + "\n").encode())
            out += self._read_until(["# ", "$ ", "Login incorrect"], timeout=8.0)
        if "Login incorrect" in out or ("# " not in out and "$ " not in out):
            raise RuntimeError(f"Telnet login failed. Output:\n{out}")

    def cmd(self, command: str, timeout: float = 120.0) -> str:
        marker = f"__DONE_{int(time.time() * 1000)}__"
        self.sock.sendall(f"{command}; echo {marker}:$?\n".encode())
        buf = b""
        done_re = re.compile(rf"{re.escape(marker)}:(\d+)")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(8192)
                if not chunk:
                    break
                buf += chunk
                text = buf.decode("utf-8", errors="replace")
                if done_re.search(text):
                    break
            except socket.timeout:
                continue
        text = buf.decode("utf-8", errors="replace")
        m = done_re.search(text)
        if m:
            text = text[: m.start()]
        lines = text.splitlines()
        result_lines = []
        skip_echo = True
        for line in lines:
            clean = line.replace("\r", "")
            if skip_echo:
                if marker in clean:
                    skip_echo = False
                continue
            result_lines.append(clean)
        if skip_echo:
            result_lines = [l.replace("\r", "") for l in lines]
        return "\n".join(result_lines).strip()

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def get_local_ip_for(target_ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 80))
        return s.getsockname()[0]
    finally:
        s.close()


def detect_remote_hash(tc: TelnetClient):
    """Detect whether the stock ONU BusyBox provides sha256sum or md5sum."""
    out = tc.cmd("which sha256sum >/dev/null 2>&1 && echo USE_SHA256 || echo USE_MD5", timeout=15.0)
    if "USE_SHA256" in out:
        return "sha256", "sha256sum", 64
    return "md5", "md5sum", 32


def hash_file(path: Path, algo: str = "sha256") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    return hash_file(path, "sha256")


def try_existing_telnet(ip: str, user: str = "root", password: str = "Zte521") -> bool:
    """Check if Telnet port 23 is already open and accepts default credentials."""
    try:
        tc = TelnetClient(ip, timeout=3.0)
        try:
            tc.login(user, password)
            return True
        finally:
            tc.close()
    except Exception:
        return False


def open_telnet_via_zteonu(
    zteonu_path: Path,
    ip: str,
    http_port: int,
    web_user: str,
    web_pass: str,
    client_mac: str = "",
):
    print(f"[*] Running {zteonu_path.name} to open temporary factory Telnet on {ip}:{http_port}...")
    cmd = [str(zteonu_path), "-i", ip, "--port", str(http_port), "-u", web_user, "-p", web_pass]
    if client_mac:
        cmd.extend(["-m", client_mac])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    out = proc.stdout + "\n" + proc.stderr
    m = re.search(r"temp user:\s*(\S+),\s*pass:\s*(\S+)", out)
    if m:
        user, pwd = m.group(1), m.group(2)
        if try_existing_telnet(ip, user, pwd):
            print(f"[+] Telnet opened & verified: user={user}, pass={pwd}")
            return user, pwd
        print(f"[!] Temp credentials ({user}) could not log in; checking default root/Zte521...")

    print("[!] zteOnu did not return temp credentials; checking if Telnet (root/Zte521) is already open...")
    if try_existing_telnet(ip, "root", "Zte521"):
        print("[+] Existing Telnet login succeeded (root / Zte521).")
        return "root", "Zte521"

    raise RuntimeError(f"zteOnu failed to obtain temp telnet credentials:\n{out}")


def parse_uboot_env(uboot_bin: Path, offset: int = 0x280000, size: int = 0x20000):
    data = uboot_bin.read_bytes()
    if len(data) < offset + 8:
        return None, "u-boot binary smaller than env offset"
    env_block = data[offset : offset + size]
    stored_crc = struct.unpack("<I", env_block[:4])[0]
    body = env_block[4:]
    calc_crc = zlib.crc32(body) & 0xFFFFFFFF
    matched_size = None
    for cand in (0x20000, 0x10000, 0x4000, 0x2000, 0x1000):
        if offset + cand <= len(data):
            c = zlib.crc32(data[offset + 4 : offset + cand]) & 0xFFFFFFFF
            if c == stored_crc:
                matched_size = cand
                break
    end_idx = body.find(b"\x00\x00")
    raw_vars = body[:end_idx] if end_idx != -1 else body[:4096]
    vars_list = [v.decode("ascii", errors="replace") for v in raw_vars.split(b"\x00") if v]
    info = {
        "offset": hex(offset),
        "stored_crc32": f"0x{stored_crc:08x}",
        "matched_env_size": hex(matched_size) if matched_size else f"NO_MATCH (0x20000 calc=0x{calc_crc:08x})",
        "vars": vars_list,
    }
    return info, None


def main():
    parser = argparse.ArgumentParser(description="F7005MV3 Full MTD Backup Tool")
    parser.add_argument("--ip", default="192.168.1.1", help="ONU IP address")
    parser.add_argument("--http-port", type=int, default=80, help="ONU webFac HTTP port (80 for CMCC F7005MV3)")
    parser.add_argument("--web-user", default="CMCCAdmin", help="Web super admin username")
    parser.add_argument("--web-pass", default="aDm8H%MdA", help="Web super admin password")
    parser.add_argument("--client-mac", default="", help="Optional client MAC override for zteOnu (-m)")
    parser.add_argument("--telnet-user", default="", help="Existing Telnet username (skip zteOnu if set)")
    parser.add_argument("--telnet-pass", default="", help="Existing Telnet password")
    parser.add_argument("--zteonu", default=str(REPO_ROOT / "tools" / "zteOnu.exe"), help="Path to zteOnu.exe")
    parser.add_argument("--out-root", default=str(REPO_ROOT / "backups"), help="Backup root directory")
    parser.add_argument("--tftp-port", type=int, default=6969, help="Local TFTP UDP port")
    args = parser.parse_args()

    t_user, t_pass = args.telnet_user, args.telnet_pass
    if not t_user:
        t_user, t_pass = open_telnet_via_zteonu(
            Path(args.zteonu), args.ip, args.http_port, args.web_user, args.web_pass, args.client_mac
        )

    local_ip = get_local_ip_for(args.ip)
    print(f"[*] Local IP routing to {args.ip}: {local_ip}")

    tc = TelnetClient(args.ip)
    tc.login(t_user, t_pass)
    print("[+] Telnet login successful.")

    hash_algo, hash_cmd, hash_hexlen = detect_remote_hash(tc)
    print(f"[+] ONU remote hash verifier: {hash_cmd}")

    proc_mtd = tc.cmd("cat /proc/mtd")
    proc_cmdline = tc.cmd("cat /proc/cmdline")
    uname_out = tc.cmd("uname -a")
    ver_out = tc.cmd("upgradetest getver 2>/dev/null || true")
    setmac_out = tc.cmd("setmac show 2>/dev/null || true")

    # Parse SN and MAC1 for folder naming
    sn_hex = re.search(r"SN\[ID:\s*512\]\s+is set to\s+([0-9a-fA-F ]+)", setmac_out)
    sn_str = "UNKNOWN_SN"
    if sn_hex:
        try:
            sn_str = bytes.fromhex(sn_hex.group(1).strip()).decode("ascii", errors="ignore").strip("\x00")
        except Exception:
            pass
    mac_hex = re.search(r"MAC1\[ID:\s*256\]\s+is set to\s+([0-9a-fA-F ]+)", setmac_out)
    mac_str = "UNKNOWN_MAC"
    if mac_hex:
        mac_str = mac_hex.group(1).strip().replace(" ", "").upper()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = Path(args.out_root) / f"F7005MV3_{sn_str}_{mac_str}_{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    print(f"[+] Backup directory: {backup_dir}")

    (backup_dir / "proc_mtd.txt").write_text(proc_mtd + "\n", encoding="utf-8")
    (backup_dir / "proc_cmdline.txt").write_text(proc_cmdline + "\n", encoding="utf-8")
    (backup_dir / "setmac_show.txt").write_text(setmac_out + "\n", encoding="utf-8")
    (backup_dir / "device_info.txt").write_text(
        f"SN: {sn_str}\nMAC1: {mac_str}\nuname: {uname_out}\n{ver_out}\n",
        encoding="utf-8",
    )

    # Parse /proc/mtd lines
    mtds = []
    for line in proc_mtd.splitlines():
        m = re.match(r"^(mtd\d+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+\"([^\"]+)\"", line.strip())
        if m:
            dev, size_hex, erase_hex, name = m.group(1), m.group(2), m.group(3), m.group(4)
            mtds.append((dev, int(size_hex, 16), int(erase_hex, 16), name))

    # Dump all individual non-overlapping partitions mtd1..mtd11 (256 MiB total on F7005MV3)
    targets = [x for x in mtds if x[0] != "mtd0" and x[3] not in ("rootfs1", "rootfs2")]
    print(f"[*] Partitions to back up ({len(targets)}): " + ", ".join(f"{d}({n})" for d, _, _, n in targets))

    tftp = SimpleTFTPServer(local_ip, backup_dir, port=args.tftp_port)
    tftp.start()
    print(f"[*] Embedded TFTP server listening on {local_ip}:{tftp.port}")

    # Stock F7005MV3 /tmp is a 15 MiB (15360k) tmpfs, so use 8 MiB chunks to leave ample headroom
    CHUNK_BYTES = 8 * 1024 * 1024
    BLK_SIZE = 131072
    CHUNK_BLKS = CHUNK_BYTES // BLK_SIZE

    sha_records = []
    try:
        for dev, size, erasesize, name in targets:
            safe_part = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
            fname = f"{dev}_{safe_part}.bin"
            local_file = backup_dir / fname
            print(f"\n[*] Dumping /dev/{dev} ({name}, {size // 1024 // 1024} MiB)...")
            t0 = time.time()

            total_blks = size // BLK_SIZE
            with open(local_file, "wb") as out_f:
                blk_off = 0
                part_idx = 0
                while blk_off < total_blks:
                    cnt = min(CHUNK_BLKS, total_blks - blk_off)
                    expected_chunk = cnt * BLK_SIZE
                    dd_cmd = (
                        f"rm -f /tmp/part.bin && dd if=/dev/{dev} of=/tmp/part.bin bs={BLK_SIZE} skip={blk_off} count={cnt} 2>&1 "
                        f"&& {hash_cmd} /tmp/part.bin"
                    )
                    dump_out = tc.cmd(dd_cmd, timeout=180.0)
                    m_hash = re.search(rf"([0-9a-fA-F]{{{hash_hexlen}}})\s+/tmp/part\.bin", dump_out)
                    if not m_hash:
                        raise RuntimeError(f"Failed to dump/hash chunk {part_idx} of /dev/{dev}:\n{dump_out}")
                    remote_chunk_hash = m_hash.group(1).lower()

                    if total_blks <= CHUNK_BLKS:
                        print(f"    Transferring {fname} via TFTP...")
                    else:
                        print(f"    Transferring {fname} chunk {part_idx + 1} ({expected_chunk // 1024 // 1024} MiB)...")

                    rx_name = f"{fname}.rx{part_idx}"
                    rx_path = backup_dir / rx_name
                    tftp_out = tc.cmd(
                        f"tftp -p -l /tmp/part.bin -r {rx_name} {local_ip} {tftp.port}; rm -f /tmp/part.bin",
                        timeout=300.0,
                    )
                    for _ in range(30):
                        if rx_path.exists() and rx_path.stat().st_size == expected_chunk:
                            break
                        time.sleep(0.1)
                    if not rx_path.exists() or rx_path.stat().st_size != expected_chunk:
                        raise RuntimeError(
                            f"Chunk {part_idx} transfer failed for {fname} "
                            f"(expected {expected_chunk}, got {rx_path.stat().st_size if rx_path.exists() else 'missing'}). "
                            f"tftp_out={tftp_out}, err={tftp.last_error}"
                        )
                    local_chunk_hash = hash_file(rx_path, hash_algo)
                    if local_chunk_hash != remote_chunk_hash:
                        raise RuntimeError(
                            f"Chunk {part_idx} {hash_algo.upper()} mismatch for {fname}: "
                            f"remote={remote_chunk_hash}, local={local_chunk_hash}"
                        )
                    out_f.write(rx_path.read_bytes())
                    rx_path.unlink(missing_ok=True)
                    blk_off += cnt
                    part_idx += 1

            actual_size = local_file.stat().st_size
            if actual_size != size:
                raise RuntimeError(f"Size mismatch for {fname}: expected {size}, got {actual_size}")

            local_sha = sha256_file(local_file)
            dt = time.time() - t0
            speed = (size / (1024 * 1024)) / max(dt, 0.01)
            print(f"    [OK] {fname} ({size} bytes, {dt:.1f}s, {speed:.2f} MiB/s) sha256={local_sha[:16]}...")
            sha_records.append(f"{local_sha}  {fname}")

        (backup_dir / "SHA256SUMS.txt").write_text("\n".join(sha_records) + "\n", encoding="utf-8")

        # Inspect U-Boot env in mtd1_u-boot.bin and save standalone env.orig.bin
        uboot_bin = backup_dir / "mtd1_u-boot.bin"
        if uboot_bin.exists():
            raw_uboot = uboot_bin.read_bytes()
            if len(raw_uboot) >= 0x280000 + 0x20000:
                (backup_dir / "env.orig.bin").write_bytes(raw_uboot[0x280000 : 0x280000 + 0x20000])
            env_info, err = parse_uboot_env(uboot_bin)
            if env_info:
                lines = [
                    f"offset: {env_info['offset']}",
                    f"stored_crc32: {env_info['stored_crc32']}",
                    f"matched_env_size: {env_info['matched_env_size']}",
                    "--- variables ---",
                    *env_info["vars"],
                ]
                (backup_dir / "uboot_env_dump.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                print(f"\n[+] U-Boot env parsed (size={env_info['matched_env_size']}, crc={env_info['stored_crc32']}):")
                for v in env_info["vars"]:
                    if any(v.startswith(k) for k in ("bootcmd=", "mtdparts=", "mtdids=", "bootargs=", "fdt_high=", "versioninfo=")):
                        print(f"    {v}")

        print(f"\n[SUCCESS] Full partition backup completed & SHA-256 verified at:\n  {backup_dir}")
    finally:
        tftp.stop()
        tc.close()


if __name__ == "__main__":
    main()
