# ZWRT-F7005MV3 — ZTE ZXHN F7005MV3 免拆一键备份与 ZWRT 刷机工具包

基于 [fxfall/ZWRT](https://github.com/fxfall/ZWRT)（ImmortalWrt `25.12-SNAPSHOT` + **Linux 7.3.9** + **ZFP V4.0 全栈硬件加速**），面向 **中国移动 ZTE ZXHN F7005MV3（HW V3.0，`vid=5`，ZX279133，256 MiB SPI-NAND，无 Wi-Fi 光猫）** 打造的**免拆机纯 Telnet 自动化全分区备份 + 两阶段安全刷机套件**，统一内置 **高大全版（不含 iStore）** 预编译固件与阶段 1 过渡 `initramfs.itb`。

> 📦 **固件更新位置**：新固件在 **[ZWRT-Mod 的 Releases](https://github.com/vhu231/ZWRT-Mod/releases)** 发布（源码也在那里），并同步到本仓库的 [Releases](https://github.com/vhu231/ZWRT-F7005MV3/releases) 和 [`firmware/`](firmware) 目录。`v2026.12.18` 起的固件由 ZWRT-Mod 编译，比上游多了同一 PON 口下的 ONU 列表和从 OLT 自动校时。

> ⚠️ **仅限中国移动 ZTE ZXHN F7005MV3（`vid=5`，原厂 `kernel1/2` 各 40 MiB，ZWRT `kernel @ 0x00700000` + `ubi @ 0x01700000`）使用！严禁跨机型（如 G7615AV5 / F7005TV3）刷写！**

---

## 一、固件规格与分区架构

### 1. 249 MiB 超大 5 分区架构

F7005MV3 仅保留开头 7 MiB 原厂只读区（`u-boot` 3M / `others` 2M / `parameter tags` 2M），回收原厂 `wlan + usercfg + middle + kernel1/2 + osgi1/2 + plugin_data` 共 **249 MiB** 连续空间：

| MTD 节点 | 分区名 | 起始偏移 | 大小 | 属性 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `mtd0` | `u-boot` | `0x00000000` | `3 MiB` | 只读 | 原厂 133s 加密 U-Boot；env 位于 `0x280000`（128 KiB） |
| `mtd1` | `others` | `0x00300000` | `2 MiB` | 只读 | 原厂启动元数据（前 4 KiB 保留不动，尾部 256 KiB `@ 0x4C0000` 顺带写入 `bootweb` 救砖） |
| `mtd2` | `parameter tags` | `0x00500000` | `2 MiB` | 只读 | 出厂唯一 MAC / SN / LOID 与 `GN28L96/GN28L97` 光校准表 |
| `mtd3` | `kernel` | `0x00700000` | `16 MiB` | 读写 | ZWRT FIT 内核（含内置 DTB） |
| `mtd4` | `ubi` | `0x01700000` | `233 MiB` | 读写 (UBI) | `ubi0:rootfs` + `ubi0:rootfs_data`（`/overlay` 剩余 **170~190 MiB**） |

### 2. 固件内置特性与深度调优

- **底层与光口**：NPU ZFP V4.0 线速硬件转发、原生 10G XG-PON / GPON / 10G-EPON（`GN28L96`/`GN28L97` 校准）、1× 2.5G (`RTL8221B`) + 3× 1G、NPU Smart SQM v5、BTTL SEC 硬件加密、**SquashFS 1 MiB XZ 大块字典压缩**（节省约 8%~12% 闪存占用）、ZRAM 内存压缩、TCP BBR
- **主题与界面**：`luci-theme-argon` + `luci-i18n-argon-config-zh-cn` + `luci-theme-design`（含内置明暗模式配置）
- **ZWRT 专属插件与有线 Mesh 主控**：`luci-app-zte-pon`、`luci-app-zte-sqm`、`luci-app-zte-iptv`（含单线复用一键预设）、`zte-meshd` + `luci-app-zte-mesh`（可作有线主路由纳管下游 ZWRT 无线子路由组成 EasyMesh）、`luci-app-prism`、`luci-app-flowproxy`、`luci-app-fwupdate`、`luci-app-zte-audit`（NPU 行为审计）、`luci-app-lumen`（轻量网关）
- **实用管理与远程服务**：`luci-app-cpufreq`（CPU 调频）、`luci-app-ramfree`（一键释放内存）、`luci-app-openvpn-server`（`openvpn-openssl` + `openvpn-easy-rsa`，直通 ZWRT `kmod-npu-tun` NPU XDP 硬件加速 TUN + `kmod-crypto-chacha20poly1305`）、`luci-app-diskman`、`luci-app-samba4`、`luci-app-cifs-mount`、`luci-app-vsftpd`（FTP 共享）、`luci-app-filetransfer`、`luci-app-vlmcsd`（KMS 激活）、`luci-app-ttyd`、`luci-app-ddns`、`luci-app-upnp`、`luci-app-wol`
- **双 USB 存储与工具**：USB 3.0 + USB 2.0 驱动、`ext4` / `exFAT` / `NTFS3` / `FAT` / `CIFS`、`automount` 自动挂载 + `autosamba` 自动共享、`bash` / `unzip` / `coreutils-timeout` / `curl` / `htop` / `iperf3` / `nano` / `ss` / `lsblk` / `blkid` / `openssh-sftp-server`
- **首启系统与防火墙调优**（`files/etc/uci-defaults/95-zwrt-f7005mv3-tuning` + `nftables`）：
  - **ZRAM 算法锁定 `lzo-rle`**：避免 `/etc/init.d/zram` 回退为旧版 `lzo`（Linux 7.3 内核自动按双核 A53 分配每核压缩流）；
  - **LAN 组播 `notrack` 免连接跟踪**：对 `br-lan` 上的高频泛洪 SSDP（`239.255.255.250:1900`）、Windows WSD（`239.255.255.250:3702` / `ff02::c:3702`）及 mDNS（`224.0.0.251:5353` / `ff02::fb:5353`）免除连接跟踪，避免污染 `nf_conntrack` 与 NPU `fnoffload` ZCAM 表，且不影响 WAN 侧 IPTV 组播；
  - **国内高可用 NTP + 局域网 `UDP/123` 透明校准**：启用本机 NTP 服务端并将 LAN 内设备的 `UDP/123` 请求透明重定向至本机；
  - **安全组件更新**：`busybox 1.38.0` / `dropbear 2026.95` / `procd 2026-06-17` / `ppp 2.5.3` / `ethtool 7.1`。

---

## 二、一键免拆部署教程（支持多台批量连续刷机）

### 第 1 步：工具包清单（开箱即用）
确保本机已安装 **Python 3** 和 Windows 自带 **OpenSSH (`ssh`)**，目录内已包含全部文件：
- `tools\zteOnu.exe`（支持 2024–2026 `webFac` V1/V2/V3 协议自动开 Telnet）
- `tools\mtd_flash_aarch64`（静态 ARM64 坏块安全烧录器，写入前全块坏块扫描 + 逐块回读比对）
- `tools\bootweb-f7005.img`（`bootweb 2026.12.01` 网页救砖程序，自动校验 U-Boot 指纹后写入 `others` 尾部 `0x4C0000`）
- `firmware\zwrt-zte-zx279133-zte_f7005mv3-initramfs.itb`（阶段 1 过渡内存镜像）
- `firmware\zwrt-zte-zx279133-zte_f7005mv3-squashfs-sysupgrade.bin`（高大全正式固件）

### 第 2 步：电脑网卡前置设置（**必做前提**，批量刷多台只需设置一次）
以**管理员身份**打开 PowerShell，将直连光猫的网卡（示例为 `以太网 2`，请替换为你的实际网卡名）修改物理 MAC 为 `000729553557`，并设置静态 IP `192.168.1.100 / 255.255.255.0`：

```powershell
# 1. 修改直连网卡物理 MAC（中兴 webFac 校验要求）
Set-NetAdapterAdvancedProperty -Name "以太网 2" -RegistryKeyword "NetworkAddress" -RegistryValue "000729553557"
Restart-NetAdapter -Name "以太网 2"

# 2. 设置静态 IP（单网卡环境，带网关 192.168.1.1）
netsh interface ip set address "以太网 2" static 192.168.1.100 255.255.255.0 192.168.1.1

# 注意：如果你的电脑还有另一张网卡（如主网）下也存在 192.168.1.1，
# 请省略末尾网关参数，避免默认路由冲突：
# netsh interface ip set address "以太网 2" static 192.168.1.100 255.255.255.0
```

### 第 3 步：连接光猫并一键刷机（多台直接依次换线重复本步）
1. **拔掉光猫光纤**，接通电源，网线直连电脑与光猫 **千兆 LAN2 / LAN3 / LAN4 口**。
   > ⚠️ **网口提示**：进入内存引导（`initramfs`）阶段插 2.5G 口（`lan1`）可能会短暂闪断，**刷机全程请优先插千兆 LAN2 / LAN3 / LAN4 口**。
2. 等待光猫完全启动（约 40 秒），双击运行 **`一键刷机_F7005MV3.bat`**，按回车确认即可。
3. 脚本将全自动完成以下 4 阶段安全闭环（全程约 5~6 分钟，**期间切勿断电或拔网线**）：
   - **自动开 Telnet**：调用 V3 版 `zteOnu.exe`（移动版 `webFac` 走 **80 端口**，默认超密 `CMCCAdmin / aDm8H%MdA`）；若该机此前已固化 `root / Zte521` Telnet 则自动回退直连；
   - **阶段 0（强制全分区备份）**：16 MiB 分块备份 `mtd1`~`mtd11`（完整 256 MiB + `setmac show` + `env.orig.bin` + 原厂 U-Boot `env` 解析）至 `backups\F7005MV3_<SN>_<MAC>_<时间戳>\`，**逐块双向哈希校验**；
   - **阶段 1（原厂 Telnet 内，零变砖风险窗口）**：
     - 严格校验 F7005MV3 原厂分区表（`mtd7=kernel1 40 MiB @ 0x01700000`、`mtd8=kernel2 40 MiB @ 0x03f00000`）；
     - **顺带写入 `bootweb` 网页救砖**：校验本机 U-Boot 指纹（`mtd1[0:0x20000]` SHA-256 匹配 N19/N22 白名单）且 `mtd2 (others)` 尾部 256 KiB 为空或旧版 bootweb 时，自动将 `tools\bootweb-f7005.img` 写入 `/dev/mtd2 @ 0x1c0000`（绝对偏移 `0x4C0000`）并回读校验（若指纹不匹配或尾部有坏块则自动安全跳过，不影响 ZWRT 刷机）；
     - 自动识别当前运行槽位（`rootfs1` / `rootfs2`），选择**空闲**内核槽（`mtd8` 或 `mtd7`），用静态 `mtd_flash_aarch64` 进行写入前全块坏块扫描，遇出厂坏块自动顺延至连续干净区间并写入 `initramfs.itb` + 逐字节回读校验；
     - 仅更新 `/dev/mtd1 @ 0x280000` 单个 128 KiB U-Boot env 块（校验原 CRC32、设置 `initrd_high=0x8f800000` 与 `bootweb` 变量、写入四段安全回退 `bootcmd`：`bootweb` → 正式内核 `0x700000` → 过渡 `initramfs` → 原厂 `zxboot`），回读校验通过后重启进入 ZWRT 内存版；
   - **阶段 2（ZWRT 内存版 SSH 内）**：校验机型 `zte,f7005mv3` 与 5 分区表（`mtd3=kernel 16M`、`mtd4=ubi 233M`），上传高大全 `squashfs-sysupgrade.bin` 并校验 SHA-256，执行 `ubidetach -m 4; ubiformat /dev/mtd4 -y && sysupgrade -n /tmp/sysupgrade.bin`；
   - **阶段 3（正式版自动验收）**：等待重启上线，自动核验 `/etc/os-release`、`/proc/mtd`、`/overlay` 空间、`zte-ponctl ddm` 与 `zwrt-ppu-selftest --quick`。

### 第 4 步：刷机完成与网卡恢复
- 刷完后浏览器访问 **`http://192.168.1.1`**（用户名 `root`，默认无密码）。
- 全部机器刷完后，恢复电脑网卡原 MAC 与 DHCP：
  ```powershell
  Remove-NetAdapterAdvancedProperty -Name "以太网 2" -RegistryKeyword "NetworkAddress"
  Restart-NetAdapter -Name "以太网 2"
  netsh interface ip set address "以太网 2" dhcp
  ```

---

## 三、bootweb 网页救砖与常见问题

### 日常免拆救砖（已随一键刷机自动安装）
如果以后折腾固件或配置异常导致无法开机：
1. 电脑网线直连光猫千兆口，将电脑静态 IP 设为 **`192.168.9.2 / 255.255.255.0`**；
2. 光猫上电瞬间（LAN 灯亮起时）**按住 Reset 键 3~4 秒**后松开；
3. 浏览器打开 **`http://192.168.9.1`**，直接上传本仓库的 `firmware\zwrt-zte-zx279133-zte_f7005mv3-squashfs-sysupgrade.bin` 点击确认刷入并重启即可救回（无需拆机接 TTL）。

### 进阶用法

- **不想安装 bootweb**（跳过 `others` 尾部写入）：
  ```powershell
  python scripts\flash_f7005mv3.py --bind-ip 192.168.1.100 --no-bootweb
  ```

- **自定义超管密码**（若某台不是 `CMCCAdmin / aDm8H%MdA`）：
  ```powershell
  python scripts\flash_f7005mv3.py --bind-ip 192.168.1.100 --web-user <账号> --web-pass <密码>
  ```
- **已开启 Telnet 直接刷机**（跳过 `zteOnu.exe`）：
  ```powershell
  python scripts\flash_f7005mv3.py --bind-ip 192.168.1.100 --telnet-user root --telnet-pass Zte521
  ```
- **仅备份全分区不刷机**：双击运行 `仅备份全分区_F7005MV3.bat`。
- **已有 `bootweb` 或已刷 ZWRT 的 F7005MV3 升级**：无需跑本一键脚本，直接把 `firmware\zwrt-zte-zx279133-zte_f7005mv3-squashfs-sysupgrade.bin` 上传到 LuCI「系统 → 备份与升级」或 `bootweb` 页面刷写即可。
- **在 WSL 从源码复现编译**（Debian / Ubuntu 均可）：
  ```powershell
  wsl -u root -- bash scripts/wsl_build_f7005mv3.sh        # 编译阶段 1 过渡 initramfs.itb → firmware\
  wsl -u root -- bash scripts/wsl_build_f7005mv3_full.sh   # 编译高大全正式固件（无 iStore）→ firmware\
  ```
  可选环境变量：`ZWRT_SRC`、`BUILD_DIR`、`BUILD_USER`、`JOBS`、`SKIP_DEPS=1`，详见 `scripts/wsl_build_common.sh`。
- **极端情况 TTL 救回原厂**（3.3V USB-TTL，`115200 8N1`，严禁接 VCC，上电中断进 U-Boot）：
  ```text
  setenv bootcmd 'zxboot'
  setenv mtdparts 'mtdparts=spi-nand0:256m@0x0(whole flash),3m@0x0(u-boot),2m@0x300000(others),2m@0x500000(parameter tags),2m@0x700000(wlan),8m@0x900000(usercfg),6m@0x1100000(middle),40m@0x1700000(kernel1),40m@0x3f00000(kernel2),50m@0x6700000(osgi1),50m@0x9900000(osgi2),53m@0xcb00000(plugin_data),40m@0x1700000(rootfs1),40m@0x3f00000(rootfs2),'
  saveenv
  reset
  ```

---

## 致谢与许可证

- [vhu231/ZWRT-Mod](https://github.com/vhu231/ZWRT-Mod) — 本固件的源码（`fxfall/ZWRT` 的修改版）
- [fxfall/ZWRT](https://github.com/fxfall/ZWRT) — ZX279133 / ZX279132 平台与 ZFP V4.0 硬件加速底座
- [Septrum101/zteOnu](https://github.com/Septrum101/zteOnu) — 中兴光猫 `webFac` V3 开 Telnet 工具
- [traceless/zte133-flash](https://github.com/traceless/zte133-flash) - ZTE ZXHN F7005MV3 — ImmortalWrt 免拆刷机

本项目原创脚本与文档采用 [MIT License](LICENSE) 开源；预编译固件及第三方组件遵循各自上游开源许可证。
