#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
IMG_NAME="acpi_redrix_cam_fix.img"
IMG_PATH="/boot/${IMG_NAME}"
GRUB_DEFAULT="/etc/default/grub"
TUNING_DST="/usr/share/libcamera/ipa/simple/ov5675.yaml"

KEEP_LEGACY_IPU6=0
INSTALL_CCM=1
INSTALL_CPU_SOFTISP=1
INSTALL_V4L2_RELAY=1
FORCE=0

usage() {
  cat <<'EOF'
用法: sudo ./install.sh [选项]

HP Elite Dragonfly Chromebook (Google Redrix) Arch Linux 摄像头一键修复脚本

选项:
  --keep-legacy-ipu6  不自动卸载冲突的旧版 intel-ipu6-dkms / v4l2-relayd 包
  --no-ccm            不安装 OV5675 色彩校正矩阵调优文件 (ov5675.yaml)
  --no-cpu-softisp    不配置 WirePlumber LIBCAMERA_SOFTISP_MODE=cpu 规避竖线问题
  --no-v4l2-relay     不安装微信/QQ/Telegram 等传统 V4L2 应用的按需虚拟摄像头桥接
  --force             跳过机型 (Google Redrix) / 硬件校验
  -h, --help          显示帮助
EOF
}

log()  { printf '\033[1;32m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[ERR ]\033[0m %s\n' "$*" >&2; }

while (($# > 0)); do
  case "$1" in
    --keep-legacy-ipu6) KEEP_LEGACY_IPU6=1 ;;
    --no-ccm)           INSTALL_CCM=0 ;;
    --no-cpu-softisp)   INSTALL_CPU_SOFTISP=0 ;;
    --no-v4l2-relay)    INSTALL_V4L2_RELAY=0 ;;
    --force)            FORCE=1 ;;
    -h|--help)          usage; exit 0 ;;
    *)                  err "未知参数: $1"; usage; exit 1 ;;
  esac
  shift
done

if [[ $EUID -ne 0 ]]; then
  err "请使用 root 权限运行，例如: sudo ./install.sh"
  exit 1
fi

if ! command -v pacman >/dev/null 2>&1; then
  err "未检测到 pacman，本脚本仅适用于 Arch Linux 及其衍生发行版。"
  exit 1
fi

TARGET_USER="${SUDO_USER:-}"
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
  TARGET_USER="$(logname 2>/dev/null || true)"
fi

# 1. 硬件与机型检查
SYS_VENDOR="$(cat /sys/class/dmi/id/sys_vendor 2>/dev/null || echo unknown)"
PRODUCT_NAME="$(cat /sys/class/dmi/id/product_name 2>/dev/null || echo unknown)"
BIOS_VERSION="$(cat /sys/class/dmi/id/bios_version 2>/dev/null || echo unknown)"
log "检测到主机: Vendor=${SYS_VENDOR}, Product=${PRODUCT_NAME}, Firmware=${BIOS_VERSION}"

if [[ "$PRODUCT_NAME" != "Redrix" ]]; then
  if ((FORCE == 0)); then
    warn "当前机型为 '${PRODUCT_NAME}'，并非测试机型 'Redrix'。"
    warn "本包包含针对 Redrix SSDT (IPU0 port 2 / OVTI5675) 的精确修补，如确认兼容可加 --force。"
    exit 1
  else
    warn "已通过 --force 跳过机型检查。"
  fi
fi

if [[ ! -d /sys/bus/i2c/devices/i2c-OVTI5675:00 ]]; then
  if ((FORCE == 0)); then
    err "未检测到 /sys/bus/i2c/devices/i2c-OVTI5675:00 摄像头传感器。"
    exit 1
  else
    warn "未检测到 i2c-OVTI5675:00，已通过 --force 继续。"
  fi
else
  log "已检测到 OmniVision OV5675 传感器: i2c-OVTI5675:00"
fi

# 2. 移除与主线内核 IPU6 + libcamera 冲突的旧版 DKMS / relayd 软件包
if ((KEEP_LEGACY_IPU6 == 0)); then
  LEGACY_PKGS=(
    intel-ipu6-dkms-git
    intel-ipu6-camera-bin
    intel-ipu6-camera-hal-git
    intel-ipu6ep-camera-bin
    intel-ipu6ep-camera-hal-git
    v4l2-relayd
  )
  TO_REMOVE=()
  for pkg in "${LEGACY_PKGS[@]}"; do
    if pacman -Q "$pkg" >/dev/null 2>&1; then
      TO_REMOVE+=("$pkg")
    fi
  done
  if ((${#TO_REMOVE[@]} > 0)); then
    log "检测到与主线 IPU6 冲突的旧版软件包，正在卸载: ${TO_REMOVE[*]}"
    pacman -Rns --noconfirm "${TO_REMOVE[@]}"
  fi
fi

# 3. 安装主线 libcamera / PipeWire 摄像头栈与 acpica 校验工具
log "正在安装主线摄像头依赖包 (libcamera, pipewire-libcamera, acpica, python)..."
pacman -S --needed --noconfirm \
  libcamera \
  libcamera-ipa \
  libcamera-tools \
  gst-plugin-libcamera \
  pipewire-libcamera \
  acpica \
  python

# 4. 动态读取并修补本机 ACPI SSDT -> /boot/acpi_redrix_cam_fix.img
NEED_REBOOT=0
log "正在检测并动态修补本机 ACPI SSDT..."
set +e
python3 "${SCRIPT_DIR}/scripts/patch_redrix_ssdt.py" \
  --ssdt /sys/firmware/acpi/tables/SSDT \
  --dsdt /sys/firmware/acpi/tables/DSDT \
  --out-img "$IMG_PATH"
PATCH_RC=$?
set -e

if ((PATCH_RC == 20)); then
  log "当前固件的 SSDT 已经正常（CAM0 已指向 IPU0 port 2），跳过引导配置。"
elif ((PATCH_RC == 0)); then
  chmod 0644 "$IMG_PATH"
  NEED_REBOOT=1

  # 5. 配置引导加载程序加载 early-initrd
  if [[ -f "$GRUB_DEFAULT" ]] && command -v grub-mkconfig >/dev/null 2>&1; then
    if [[ ! -f "${GRUB_DEFAULT}.redrix-cam.bak" ]]; then
      cp -a "$GRUB_DEFAULT" "${GRUB_DEFAULT}.redrix-cam.bak"
      log "已备份 ${GRUB_DEFAULT} -> ${GRUB_DEFAULT}.redrix-cam.bak"
    fi

    if grep -Eq '^[[:space:]]*GRUB_EARLY_INITRD_LINUX_CUSTOM=' "$GRUB_DEFAULT"; then
      if grep -Eq "^[[:space:]]*GRUB_EARLY_INITRD_LINUX_CUSTOM=.*\\b${IMG_NAME}\\b" "$GRUB_DEFAULT"; then
        log "${GRUB_DEFAULT} 已包含 ${IMG_NAME}。"
      else
        python3 - "$GRUB_DEFAULT" "$IMG_NAME" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
img = sys.argv[2]
txt = p.read_text()
def repl(m):
    val = m.group(1).strip()
    new_val = f"{val} {img}".strip()
    return f'GRUB_EARLY_INITRD_LINUX_CUSTOM="{new_val}"'
new_txt, n = re.subn(r'^[ \t]*GRUB_EARLY_INITRD_LINUX_CUSTOM=["\']?([^"\'\n]*)["\']?', repl, txt, count=1, flags=re.M)
assert n == 1
p.write_text(new_txt)
PY
        log "已将 ${IMG_NAME} 追加到 GRUB_EARLY_INITRD_LINUX_CUSTOM。"
      fi
    else
      printf '\n# Added by redrix-camera-fix (OV5675 ACPI SSDT port 2 fix)\nGRUB_EARLY_INITRD_LINUX_CUSTOM="%s"\n' "$IMG_NAME" >> "$GRUB_DEFAULT"
      log "已在 ${GRUB_DEFAULT} 中添加 GRUB_EARLY_INITRD_LINUX_CUSTOM=\"${IMG_NAME}\"。"
    fi

    if [[ -d /boot/grub ]]; then
      log "正在重新生成 /boot/grub/grub.cfg..."
      grub-mkconfig -o /boot/grub/grub.cfg
    else
      warn "未检测到 /boot/grub 目录，请手动运行适合你系统的 grub-mkconfig 命令。"
    fi
  else
    warn "未检测到 GRUB (${GRUB_DEFAULT})。"
    warn "如果你使用 systemd-boot，请编辑 /boot/loader/entries/*.conf，"
    warn "在现有的 initrd 行（以及 ucode 行）之前或同级添加一行:"
    warn "    initrd  /${IMG_NAME}"
  fi
else
  err "ACPI SSDT 修补失败（退出码: ${PATCH_RC}），已中止安装。"
  exit "$PATCH_RC"
fi

# 6. 安装 OV5675 色彩校正调优文件 (CCM)
if ((INSTALL_CCM == 1)); then
  install -d -m 0755 "$(dirname "$TUNING_DST")"
  install -m 0644 "${SCRIPT_DIR}/files/ov5675.yaml" "$TUNING_DST"
  log "已安装 OV5675 色彩调优文件: ${TUNING_DST}"
else
  log "已跳过 OV5675 色彩调优文件安装 (--no-ccm)。"
fi

# 7. 配置 WirePlumber 使用 CPU SoftISP（修复 libcamera 0.7.x debayer_egl 竖线 Bug）
if ((INSTALL_CPU_SOFTISP == 1)); then
  if [[ -n "$TARGET_USER" && "$TARGET_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
    USER_UID="$(id -u "$TARGET_USER")"
    WP_DIR="${USER_HOME}/.config/systemd/user/wireplumber.service.d"
    WP_CONF="${WP_DIR}/libcamera-cpu.conf"

    install -d -m 0755 -o "$TARGET_USER" -g "$TARGET_USER" \
      "${USER_HOME}/.config" \
      "${USER_HOME}/.config/systemd" \
      "${USER_HOME}/.config/systemd/user" \
      "$WP_DIR"
    install -m 0644 -o "$TARGET_USER" -g "$TARGET_USER" \
      "${SCRIPT_DIR}/files/wireplumber-libcamera-cpu.conf" "$WP_CONF"
    log "已为用户 '${TARGET_USER}' 写入 WirePlumber 配置: ${WP_CONF}"

    if [[ -S "/run/user/${USER_UID}/bus" ]]; then
      su - "$TARGET_USER" -c "XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user restart wireplumber.service" \
        && log "已重启用户 '${TARGET_USER}' 的 wireplumber.service。" \
        || warn "未能自动重启 wireplumber.service，重启或重新登录后将自动生效。"
    else
      warn "未检测到用户 '${TARGET_USER}' 的活动图形会话，重启或登录后 WirePlumber 配置自动生效。"
    fi
  else
    warn "未能识别普通用户名，请手动将 files/wireplumber-libcamera-cpu.conf 复制到:"
    warn "  ~/.config/systemd/user/wireplumber.service.d/libcamera-cpu.conf"
  fi
else
  log "已跳过 WirePlumber CPU SoftISP 配置 (--no-cpu-softisp)。"
fi

# 8. 安装按需 V4L2 虚拟摄像头桥接（让微信 / QQ / Telegram / Zoom 等传统 V4L2 应用直接可用）
if ((INSTALL_V4L2_RELAY == 1)); then
  log "正在安装按需 V4L2 虚拟摄像头依赖 (v4l2loopback-dkms, gstreamer, gst-plugins-base, gst-plugin-pipewire, gst-python)..."
  RELAY_PKGS=(v4l2loopback-dkms gstreamer gst-plugins-base gst-plugin-pipewire gst-python)
  for kern in linux linux-lts linux-zen linux-hardened; do
    if pacman -Q "$kern" >/dev/null 2>&1; then
      RELAY_PKGS+=("${kern}-headers")
    fi
  done
  pacman -S --needed --noconfirm "${RELAY_PKGS[@]}"

  cat > /etc/modules-load.d/v4l2loopback.conf <<'EOF'
v4l2loopback
EOF
  chmod 0644 /etc/modules-load.d/v4l2loopback.conf

  cat > /etc/modprobe.d/v4l2loopback.conf <<'EOF'
options v4l2loopback video_nr=60 card_label="Redrix Webcam" exclusive_caps=1
EOF
  chmod 0644 /etc/modprobe.d/v4l2loopback.conf

  if [[ ! -e /dev/video60 ]]; then
    modprobe -r v4l2loopback 2>/dev/null || true
    modprobe v4l2loopback video_nr=60 card_label="Redrix Webcam" exclusive_caps=1 \
      && log "已加载 v4l2loopback 模块 (/dev/video60: Redrix Webcam)。" \
      || warn "当前内核暂未能直接加载 v4l2loopback（可能是刚更新了内核），重启后会自动生效。"
  fi

  install -m 0755 "${SCRIPT_DIR}/scripts/redrix-v4l2-relay.py" /usr/local/bin/redrix-v4l2-relay
  log "已安装按需桥接守护程序: /usr/local/bin/redrix-v4l2-relay"

  if [[ -n "$TARGET_USER" && "$TARGET_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
    USER_UID="$(id -u "$TARGET_USER")"
    UNIT_DIR="${USER_HOME}/.config/systemd/user"
    install -d -m 0755 -o "$TARGET_USER" -g "$TARGET_USER" \
      "${USER_HOME}/.config" "${USER_HOME}/.config/systemd" "$UNIT_DIR"
    install -m 0644 -o "$TARGET_USER" -g "$TARGET_USER" \
      "${SCRIPT_DIR}/files/redrix-v4l2-relay.service" "${UNIT_DIR}/redrix-v4l2-relay.service"

    if [[ -S "/run/user/${USER_UID}/bus" ]]; then
      su - "$TARGET_USER" -c "XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user enable --now redrix-v4l2-relay.service" \
        && log "已为用户 '${TARGET_USER}' 启用并启动 redrix-v4l2-relay.service。" \
        || warn "未能立即启动 redrix-v4l2-relay.service，重启登录后会自动启动。"
    else
      install -d -m 0755 -o "$TARGET_USER" -g "$TARGET_USER" "${UNIT_DIR}/default.target.wants"
      ln -sf ../redrix-v4l2-relay.service "${UNIT_DIR}/default.target.wants/redrix-v4l2-relay.service"
      chown -h "$TARGET_USER:$TARGET_USER" "${UNIT_DIR}/default.target.wants/redrix-v4l2-relay.service"
      log "已为用户 '${TARGET_USER}' 配置开机自启 redrix-v4l2-relay.service。"
    fi
  else
    warn "未能识别普通用户名，请手动将 files/redrix-v4l2-relay.service 放到 ~/.config/systemd/user/ 并启用。"
  fi
else
  log "已跳过按需 V4L2 虚拟摄像头桥接安装 (--no-v4l2-relay)。"
fi

cat <<EOF

========================================================================
  Google Redrix 摄像头修复安装完成！
========================================================================
后续步骤:
EOF
if ((NEED_REBOOT == 1)); then
  cat <<'EOF'
  1. 请【重启电脑】以加载新的 ACPI SSDT 补丁镜像 (/boot/acpi_redrix_cam_fix.img)。
  2. 重启后可验证内核与 libcamera 是否识别摄像头:
       dmesg | grep -iE 'ACPI.*override|ov5675|ipu6'
       cam -l
     预期看到: 1: Internal front camera (\_SB_.PCI0.I2C2.CAM0)
  3. 应用使用方式:
     - GNOME 相机 / Firefox / Chrome (开启 chrome://flags/#enable-webrtc-pipewire-camera): 直接可用
     - 微信 / QQ / Telegram / Zoom / Flatpak 应用: 在摄像头设置中选择 "Redrix Webcam" 即可（平时自动休眠 0 耗电）
EOF
else
  cat <<'EOF'
  1. 当前固件 SSDT 无需覆盖，调优与按需虚拟摄像头桥接已直接生效，可立即验证:
       cam -l
  2. GNOME 相机 / Firefox / Chrome 可原生使用；微信 / QQ / Telegram / Zoom 请选择 "Redrix Webcam"。
EOF
fi
