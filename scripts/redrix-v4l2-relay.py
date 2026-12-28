#!/usr/bin/env python3
"""
On-demand V4L2 loopback relay for Google Redrix (Intel IPU6 + OV5675).

- Keeps /dev/video60 ("Redrix Webcam") registered in CAPTURE mode (1280x720 YUY2)
  so WeChat, QQ, Telegram, Zoom, and Flatpak apps always detect it as a standard
  USB webcam.
- Streams from PipeWire's `libcamera_input.*` node via `pipewiresrc`, so
  PipeWire/WirePlumber remains the single owner of the physical OV5675 camera:
  GNOME Snapshot, Firefox, Chrome, WeChat, and QQ can even share the camera
  simultaneously without "Pipeline handler in use by another process" errors.
- Consumes ~0% CPU and keeps the physical camera OFF when idle.
- Automatically starts streaming when any app opens /dev/video60, and stops 2-3s
  after the last app closes it (using both V4L2_EVENT_PRI_CLIENT_USAGE and a
  lightweight /proc fd watchdog to work around v4l2loopback missed-release bugs).
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import struct
import subprocess
import time

# Fallback env in case pipewiresrc is unavailable and libcamerasrc is used directly
os.environ.setdefault("LIBCAMERA_SOFTISP_MODE", "cpu")

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

try:
    from gi.repository import GLibUnix  # noqa: E402
except ImportError:
    GLibUnix = None

# x86_64 Linux V4L2 constants (verified against <linux/videodev2.h> and v4l2loopback 0.15.4)
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_SUBSCRIBE_EVENT = 0x4020565A
VIDIOC_DQEVENT = 0x80885659

V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_PIX_FMT_YUYV = 0x56595559  # 'YUYV'
V4L2_FIELD_NONE = 1
V4L2_COLORSPACE_SRGB = 8

V4L2_EVENT_PRIVATE_START = 0x08000000
V4L2LOOPBACK_EVENT_OFFSET = 0x08E00000
V4L2_EVENT_PRI_CLIENT_USAGE = V4L2_EVENT_PRIVATE_START + V4L2LOOPBACK_EVENT_OFFSET + 1
V4L2_EVENT_SUB_FL_SEND_INITIAL = 0x1

DEVICE = os.environ.get("REDRIX_V4L2_DEVICE", "/dev/video60")
WIDTH = int(os.environ.get("REDRIX_V4L2_WIDTH", "1280"))
HEIGHT = int(os.environ.get("REDRIX_V4L2_HEIGHT", "720"))
IDLE_GRACE_MS = int(os.environ.get("REDRIX_V4L2_IDLE_GRACE_MS", "2000"))

BLACK_YUYV = b"\x10\x80" * (WIDTH * HEIGHT)
IGNORED_PROBERS = {"wireplumber", "pipewire", "udevadm", "systemd-udevd"}


def log(msg: str) -> None:
    print(f"[redrix-v4l2-relay] {msg}", flush=True)


def add_unix_signal(sig: int, callback) -> None:
    if GLibUnix is not None and hasattr(GLibUnix, "signal_add"):
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, callback)
    else:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, callback)


def has_external_opener(dev_path: str) -> bool:
    """Return True if any non-prober process (other than self) has dev_path open."""
    my_uid = os.getuid()
    my_pid = os.getpid()
    real_dev = os.path.realpath(dev_path)
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return False

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
            comm_path = f"/proc/{pid}/comm"
            with open(comm_path, "r", encoding="utf-8", errors="ignore") as f:
                if f.read().strip() in IGNORED_PROBERS:
                    continue
            for fd in os.scandir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(fd.path) == real_dev:
                        return True
                except OSError:
                    pass
        except OSError:
            pass
    return False


def find_pipewire_libcamera_target() -> str | None:
    """Find the PipeWire node.name for the physical libcamera source (never v4l2loopback)."""
    override = os.environ.get("REDRIX_PW_TARGET")
    if override:
        return override
    try:
        out = subprocess.check_output(["pw-dump"], text=True, timeout=3)
        objs = json.loads(out)
    except Exception as exc:
        log(f"pw-dump unavailable ({exc}), will fall back to libcamerasrc")
        return None

    for obj in objs:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        props = obj.get("info", {}).get("props", {})
        node_name = props.get("node.name", "")
        media_class = props.get("media.class", "")
        if media_class == "Video/Source" and node_name.startswith("libcamera_input."):
            return node_name
    return None


def init_loopback_device(dev_path: str) -> int:
    fd = -1
    last_err: Exception | None = None
    # Wait up to 10s for device node + systemd-logind uaccess ACL at boot
    for _ in range(50):
        if os.path.exists(dev_path):
            try:
                fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
                break
            except PermissionError as exc:
                last_err = exc
        time.sleep(0.2)

    if fd < 0:
        if last_err is not None:
            raise last_err
        raise FileNotFoundError(f"Loopback device {dev_path} not found")

    # struct v4l2_format (208 bytes): type at 0, v4l2_pix_format at offset 8
    fmt = bytearray(208)
    struct.pack_into("<I", fmt, 0, V4L2_BUF_TYPE_VIDEO_OUTPUT)
    bytesperline = WIDTH * 2
    sizeimage = bytesperline * HEIGHT
    struct.pack_into(
        "<IIIIIII",
        fmt,
        8,
        WIDTH,
        HEIGHT,
        V4L2_PIX_FMT_YUYV,
        V4L2_FIELD_NONE,
        bytesperline,
        sizeimage,
        V4L2_COLORSPACE_SRGB,
    )
    fcntl.ioctl(fd, VIDIOC_S_FMT, fmt)

    # Write 1 black frame so v4l2loopback acquires output token and exposes VIDEO_CAPTURE
    os.write(fd, BLACK_YUYV)

    # Subscribe to V4L2_EVENT_PRI_CLIENT_USAGE (struct v4l2_event_subscription = 32 bytes)
    sub = bytearray(32)
    struct.pack_into(
        "<III", sub, 0, V4L2_EVENT_PRI_CLIENT_USAGE, 0, V4L2_EVENT_SUB_FL_SEND_INITIAL
    )
    fcntl.ioctl(fd, VIDIOC_SUBSCRIBE_EVENT, sub)
    return fd


class OnDemandRelay:
    def __init__(self, out_fd: int) -> None:
        self.out_fd = out_fd
        self.pipeline: Gst.Pipeline | None = None
        self.stop_timer_id: int = 0
        self.active_watchdog_id: int = 0
        self.idle_poll_id: int = 0
        self.empty_checks: int = 0
        self.active_clients: int = 0
        self.token_stuck: bool = False
        self.loop = GLib.MainLoop()

    def _on_new_sample(self, sink: Gst.Element) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                os.write(self.out_fd, mapinfo.data)
            except OSError as exc:
                log(f"write frame failed: {exc}")
            finally:
                buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    def _on_bus_message(self, _bus: Gst.Bus, msg: Gst.Message) -> bool:
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log(f"GStreamer error: {err} ({dbg})")
            self.stop_pipeline()
        elif msg.type == Gst.MessageType.EOS:
            log("GStreamer EOS")
            self.stop_pipeline()
        return True

    def _ensure_active_watchdog(self) -> None:
        self.empty_checks = 0
        if not self.active_watchdog_id:
            self.active_watchdog_id = GLib.timeout_add(1500, self._on_active_watchdog)

    def _stop_active_watchdog(self) -> None:
        if self.active_watchdog_id:
            GLib.source_remove(self.active_watchdog_id)
            self.active_watchdog_id = 0
        self.empty_checks = 0

    def _ensure_idle_poll(self) -> None:
        if not self.idle_poll_id:
            self.idle_poll_id = GLib.timeout_add(1000, self._on_idle_poll)

    def _stop_idle_poll(self) -> None:
        if self.idle_poll_id:
            GLib.source_remove(self.idle_poll_id)
            self.idle_poll_id = 0

    def _on_active_watchdog(self) -> bool:
        if self.pipeline is None:
            self.active_watchdog_id = 0
            return False

        if has_external_opener(DEVICE):
            self.empty_checks = 0
            return True

        self.empty_checks += 1
        if self.empty_checks >= 2:
            if self.active_clients > 0:
                log(
                    f"No external process holds {DEVICE} (v4l2loopback missed release) "
                    f"-> stopping stream"
                )
                self.token_stuck = True
            else:
                log(f"No external process holds {DEVICE} -> stopping stream")
            self.stop_pipeline()
            return False
        return True

    def _on_idle_poll(self) -> bool:
        if self.pipeline is not None or not self.token_stuck:
            self.idle_poll_id = 0
            return False
        if has_external_opener(DEVICE):
            log(f"Detected external opener on {DEVICE} (fallback poll) -> starting stream")
            self.start_pipeline()
            self.idle_poll_id = 0
            return False
        return True

    def start_pipeline(self) -> None:
        if self.stop_timer_id:
            GLib.source_remove(self.stop_timer_id)
            self.stop_timer_id = 0
        self._stop_idle_poll()
        if self.pipeline is not None:
            self.empty_checks = 0
            return

        pw_target = find_pipewire_libcamera_target()
        if pw_target:
            src_desc = (
                f'pipewiresrc target-object="{pw_target}" '
                f'client-name="redrix-v4l2-relay" do-timestamp=true'
            )
            source_label = f"PipeWire ({pw_target})"
        else:
            src_desc = f"libcamerasrc ! video/x-raw,width={WIDTH},height={HEIGHT}"
            source_label = "libcamerasrc (fallback)"

        pipe_str = (
            f"{src_desc} ! "
            f"videoconvert ! videoscale ! "
            f"video/x-raw,format=YUY2,width={WIDTH},height={HEIGHT} ! "
            f"appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false"
        )
        log(f"Client connected -> starting stream from {source_label} -> {WIDTH}x{HEIGHT} YUY2")
        pipeline = Gst.parse_launch(pipe_str)
        sink = pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_new_sample)
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)
        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            log("Failed to start GStreamer pipeline")
            pipeline.set_state(Gst.State.NULL)
            return
        self.pipeline = pipeline
        self._ensure_active_watchdog()

    def stop_pipeline(self) -> bool:
        self.stop_timer_id = 0
        self._stop_active_watchdog()
        if self.pipeline is None:
            return False
        log("Stopping stream -> physical camera released (0% idle)")
        bus = self.pipeline.get_bus()
        if bus is not None:
            bus.remove_signal_watch()
        self.pipeline.set_state(Gst.State.NULL)
        self.pipeline = None
        try:
            os.write(self.out_fd, BLACK_YUYV)
        except OSError:
            pass
        if self.token_stuck:
            self._ensure_idle_poll()
        return False

    def schedule_stop(self) -> None:
        if self.pipeline is None or self.stop_timer_id:
            return
        self.stop_timer_id = GLib.timeout_add(IDLE_GRACE_MS, self.stop_pipeline)

    def on_v4l2_event(self, _fd: int, _cond: GLib.IOCondition) -> bool:
        while True:
            ev = bytearray(136)
            try:
                fcntl.ioctl(self.out_fd, VIDIOC_DQEVENT, ev)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.EAGAIN):
                    break
                log(f"VIDIOC_DQEVENT error: {exc}")
                break
            ev_type = struct.unpack_from("<I", ev, 0)[0]
            if ev_type == V4L2_EVENT_PRI_CLIENT_USAGE:
                count = struct.unpack_from("<I", ev, 8)[0]
                self.active_clients = count
                if count > 0:
                    self.token_stuck = False
                    self.start_pipeline()
                else:
                    self.token_stuck = False
                    self._stop_idle_poll()
                    log(f"Client disconnected -> will stop stream in {IDLE_GRACE_MS / 1000:.1f}s")
                    self.schedule_stop()
        return True

    def shutdown(self) -> bool:
        log("Shutting down...")
        if self.stop_timer_id:
            GLib.source_remove(self.stop_timer_id)
            self.stop_timer_id = 0
        self._stop_active_watchdog()
        self._stop_idle_poll()
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        self.loop.quit()
        return False

    def run(self) -> None:
        GLib.io_add_watch(
            self.out_fd, GLib.PRIORITY_DEFAULT, GLib.IO_PRI, self.on_v4l2_event
        )
        add_unix_signal(signal.SIGINT, self.shutdown)
        add_unix_signal(signal.SIGTERM, self.shutdown)
        log(f"Ready on {DEVICE} ({WIDTH}x{HEIGHT} YUY2), waiting for apps...")
        self.loop.run()


def main() -> int:
    Gst.init(None)
    out_fd = init_loopback_device(DEVICE)
    relay = OnDemandRelay(out_fd)
    try:
        relay.run()
    finally:
        os.close(out_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
