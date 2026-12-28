# HP Elite Dragonfly Chromebook (Google Redrix) 摄像头一键修复包

针对 **HP Elite Dragonfly Chromebook (`Google Redrix`)** 在 Arch Linux 主线内核下内置 Intel IPU6 + OmniVision OV5675 摄像头无法识别、色彩偏淡发绿以及画面出现竖线的问题，提供安全的一键动态修补与调优方案。

---

## 一、已验证的电脑与系统环境

| 项目 | 实测配置 |
| --- | --- |
| **机型** | HP Elite Dragonfly Chromebook |
| **DMI 信息** | Vendor: `Google` / Product: `Redrix` / Version: `rev3` |
| **CPU / 内存** | 12th Gen Intel Core i7-1265U / 32 GiB |
| **固件 (BIOS)** | `coreboot` / `Google_Redrix.14505.914.0` (`11/25/2025`) |
| **操作系统** | Arch Linux (x86_64, rolling) |
| **内核版本** | `linux 7.3.9.arch1-1` / `7.3.10-arch1-1`（纯主线 `intel-ipu6` / `intel-ipu6-isys` / `ov5675`；可选 `v4l2loopback-dkms` 供传统 V4L2 应用兼容） |
| **桌面 / 音频视频栈** | GNOME `51.2`、`pipewire 1:1.6.12-1`、`wireplumber 0.5.21-1`、`libcamera 0.7.2-4` |
| **摄像头硬件** | Intel Alder Lake IPU6-v3 (`0000:00:05.0`, PCI `8086:465d`) + OmniVision OV5675 (`i2c-OVTI5675:00`, `SGRBG10_1X10`, 2592×1944, CSI-2 port 2) |
| **引导器** | GRUB（同时说明了 `systemd-boot` 手动接入方式） |

---

## 二、问题根因与本修复包做了什么

本包一次解决 Redrix 摄像头在主线 Linux 下的 **4 个独立问题**：

1. **固件 ACPI SSDT 端口错配导致驱动永远挂起（无法识别摄像头）**
   - 原厂 Coreboot 固件的 `SSDT` 中，`IPU0` 声明传感器接在 **CSI-2 port 2**，但 `CAM0`（`OVTI5675`）的 `EP00` `remote-endpoint` 却指向 `{ IPU0, 1, 0 }`（port 1），且 `SSDB` 中的 `link` 也写成了 `1`。
   - 主线内核 `ov5675` 驱动因此找不到对应 endpoint，持续返回 `-EPROBE_DEFER`，导致 `cam -l` 无任何摄像头。
   - **安全动态修补**：本包**不硬编码**某一台机器的 `SSDT` 二进制，而是通过 `scripts/patch_redrix_ssdt.py` 读取**目标机器自身**的 `/sys/firmware/acpi/tables/SSDT`，先校验 `IPU0` 确实为 port 2 且 `CAM0` 为 port 1，再精确修改这 2 处字节、递增 `OEM Revision`、重算校验和，并通过 `iasl -e DSDT -d` 做反编译语义验证，最后打包为 `/boot/acpi_redrix_cam_fix.img` 写入 GRUB `GRUB_EARLY_INITRD_LINUX_CUSTOM`（若你的新固件已修复，脚本会自动检测并跳过覆盖）。
2. **缺少 `ov5675.yaml` 调优文件导致色彩偏淡发灰、灯光高光发绿**
   - `libcamera` 的 Simple Software ISP 未内置 `ov5675.yaml`，回退到 `uncalibrated.yaml`（无色彩校正矩阵 CCM）。
   - 本包安装平衡调校后的 `/usr/share/libcamera/ipa/simple/ov5675.yaml`（5 档色温 CCM，每行归一化为 `1.00`，避免高光偏绿并恢复自然饱和度）。
3. **`libcamera 0.7.x` GPU SoftISP (`debayer_egl`) 画面竖线 Bug**
   - `libcamera 0.7.2` 的 GPU 软去马赛克在部分 Intel 核显分辨率下会出现一条位于画面 `x ≈ 63%` 处的细竖线。
   - 本包写入用户级 systemd drop-in `~/.config/systemd/user/wireplumber.service.d/libcamera-cpu.conf`（`Environment=LIBCAMERA_SOFTISP_MODE=cpu`），切换为 CPU SoftISP 后竖线彻底消失。
4. **微信 (`wechat-bin`) / QQ (`linuxqq`) / Telegram / Zoom 等传统 V4L2 应用无法直接打开 IPU6 摄像头**
   - Intel IPU6 主线驱动直接暴露的 `/dev/video0~26` 是原始 Bayer 数据，传统只认标准 `YUY2` V4L2 摄像头的软件无法直接调用（且微信 4.1 搭配 `pw-v4l2` 会因 `ARGB8888` 段错误崩溃）。
   - 本包内置基于 `v4l2loopback` 内核事件（`V4L2_EVENT_PRI_CLIENT_USAGE`）的**全自动按需桥接守护服务** `scripts/redrix-v4l2-relay.py`（创建 `/dev/video60` `"Redrix Webcam"`，标准 `1280×720 YUY2`）：
     - **通过 PipeWire 共享取流（`pipewiresrc`）**：由 PipeWire / WirePlumber 统一管理物理摄像头，**GNOME 相机、Chrome、Firefox、微信、QQ 可同时使用摄像头**，不会互相抢占报错；
     - **平时闲置 0% CPU、完全释放硬件**，通话结束后 2 秒自动停止推流并熄灭摄像头指示灯（附带 `/proc` 占用看门狗兜底）；
     - 自动复用 `ov5675.yaml` 色彩配置与 CPU SoftISP 去竖线。

---

## 三、目录结构

```text
redrix-camera-fix/
├── install.sh                                # 一键安装脚本
├── uninstall.sh                              # 一键回滚卸载脚本
├── README.md                                 # 本说明文档
├── scripts/
│   ├── patch_redrix_ssdt.py                  # 本机 ACPI SSDT 动态二进制修补 + CPIO 打包工具
│   └── redrix-v4l2-relay.py                  # 基于 v4l2loopback 的全自动按需 V4L2 桥接守护程序
└── files/
    ├── ov5675.yaml                           # OV5675 Simple SoftISP 色彩校正矩阵 (CCM) 配置
    ├── redrix-v4l2-relay.service             # 用户级 systemd 服务单元（按需桥接开机自启）
    └── wireplumber-libcamera-cpu.conf        # WirePlumber 强制 CPU SoftISP 配置（消除竖线）
```

---

## 四、一键使用方法

### 方式一：直接克隆仓库运行（推荐）

```bash
git clone https://github.com/Stelune/redrix-camera-fix.git
cd redrix-camera-fix
sudo ./install.sh
```

### 方式二：下载 Release 压缩包

前往 [Releases](https://github.com/Stelune/redrix-camera-fix/releases) 下载 `redrix-camera-fix.tar.gz`，解压后执行：

```bash
tar -xzf redrix-camera-fix.tar.gz
cd redrix-camera-fix
sudo ./install.sh
```

> 同系列配套项目：如果你的同型号设备指纹识别器也无法使用，请参阅 [Stelune/redrix-fingerprint-fix](https://github.com/Stelune/redrix-fingerprint-fix)。

安装完成后**重启电脑**，再运行以下命令验证：

```bash
dmesg | grep -iE 'ACPI.*override|ov5675|ipu6'
cam -l
```

正常情况下 `cam -l` 会显示：

```text
1: Internal front camera (\_SB_.PCI0.I2C2.CAM0)
```

常用可选参数：

- `sudo ./install.sh --keep-legacy-ipu6`：保留机器上原有的 `intel-ipu6-dkms` / `v4l2-relayd` 等旧包（默认自动卸载以避免与主线驱动冲突）。
- `sudo ./install.sh --no-ccm`：不安装 `ov5675.yaml` 色彩配置。
- `sudo ./install.sh --no-cpu-softisp`：不写入 WirePlumber CPU SoftISP 配置（若未来 `libcamera` 新版本已修复 GPU debayer 竖线，可使用此选项）。
- `sudo ./install.sh --no-v4l2-relay`：不安装 `v4l2loopback` 按需虚拟摄像头桥接（仅使用原生 PipeWire 摄像头的应用时可选）。
- `sudo ./install.sh --force`：跳过机型/传感器校验。

### 各应用使用提示

- **微信 (`wechat-bin`) / QQ (`linuxqq`) / Telegram / Zoom / Flatpak 应用**：在音视频设置中直接选择 **`Redrix Webcam`**（`/dev/video60`）即可，平时自动休眠不耗电。可通过 `journalctl --user -u redrix-v4l2-relay -f` 查看按需启停状态。
- **GNOME 相机 (Snapshot) / Firefox**：通过 PipeWire + Portal 原生可用，无需额外配置。
- **Chrome / Chromium**：在地址栏打开 `chrome://flags/#enable-webrtc-pipewire-camera` 设为 **Enabled** 可原生调用 PipeWire，或直接选择 **`Redrix Webcam`**。

### systemd-boot 用户说明

本脚本默认自动更新 GRUB（`/etc/default/grub` + `grub-mkconfig`）。如果你使用 `systemd-boot`，脚本仍会为你生成 `/boot/acpi_redrix_cam_fix.img`，你只需在 `/boot/loader/entries/*.conf` 中添加一行：

```text
initrd  /acpi_redrix_cam_fix.img
```

---

## 五、卸载与回滚

```bash
sudo ./uninstall.sh
```

执行后重启电脑，系统即可恢复原始固件 ACPI 表与默认 `libcamera` / `wireplumber` 设置。
