#!/usr/bin/env bash
set -euo pipefail

IMG_NAME="acpi_redrix_cam_fix.img"
IMG_PATH="/boot/${IMG_NAME}"
GRUB_DEFAULT="/etc/default/grub"
TUNING_DST="/usr/share/libcamera/ipa/simple/ov5675.yaml"

log()  { printf '\033[1;32m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[ERR ]\033[0m %s\n' "$*" >&2; }

if [[ $EUID -ne 0 ]]; then
  err "请使用 root 权限运行，例如: sudo ./uninstall.sh"
  exit 1
fi

TARGET_USER="${SUDO_USER:-}"
if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
  TARGET_USER="$(logname 2>/dev/null || true)"
fi

# 1. 移除 early-initrd 镜像与 GRUB 配置
if [[ -f "$IMG_PATH" ]]; then
  rm -f "$IMG_PATH"
  log "已删除 ${IMG_PATH}"
fi

if [[ -f "$GRUB_DEFAULT" ]] && grep -q "$IMG_NAME" "$GRUB_DEFAULT"; then
  python3 - "$GRUB_DEFAULT" "$IMG_NAME" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
img = sys.argv[2]
lines = p.read_text().splitlines(keepends=True)
out = []
for line in lines:
    if line.strip() == "# Added by redrix-camera-fix (OV5675 ACPI SSDT port 2 fix)":
        continue
    m = re.match(r'^([ \t]*GRUB_EARLY_INITRD_LINUX_CUSTOM=)["\']?([^"\'\n]*)["\']?([ \t]*\n?)$', line)
    if m:
        tokens = [t for t in m.group(2).split() if t != img]
        if tokens:
            out.append(f'{m.group(1)}"{" ".join(tokens)}"{m.group(3)}')
        continue
    out.append(line)
p.write_text("".join(out))
PY
  log "已从 ${GRUB_DEFAULT} 移除 ${IMG_NAME}"
  if command -v grub-mkconfig >/dev/null 2>&1 && [[ -d /boot/grub ]]; then
    log "正在重新生成 /boot/grub/grub.cfg..."
    grub-mkconfig -o /boot/grub/grub.cfg
  fi
fi

# 2. 移除 OV5675 色彩调优文件
if [[ -f "$TUNING_DST" ]]; then
  rm -f "$TUNING_DST"
  log "已删除 ${TUNING_DST}"
fi

# 3. 移除 WirePlumber CPU SoftISP drop-in 与按需 V4L2 桥接服务
if [[ -n "$TARGET_USER" && "$TARGET_USER" != "root" ]]; then
  USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
  USER_UID="$(id -u "$TARGET_USER")"
  WP_CONF="${USER_HOME}/.config/systemd/user/wireplumber.service.d/libcamera-cpu.conf"
  RELAY_UNIT="${USER_HOME}/.config/systemd/user/redrix-v4l2-relay.service"

  if [[ -f "$RELAY_UNIT" || -L "${USER_HOME}/.config/systemd/user/default.target.wants/redrix-v4l2-relay.service" ]]; then
    if [[ -S "/run/user/${USER_UID}/bus" ]]; then
      su - "$TARGET_USER" -c "XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user disable --now redrix-v4l2-relay.service" || true
    fi
    rm -f "$RELAY_UNIT" "${USER_HOME}/.config/systemd/user/default.target.wants/redrix-v4l2-relay.service"
    log "已移除 ${RELAY_UNIT}"
  fi

  if [[ -f "$WP_CONF" ]]; then
    rm -f "$WP_CONF"
    rmdir "${USER_HOME}/.config/systemd/user/wireplumber.service.d" 2>/dev/null || true
    log "已删除 ${WP_CONF}"
  fi

  if [[ -S "/run/user/${USER_UID}/bus" ]]; then
    su - "$TARGET_USER" -c "XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/${USER_UID} systemctl --user restart wireplumber.service" || true
  fi
fi

# 4. 移除按需桥接脚本与 v4l2loopback 自动加载配置
for f in /usr/local/bin/redrix-v4l2-relay /etc/modules-load.d/v4l2loopback.conf /etc/modprobe.d/v4l2loopback.conf; do
  if [[ -f "$f" ]]; then
    rm -f "$f"
    log "已删除 ${f}"
  fi
done

log "卸载完成。重启后 ACPI SSDT 将恢复为固件原始版本。"
