"""Pure-Python PE32/PE32+ resource icon extractor with strict header validation."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

RT_ICON = 3
RT_GROUP_ICON = 14

MAX_ICON_DIM = 1024
MAX_ICON_PAYLOAD = 4 * 1024 * 1024  # 4 MiB
MAX_ICON_ENTRIES = 64
_MAX_SECTIONS = 96
_MAX_DIR_ENTRIES = 512

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class _Section:
    virtual_address: int
    virtual_size: int
    raw_ptr: int
    raw_size: int


@dataclass(frozen=True)
class _ValidatedIconImage:
    width: int
    height: int
    color_count: int
    planes: int
    bit_count: int
    payload: bytes
    is_png: bool


def _read_at(fh: BinaryIO, file_size: int, offset: int, size: int) -> bytes | None:
    if offset < 0 or size < 0 or offset + size > file_size:
        return None
    fh.seek(offset)
    data = fh.read(size)
    return data if len(data) == size else None


def _rva_to_offset(sections: list[_Section], rva: int) -> int | None:
    for sec in sections:
        span = max(sec.virtual_size, sec.raw_size)
        if sec.virtual_address <= rva < sec.virtual_address + span:
            delta = rva - sec.virtual_address
            if delta < sec.raw_size:
                return sec.raw_ptr + delta
    return None


def _read_rsrc_entries(
    fh: BinaryIO,
    file_size: int,
    dir_offset: int,
) -> list[tuple[int, int]]:
    hdr = _read_at(fh, file_size, dir_offset, 16)
    if hdr is None:
        return []
    num_named, num_id = struct.unpack_from("<HH", hdr, 12)
    total = num_named + num_id
    if total == 0 or total > _MAX_DIR_ENTRIES:
        return []
    raw = _read_at(fh, file_size, dir_offset + 16, total * 8)
    if raw is None:
        return []
    entries: list[tuple[int, int]] = []
    for i in range(total):
        name_or_id, off = struct.unpack_from("<II", raw, i * 8)
        entries.append((name_or_id, off))
    return entries


def _read_leaf_data(
    fh: BinaryIO,
    file_size: int,
    sections: list[_Section],
    rsrc_base: int,
    entry_offset: int,
    max_size: int,
) -> bytes | None:
    if entry_offset & 0x80000000:
        return None
    leaf = _read_at(fh, file_size, rsrc_base + entry_offset, 16)
    if leaf is None:
        return None
    data_rva, data_size, _, _ = struct.unpack_from("<IIII", leaf, 0)
    if data_size == 0 or data_size > max_size:
        return None
    data_off = _rva_to_offset(sections, data_rva)
    if data_off is None:
        return None
    return _read_at(fh, file_size, data_off, data_size)


def _collect_first_leaf_per_id(
    fh: BinaryIO,
    file_size: int,
    sections: list[_Section],
    rsrc_base: int,
    type_subdir_off: int,
    max_item_size: int,
) -> dict[int, bytes]:
    result: dict[int, bytes] = {}
    for res_id, l2_off in _read_rsrc_entries(fh, file_size, rsrc_base + type_subdir_off):
        if not (l2_off & 0x80000000):
            continue
        lang_dir_off = l2_off & 0x7FFFFFFF
        for _, l3_off in _read_rsrc_entries(fh, file_size, rsrc_base + lang_dir_off):
            blob = _read_leaf_data(fh, file_size, sections, rsrc_base, l3_off, max_item_size)
            if blob is not None:
                result[res_id] = blob
                break
        if len(result) >= _MAX_DIR_ENTRIES:
            break
    return result


def _validate_image_payload(
    payload: bytes,
    color_count: int,
    planes: int,
    bit_count: int,
) -> _ValidatedIconImage | None:
    if not payload or len(payload) > MAX_ICON_PAYLOAD:
        return None

    if payload.startswith(_PNG_SIG):
        if len(payload) < 24:
            return None
        ihdr_len = struct.unpack_from(">I", payload, 8)[0]
        if ihdr_len != 13 or payload[12:16] != b"IHDR":
            return None
        width, height = struct.unpack_from(">II", payload, 16)
        if not (1 <= width <= MAX_ICON_DIM and 1 <= height <= MAX_ICON_DIM):
            return None
        return _ValidatedIconImage(
            width=width,
            height=height,
            color_count=color_count,
            planes=planes or 1,
            bit_count=bit_count or 32,
            payload=payload,
            is_png=True,
        )

    # DIB / BITMAPINFOHEADER
    if len(payload) < 40:
        return None
    bi_size, bi_width, bi_height, bi_planes, bi_bpp = struct.unpack_from("<IiiHH", payload, 0)
    if bi_size < 40 or bi_size > len(payload):
        return None
    width = bi_width
    height = abs(bi_height) // 2
    if not (1 <= width <= MAX_ICON_DIM and 1 <= height <= MAX_ICON_DIM):
        return None
    return _ValidatedIconImage(
        width=width,
        height=height,
        color_count=color_count,
        planes=bi_planes or planes or 1,
        bit_count=bi_bpp or bit_count or 32,
        payload=payload,
        is_png=False,
    )


def _build_ico_bytes(images: list[_ValidatedIconImage]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(images))
    dir_entries: list[bytes] = []
    offset = 6 + 16 * len(images)
    for img in images:
        w_byte = 0 if img.width >= 256 else img.width
        h_byte = 0 if img.height >= 256 else img.height
        dir_entries.append(
            struct.pack(
                "<BBBBHHII",
                w_byte,
                h_byte,
                img.color_count & 0xFF,
                0,
                img.planes & 0xFFFF,
                img.bit_count & 0xFFFF,
                len(img.payload),
                offset,
            )
        )
        offset += len(img.payload)
    return header + b"".join(dir_entries) + b"".join(img.payload for img in images)


def _parse_pe_icons(pe_path: Path) -> list[_ValidatedIconImage] | None:
    try:
        file_size = os.lstat(pe_path).st_size
    except OSError:
        return None
    if file_size < 64:
        return None

    try:
        with open(pe_path, "rb") as fh:
            dos = _read_at(fh, file_size, 0, 64)
            if dos is None or dos[:2] != b"MZ":
                return None
            pe_off = struct.unpack_from("<I", dos, 0x3C)[0]
            sig = _read_at(fh, file_size, pe_off, 4)
            if sig != b"PE\x00\x00":
                return None

            coff = _read_at(fh, file_size, pe_off + 4, 20)
            if coff is None:
                return None
            num_sections = struct.unpack_from("<H", coff, 2)[0]
            opt_size = struct.unpack_from("<H", coff, 16)[0]
            if num_sections == 0 or num_sections > _MAX_SECTIONS or opt_size < 96:
                return None

            opt = _read_at(fh, file_size, pe_off + 24, opt_size)
            if opt is None:
                return None
            magic = struct.unpack_from("<H", opt, 0)[0]
            if magic == 0x10B:  # PE32
                dd_start = 96
            elif magic == 0x20B:  # PE32+
                dd_start = 112
            else:
                return None
            if opt_size < dd_start + 24:
                return None

            rsrc_rva, rsrc_size = struct.unpack_from("<II", opt, dd_start + 16)
            if rsrc_rva == 0 or rsrc_size == 0:
                return None

            sec_table_off = pe_off + 24 + opt_size
            sec_raw = _read_at(fh, file_size, sec_table_off, num_sections * 40)
            if sec_raw is None:
                return None

            sections: list[_Section] = []
            for i in range(num_sections):
                vsize, vaddr, rsize, rptr = struct.unpack_from(
                    "<IIII", sec_raw, i * 40 + 8
                )
                sections.append(_Section(vaddr, vsize, rptr, rsize))

            rsrc_base = _rva_to_offset(sections, rsrc_rva)
            if rsrc_base is None:
                return None

            group_dir_off: int | None = None
            icon_dir_off: int | None = None
            for res_type, l1_off in _read_rsrc_entries(fh, file_size, rsrc_base):
                if not (l1_off & 0x80000000):
                    continue
                if res_type == RT_GROUP_ICON:
                    group_dir_off = l1_off & 0x7FFFFFFF
                elif res_type == RT_ICON:
                    icon_dir_off = l1_off & 0x7FFFFFFF

            if group_dir_off is None or icon_dir_off is None:
                return None

            groups = _collect_first_leaf_per_id(
                fh, file_size, sections, rsrc_base, group_dir_off, 64 * 1024
            )
            icons = _collect_first_leaf_per_id(
                fh, file_size, sections, rsrc_base, icon_dir_off, MAX_ICON_PAYLOAD
            )
            if not groups or not icons:
                return None

            for group_id in sorted(groups.keys()):
                grp = groups[group_id]
                if len(grp) < 6:
                    continue
                reserved, res_type, count = struct.unpack_from("<HHH", grp, 0)
                if reserved != 0 or res_type != 1 or count == 0 or count > MAX_ICON_ENTRIES:
                    continue
                if len(grp) < 6 + count * 14:
                    continue

                validated: list[_ValidatedIconImage] = []
                total_payload = 0
                for idx in range(count):
                    off = 6 + idx * 14
                    _w, _h, color_cnt, _res, planes, bpp, _bytes_in_res, icon_id = (
                        struct.unpack_from("<BBBBHHIH", grp, off)
                    )
                    raw_img = icons.get(icon_id)
                    if raw_img is None:
                        continue
                    total_payload += len(raw_img)
                    if total_payload > MAX_ICON_PAYLOAD:
                        return None
                    v_img = _validate_image_payload(raw_img, color_cnt, planes, bpp)
                    if v_img is not None:
                        validated.append(v_img)

                if validated:
                    return validated
    except (OSError, struct.error):
        return None
    return None


def extract_ico_bytes_from_pe(pe_path: str | Path) -> bytes | None:
    """Extract and reconstruct validated .ico bytes from a PE32/PE32+ binary."""
    images = _parse_pe_icons(Path(pe_path))
    if not images:
        return None
    return _build_ico_bytes(images)


def _save_ico_as_png_via_gdk(ico_bytes: bytes, dest_png: Path) -> bool:
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return False

    try:
        loader = GdkPixbuf.PixbufLoader.new_with_type("ico")
        loader.write(ico_bytes)
        loader.close()
        pixbuf = loader.get_pixbuf()
        if pixbuf is None:
            return False
        dest_png.parent.mkdir(parents=True, exist_ok=True)
        pixbuf.savev(str(dest_png), "png", [], [])
        return dest_png.is_file()
    except Exception:  # noqa: BLE001
        return False


def extract_icon_from_pe(pe_path: str | Path, output_path: str | Path) -> Path | None:
    """
    Extract the best icon from a PE32/PE32+ executable to `output_path`.

    Uses GdkPixbuf to convert .ico -> .png when available; otherwise writes
    validated PNG bytes directly if the best entry is PNG, or writes `.ico`.
    Returns the written Path, or None if no valid icon could be extracted.
    """
    images = _parse_pe_icons(Path(pe_path))
    if not images:
        return None

    best = max(images, key=lambda img: (img.width * img.height, img.bit_count, img.is_png))
    ico_bytes = _build_ico_bytes(images)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    if out.suffix.lower() == ".png":
        if best.is_png:
            out.write_bytes(best.payload)
            return out
        if _save_ico_as_png_via_gdk(ico_bytes, out):
            return out
        ico_out = out.with_suffix(".ico")
        ico_out.write_bytes(ico_bytes)
        return ico_out

    out.write_bytes(ico_bytes)
    return out
