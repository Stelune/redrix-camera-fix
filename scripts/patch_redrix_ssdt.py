#!/usr/bin/env python3
"""
Dynamically patch Google Redrix Coreboot ACPI SSDT so OVTI5675 (CAM0)
points to IPU0 CSI-2 port 2 instead of port 1, and build an early-initrd
CPIO image (kernel/firmware/acpi/ssdt.aml).

Exit codes:
  0  - Patched successfully and wrote output image (and/or AML).
  20 - Target SSDT already has CAM0 -> IPU0 port 2 (no ACPI override needed).
  1  - Error / unexpected ACPI table structure.
"""

from __future__ import annotations

import argparse
import difflib
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

EXIT_ALREADY_FIXED = 20


def decode_pkg_length(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode ACPI AML PkgLength at `pos`. Returns (pkg_len, encoded_byte_count)."""
    b0 = buf[pos]
    byte_count = (b0 >> 6) & 0x03
    if byte_count == 0:
        return b0 & 0x3F, 1
    if (b0 & 0x30) != 0:
        raise ValueError(f"Invalid PkgLength lead byte 0x{b0:02x} at 0x{pos:x}")
    length = b0 & 0x0F
    for i in range(1, byte_count + 1):
        length |= buf[pos + i] << (4 + 8 * (i - 1))
    return length, byte_count + 1


def encode_pkg_length(length: int, orig_byte_count: int) -> bytes:
    """Re-encode ACPI AML PkgLength keeping the exact same encoded byte width."""
    if orig_byte_count == 1:
        if length > 0x3F:
            raise ValueError(f"PkgLength 0x{length:x} overflows 1-byte encoding")
        return bytes([length])
    max_val = (1 << (4 + 8 * (orig_byte_count - 1))) - 1
    if length > max_val:
        raise ValueError(
            f"PkgLength 0x{length:x} overflows {orig_byte_count}-byte encoding"
        )
    out = bytearray(orig_byte_count)
    out[0] = ((orig_byte_count - 1) << 6) | (length & 0x0F)
    rem = length >> 4
    for i in range(1, orig_byte_count):
        out[i] = rem & 0xFF
        rem >>= 8
    return bytes(out)


def find_enclosing_container(
    data: bytes, opcode: bytes, target_pos: int, required_tag: bytes | None = None
) -> tuple[int, int, int]:
    """
    Find the innermost AML container starting with `opcode` whose PkgLength span
    contains `target_pos`. Returns (pkg_len_pos, pkg_len, pkg_len_width).
    """
    best: tuple[int, int, int] | None = None
    start = 36
    op_len = len(opcode)
    while True:
        idx = data.find(opcode, start, target_pos)
        if idx == -1:
            break
        start = idx + 1
        pkg_pos = idx + op_len
        if pkg_pos >= len(data):
            continue
        try:
            pkg_len, width = decode_pkg_length(data, pkg_pos)
        except ValueError:
            continue
        end_pos = pkg_pos + pkg_len
        if pkg_pos < target_pos < end_pos <= len(data):
            if required_tag is not None:
                header_slice = data[pkg_pos + width : pkg_pos + width + 24]
                if required_tag not in header_slice:
                    continue
            if best is None or pkg_len < best[1]:
                best = (pkg_pos, pkg_len, width)
    if best is None:
        raise RuntimeError(
            f"Could not find enclosing container opcode={opcode.hex()} for pos 0x{target_pos:x}"
        )
    return best


def find_all_enclosing_packages(
    data: bytes, region_start: int, target_pos: int
) -> list[tuple[int, int, int]]:
    """
    Find all nested PackageOp (0x12) containers within [region_start, target_pos)
    whose decoded PkgLength spans strictly enclose `target_pos`.
    """
    results: list[tuple[int, int, int]] = []
    pos = region_start
    while True:
        idx = data.find(b"\x12", pos, target_pos)
        if idx == -1:
            break
        pos = idx + 1
        pkg_pos = idx + 1
        if pkg_pos >= len(data):
            continue
        try:
            pkg_len, width = decode_pkg_length(data, pkg_pos)
        except ValueError:
            continue
        end_pos = pkg_pos + pkg_len
        if pkg_pos + width < target_pos < end_pos <= len(data):
            # Sanity check: the byte right after PkgLength is NumElements (reasonable <= 64)
            num_elems = data[pkg_pos + width]
            if 1 <= num_elems <= 64:
                results.append((pkg_pos, pkg_len, width))
    # Sort outermost -> innermost and verify strict nesting
    results.sort(key=lambda item: item[0])
    nested: list[tuple[int, int, int]] = []
    for item in results:
        if not nested or (item[0] + item[1] <= nested[-1][0] + nested[-1][1]):
            nested.append(item)
    return nested


def build_newc_cpio(entries: list[tuple[str, bytes]]) -> bytes:
    """Build an uncompressed SVR4 portable 'newc' CPIO archive in pure Python."""
    out = bytearray()
    ino = 1

    def pad4(buf: bytearray) -> None:
        rem = len(buf) % 4
        if rem:
            buf.extend(b"\x00" * (4 - rem))

    def add_entry(name: str, mode: int, payload: bytes) -> None:
        nonlocal ino
        name_bytes = name.encode("ascii") + b"\x00"
        header = (
            f"070701"
            f"{ino:08X}"
            f"{mode:08X}"
            f"{0:08X}"  # uid
            f"{0:08X}"  # gid
            f"{1:08X}"  # nlink
            f"{0:08X}"  # mtime
            f"{len(payload):08X}"
            f"{0:08X}"  # devmajor
            f"{0:08X}"  # devminor
            f"{0:08X}"  # rdevmajor
            f"{0:08X}"  # rdevminor
            f"{len(name_bytes):08X}"
            f"{0:08X}"  # check
        ).encode("ascii")
        ino += 1
        out.extend(header)
        out.extend(name_bytes)
        pad4(out)
        out.extend(payload)
        pad4(out)

    # Emit parent directories explicitly
    emitted_dirs: set[str] = set()
    for rel_path, content in entries:
        parts = rel_path.strip("/").split("/")
        for depth in range(1, len(parts)):
            d = "/".join(parts[:depth])
            if d not in emitted_dirs:
                add_entry(d, 0o040755, b"")
                emitted_dirs.add(d)
        add_entry("/".join(parts), 0o100644, content)

    add_entry("TRAILER!!!", 0, b"")
    # Pad archive to 512-byte block boundary (standard initramfs convention)
    rem = len(out) % 512
    if rem:
        out.extend(b"\x00" * (512 - rem))
    return bytes(out)


def verify_with_iasl(orig_aml: bytes, patched_aml: bytes, dsdt_path: Path) -> None:
    iasl = shutil.which("iasl")
    if not iasl or not dsdt_path.exists():
        print("[WARN] iasl 或 DSDT 不可用，跳过反编译差异校验。")
        return

    with tempfile.TemporaryDirectory(prefix="redrix-ssdt-verify-") as tmp:
        tmp_dir = Path(tmp)
        dsdt_copy = tmp_dir / "DSDT"
        orig_file = tmp_dir / "orig.aml"
        fixed_file = tmp_dir / "fixed.aml"
        dsdt_copy.write_bytes(dsdt_path.read_bytes())
        orig_file.write_bytes(orig_aml)
        fixed_file.write_bytes(patched_aml)

        for target in (orig_file, fixed_file):
            res = subprocess.run(
                [iasl, "-e", str(dsdt_copy), "-d", str(target)],
                cwd=tmp_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f"iasl 反编译 {target.name} 失败:\n{res.stdout}")

        orig_dsl = (tmp_dir / "orig.dsl").read_text(errors="replace").splitlines()
        fixed_dsl = (tmp_dir / "fixed.dsl").read_text(errors="replace").splitlines()

        diff_lines = [
            line
            for line in difflib.unified_diff(
                orig_dsl, fixed_dsl, fromfile="orig.dsl", tofile="fixed.dsl", n=0
            )
            if not line.startswith(("@@", "---", "+++"))
            and not line.startswith(("- * ", "+ * "))
            and "Disassembly of" not in line
            and "Input file" not in line
        ]
        # Filter comment-only header differences (like checksum/length comments)
        code_diffs = [
            l for l in diff_lines if not l[1:].lstrip().startswith(("//", "/*"))
        ]
        print("[INFO] iasl 反编译验证通过，AML 语义改动如下:")
        for line in code_diffs:
            print(f"       {line}")
        if len(code_diffs) > 10:
            raise RuntimeError(
                f"反编译改动行数异常 ({len(code_diffs)} 行)，已中止以防破坏 SSDT。"
            )


def patch_ssdt(orig: bytes) -> tuple[bytes, str]:
    if len(orig) < 36 or orig[:4] != b"SSDT":
        raise RuntimeError("输入文件不是有效的 ACPI SSDT 表。")

    hdr_len = struct.unpack_from("<I", orig, 4)[0]
    if hdr_len != len(orig):
        raise RuntimeError(
            f"SSDT 头部长度 ({hdr_len}) 与实际文件长度 ({len(orig)}) 不一致。"
        )

    # 1. 确认存在 IPU0 与 OVTI5675
    ipu_pos = orig.find(b"IPU0")
    if ipu_pos == -1:
        raise RuntimeError("SSDT 中未找到 IPU0 设备。")
    ipu_dev_pkg, ipu_dev_len, _ = find_enclosing_container(
        orig, b"\x5b\x82", ipu_pos + 4, required_tag=b"IPU0"
    )
    ipu_slice = orig[ipu_dev_pkg : ipu_dev_pkg + ipu_dev_len]
    if b"\rport\x00\x0a\x02" not in ipu_slice:
        raise RuntimeError(
            "IPU0 未声明 port = 2，当前固件结构与 Redrix 已知 Bug 不匹配，拒绝盲目修补。"
        )

    ov_pos = orig.find(b"OVTI5675")
    if ov_pos == -1:
        raise RuntimeError("SSDT 中未找到 OVTI5675 传感器节点。")

    cam_dev_pkg, cam_dev_len, cam_dev_w = find_enclosing_container(
        orig, b"\x5b\x82", ov_pos, required_tag=b"CAM0"
    )
    cam_dev_end = cam_dev_pkg + cam_dev_len

    scope_pkg, scope_len, scope_w = find_enclosing_container(
        orig, b"\x10", cam_dev_pkg, required_tag=b"I2C2"
    )

    # 2. 在 CAM0 内部定位 EP00 的 remote-endpoint
    ep00_marker = orig.find(b"\x08EP00\x12", cam_dev_pkg, cam_dev_end)
    if ep00_marker == -1:
        raise RuntimeError("在 Device(CAM0) 中未找到 Name(EP00, Package...)。")

    re_key = orig.find(b"\rremote-endpoint\x00", ep00_marker, cam_dev_end)
    if re_key == -1:
        raise RuntimeError("在 CAM0.EP00 中未找到 remote-endpoint 属性。")

    already_pat = b"\x03IPU0\x0a\x02\x00"
    buggy_pat = b"\x03IPU0\x01\x00"

    if orig.find(already_pat, re_key, min(re_key + 40, cam_dev_end)) != -1:
        return orig, "already_fixed"

    bug_pos = orig.find(buggy_pat, re_key, min(re_key + 40, cam_dev_end))
    if bug_pos == -1:
        raise RuntimeError(
            "CAM0.EP00 的 remote-endpoint 既不是 {IPU0, 1, 0} 也不是 {IPU0, 2, 0}，结构未知。"
        )
    one_opcode_pos = bug_pos + 5  # points to 0x01 (OneOp)

    # 3. 找出 EP00 内所有包裹 one_opcode_pos 的 PackageOp (0x12)
    ep_packages = find_all_enclosing_packages(orig, ep00_marker, one_opcode_pos)
    if len(ep_packages) < 2:
        raise RuntimeError(f"未能正确定位 EP00 嵌套 Package（仅找到 {len(ep_packages)} 层）。")

    # 4. 在 CAM0 内部定位 SSDB 的 link 字段（Buffer offset 0x1c）
    ssdb_pos = orig.find(b"SSDB", one_opcode_pos, cam_dev_end)
    if ssdb_pos == -1:
        raise RuntimeError("在 Device(CAM0) 中未找到 SSDB 方法。")
    buf_op_pos = orig.find(b"\xa4\x11", ssdb_pos, min(ssdb_pos + 16, cam_dev_end))
    if buf_op_pos == -1:
        raise RuntimeError("在 Method(SSDB) 中未找到 Return(Buffer...)。")
    buf_pkg_pos = buf_op_pos + 2
    _, buf_pkg_w = decode_pkg_length(orig, buf_pkg_pos)
    buf_size_pos = buf_pkg_pos + buf_pkg_w
    if orig[buf_size_pos : buf_size_pos + 2] != b"\x0a\x70":
        raise RuntimeError(
            f"SSDB Buffer 长度不是预期的 0x70 (实际: {orig[buf_size_pos:buf_size_pos+2].hex()})。"
        )
    ssdb_data_start = buf_size_pos + 2
    ssdb_link_pos = ssdb_data_start + 0x1C
    ssdb_lanes_pos = ssdb_data_start + 0x1D
    if orig[ssdb_link_pos] != 0x01 or orig[ssdb_lanes_pos] != 0x02:
        raise RuntimeError(
            f"SSDB (link={orig[ssdb_link_pos]}, lanes={orig[ssdb_lanes_pos]}) 与预期的 (1, 2) 不符。"
        )

    # 5. 应用二进制补丁：
    #    - 更新所有包裹 one_opcode_pos 的 PkgLength (+1)
    #    - 将 OneOp (0x01) 替换为 BytePrefix 0x02 (0x0a 0x02) (+1 字节)
    #    - 将 SSDB.link 0x01 -> 0x02 (原地 1 字节)
    #    - Header Length +1, OEM Revision +1, 重新计算 Checksum
    patched = bytearray(orig)

    enclosing_pkgs = [
        (scope_pkg, scope_len, scope_w),
        (cam_dev_pkg, cam_dev_len, cam_dev_w),
        *ep_packages,
    ]
    for pkg_pos, pkg_len, width in enclosing_pkgs:
        new_enc = encode_pkg_length(pkg_len + 1, width)
        patched[pkg_pos : pkg_pos + width] = new_enc

    # Update SSDB link before shifting indices by +1
    patched[ssdb_link_pos] = 0x02

    # Replace 0x01 -> 0x0a 0x02 at one_opcode_pos
    patched[one_opcode_pos : one_opcode_pos + 1] = b"\x0a\x02"

    # Update ACPI table header: Length, OEM Revision, Checksum
    struct.pack_into("<I", patched, 4, len(patched))
    oem_rev = struct.unpack_from("<I", patched, 24)[0]
    struct.pack_into("<I", patched, 24, oem_rev + 1)
    patched[9] = 0
    patched[9] = (-sum(patched)) & 0xFF

    assert sum(patched) % 256 == 0, "ACPI checksum verification failed"
    return bytes(patched), f"patched (OEM Revision 0x{oem_rev:08x} -> 0x{oem_rev + 1:08x})"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Dynamic ACPI SSDT patcher for Google Redrix OV5675 camera"
    )
    parser.add_argument(
        "--ssdt",
        type=Path,
        default=Path("/sys/firmware/acpi/tables/SSDT"),
        help="输入 SSDT 路径（默认: /sys/firmware/acpi/tables/SSDT）",
    )
    parser.add_argument(
        "--dsdt",
        type=Path,
        default=Path("/sys/firmware/acpi/tables/DSDT"),
        help="用于 iasl 校验的 DSDT 路径（默认: /sys/firmware/acpi/tables/DSDT）",
    )
    parser.add_argument(
        "--out-img",
        type=Path,
        default=Path("/boot/acpi_redrix_cam_fix.img"),
        help="输出的 early-initrd CPIO 镜像路径",
    )
    parser.add_argument(
        "--out-aml",
        type=Path,
        default=None,
        help="可选：同时导出修补后的原始 AML 文件路径",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="跳过 iasl 反编译差异校验",
    )
    args = parser.parse_args()

    if not args.ssdt.exists():
        print(f"[ERR ] 找不到 SSDT 文件: {args.ssdt}", file=sys.stderr)
        return 1

    orig = args.ssdt.read_bytes()
    try:
        patched, status = patch_ssdt(orig)
    except Exception as exc:
        print(f"[ERR ] 修补 SSDT 失败: {exc}", file=sys.stderr)
        return 1

    if status == "already_fixed":
        print("[INFO] 检测到当前 SSDT 中 CAM0.EP00 已指向 IPU0 port 2，无需生成 ACPI 覆盖镜像。")
        return EXIT_ALREADY_FIXED

    print(f"[INFO] SSDT 二进制修补成功: {status} (大小 {len(orig)} -> {len(patched)} 字节)")

    if not args.no_verify:
        try:
            verify_with_iasl(orig, patched, args.dsdt)
        except Exception as exc:
            print(f"[ERR ] {exc}", file=sys.stderr)
            return 1

    if args.out_aml is not None:
        args.out_aml.parent.mkdir(parents=True, exist_ok=True)
        args.out_aml.write_bytes(patched)
        print(f"[INFO] 已导出修补后的 AML: {args.out_aml}")

    cpio_bytes = build_newc_cpio([("kernel/firmware/acpi/ssdt.aml", patched)])
    args.out_img.parent.mkdir(parents=True, exist_ok=True)
    args.out_img.write_bytes(cpio_bytes)
    print(f"[INFO] 已生成 early-initrd 镜像: {args.out_img} ({len(cpio_bytes)} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
