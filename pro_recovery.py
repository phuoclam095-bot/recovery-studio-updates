import io
import os
import re
import sys
import json
import time
import queue
import hashlib
import string
import struct
import threading
import subprocess
import urllib.request
import ctypes
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass

CONFIG_FILE = "pro_recovery_config.json"
APP_VERSION = "1.0.0"
UPDATE_JSON_URL = "https://raw.githubusercontent.com/phuoclam095-bot/recovery-studio-updates/main/version.json"


# ==============================================================================
# 0. HỆ THỐNG TỰ ĐỘNG CẬP NHẬT TỪ XA (AUTO-UPDATER QUA GITHUB)
# ==============================================================================

def parse_version(v_str: str) -> tuple:
    return tuple(int(x) for x in re.sub(r"[^0-9.]", "", v_str).split(".") if x.isdigit())


def check_for_updates(root_window):
    """Kiểm tra phiên bản mới từ GitHub ở luồng phụ ngay khi khởi động"""
    def _worker():
        try:
            req = urllib.request.Request(UPDATE_JSON_URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            remote_ver = data.get("version", "1.0.0")
            dl_url = data.get("download_url", "")
            notes = data.get("changelog", "")

            if dl_url and parse_version(remote_ver) > parse_version(APP_VERSION):
                root_window.after(0, lambda: _prompt_update(root_window, remote_ver, dl_url, notes))
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _prompt_update(root_window, remote_ver: str, dl_url: str, notes: str):
    msg = (
        f"Đã có phiên bản mới ({remote_ver}) — Phiên bản hiện tại: {APP_VERSION}\n\n"
        f"Nội dung nâng cấp:\n{notes}\n\n"
        f"Bạn có muốn tải và tự động cập nhật ngay bây giờ không?"
    )
    if messagebox.askyesno("Cập Nhật Phần Mềm", msg):
        _download_and_apply_update(root_window, dl_url)


def _download_and_apply_update(root_window, dl_url: str):
    if not getattr(sys, "frozen", False):
        messagebox.showinfo("Thông báo", "Tính năng tự thay thế file chỉ hoạt động trên bản đóng gói .exe!")
        return

    current_exe = sys.executable
    temp_dir = os.environ.get("TEMP", os.path.dirname(current_exe))
    new_exe_path = os.path.join(temp_dir, "recovery_update_new.exe")
    bat_path = os.path.join(temp_dir, "run_recovery_updater.bat")

    prog_win = tk.Toplevel(root_window)
    prog_win.title("Đang tải bản cập nhật...")
    prog_win.geometry("360x110")
    prog_win.resizable(False, False)
    ttk.Label(prog_win, text="Đang tải phiên bản mới từ máy chủ, vui lòng đợi...", padding=10).pack()
    pbar = ttk.Progressbar(prog_win, mode="determinate", length=300)
    pbar.pack(pady=5)

    def _dl_worker():
        try:
            def _reporthook(block_num, block_size, total_size):
                if total_size > 0:
                    pct = min(100, int((block_num * block_size * 100) / total_size))
                    root_window.after(0, lambda: pbar.config(value=pct))

            urllib.request.urlretrieve(dl_url, new_exe_path, reporthook=_reporthook)

            bat_content = f"""@echo off
timeout /t 2 /nobreak > nul
:retry
del /f /q "{current_exe}"
if exist "{current_exe}" (
    timeout /t 1 /nobreak > nul
    goto retry
)
move /y "{new_exe_path}" "{current_exe}"
start "" "{current_exe}"
del "%~f0"
"""
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(bat_content)

            subprocess.Popen(["cmd.exe", "/c", bat_path], creationflags=subprocess.CREATE_NO_WINDOW)
            os._exit(0)
        except Exception as e:
            root_window.after(0, lambda: [
                prog_win.destroy(),
                messagebox.showerror("Lỗi cập nhật", f"Không thể tải bản cập nhật:\n{e}")
            ])

    threading.Thread(target=_dl_worker, daemon=True).start()


# ==============================================================================
# 1. BỘ GIẢI MÃ EXIF & TÌM THUMBNAIL TRONG RAW
# ==============================================================================

def _read_int_array(data: bytes, start: int, endian: str, dtype: int, count: int, val_offset: int):
    if count == 1:
        return [val_offset]
    fmt = "H" if dtype == 3 else "I"
    size = 2 if dtype == 3 else 4
    arr_start = start + val_offset
    arr_end = arr_start + count * size
    if arr_end > len(data) or arr_start < start:
        return []
    return list(struct.unpack(endian + f"{count}{fmt}", data[arr_start:arr_end]))


def format_vn_datetime(raw_exif_dt: str) -> str:
    if not raw_exif_dt or raw_exif_dt == "Không rõ ngày giờ":
        return "Không rõ ngày giờ"
    m = re.search(r"(\d{4})[:\-](\d{2})[:\-](\d{2})\s+(\d{2}):(\d{2})", raw_exif_dt)
    if m:
        yyyy, mm, dd, hh, mi = m.groups()
        return f"{dd}/{mm}/{yyyy} {hh}:{mi}"
    m_date = re.search(r"(\d{4})[:\-](\d{2})[:\-](\d{2})", raw_exif_dt)
    if m_date:
        yyyy, mm, dd = m_date.groups()
        return f"{dd}/{mm}/{yyyy}"
    return raw_exif_dt


def find_embedded_jpeg_preview(raw_slice: bytes) -> tuple[int, int]:
    best_off = -1
    best_len = 0
    pos = 16
    limit = min(len(raw_slice), 4 * 1024 * 1024)

    while pos < limit:
        soi = raw_slice.find(b"\xff\xd8\xff", pos, limit)
        if soi == -1:
            break
        if soi + 3 < limit and raw_slice[soi + 3] in (0xE0, 0xE1, 0xE2, 0xDB, 0xC0, 0xC4, 0xEE):
            eoi = raw_slice.find(b"\xff\xd9", soi + 8192, limit)
            if eoi != -1:
                j_len = (eoi + 2) - soi
                if j_len > best_len:
                    best_off = soi
                    best_len = j_len
                pos = eoi + 2
                continue
        pos = soi + 2

    return best_off, best_len


def extract_tiff_exif_details(data: bytes, start: int, limit_len: int) -> dict:
    info = {
        "ext": None,
        "end_pos": -1,
        "brand": "",
        "model": "",
        "date_taken": "Không rõ ngày giờ",
        "thumb_offset": -1,
        "thumb_length": 0,
    }
    if start + 16 > len(data):
        return info

    magic_4 = data[start : start + 4]
    if magic_4 in (b"\x49\x49\x2a\x00", b"\x49\x49\x52\x4f", b"\x49\x49\x55\x00"):
        endian = "<"
    elif magic_4 == b"\x4d\x4d\x00\x2a":
        endian = ">"
    else:
        return info

    first_ifd = struct.unpack(endian + "I", data[start + 4 : start + 8])[0]
    if first_ifd < 8 or first_ifd > limit_len or start + first_ifd + 2 > len(data):
        return info

    if magic_4 == b"\x49\x49\x52\x4f":
        info["ext"], info["brand"] = "orf", "OLYMPUS"
    elif magic_4 == b"\x49\x49\x55\x00":
        info["ext"], info["brand"] = "rw2", "PANASONIC"
    elif data[start + 8 : start + 10] == b"CR":
        info["ext"], info["brand"] = "cr2", "CANON"

    max_end = first_ifd + 512
    visited = set()
    queue_ifd = [first_ifd]
    best_j_off = -1
    best_j_len = 0

    while queue_ifd:
        ifd_off = queue_ifd.pop(0)
        if ifd_off == 0 or ifd_off in visited or ifd_off > limit_len or start + ifd_off + 2 > len(data):
            continue
        visited.add(ifd_off)

        num_entries = struct.unpack(endian + "H", data[start + ifd_off : start + ifd_off + 2])[0]
        if num_entries == 0 or num_entries > 350:
            break

        entry_base = start + ifd_off + 2
        s_off, s_cnt, t_off, t_cnt = [], [], [], []
        j_off, j_len = 0, 0

        for i in range(num_entries):
            pos = entry_base + i * 12
            if pos + 12 > len(data):
                break
            tag, dtype, count, val_off = struct.unpack(endian + "HHII", data[pos : pos + 12])

            type_sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}
            total_bytes = count * type_sizes.get(dtype, 1)
            end_ptr = val_off + total_bytes if total_bytes > 4 else ifd_off + 2 + num_entries * 12 + 4
            if end_ptr <= limit_len and end_ptr > max_end:
                max_end = end_ptr

            if tag in (271, 272, 306, 36867, 36868) and dtype == 2 and 2 <= count <= 64:
                str_start = start + val_off if total_bytes > 4 else pos + 8
                if str_start + count <= len(data):
                    raw_str = data[str_start : str_start + count].rstrip(b"\x00").decode("ascii", errors="ignore").strip()
                    up = raw_str.upper()
                    if tag in (271, 272):
                        if "SONY" in up or "ILCE" in up or "ILME" in up or "DSC-" in up or "ZV-" in up:
                            info["ext"], info["brand"] = "arw", "SONY"
                        elif "NIKON" in up:
                            info["ext"], info["brand"] = "nef", "NIKON"
                        elif "CANON" in up and not info["ext"]:
                            info["ext"], info["brand"] = "cr2", "CANON"
                        elif "OLYMPUS" in up:
                            info["ext"], info["brand"] = "orf", "OLYMPUS"
                        elif "PANASONIC" in up:
                            info["ext"], info["brand"] = "rw2", "PANASONIC"
                        elif "LEICA" in up:
                            info["ext"], info["brand"] = "rwl", "LEICA"
                        elif "PENTAX" in up:
                            info["ext"], info["brand"] = "pef", "PENTAX"
                        if tag == 272 and raw_str:
                            info["model"] = re.sub(r"[^A-Za-z0-9_-]", "", raw_str)
                    elif tag in (36867, 36868, 306) and len(raw_str) >= 10:
                        if info["date_taken"] == "Không rõ ngày giờ" or tag == 36867:
                            info["date_taken"] = format_vn_datetime(raw_str)

            elif tag == 50706:
                info["ext"] = "dng"
            elif tag in (330, 34665):
                if count == 1 and val_off < limit_len:
                    queue_ifd.append(val_off)
                elif count > 1 and start + val_off + count * 4 <= len(data):
                    subs = struct.unpack(endian + f"{count}I", data[start + val_off : start + val_off + count * 4])
                    queue_ifd.extend([s for s in subs if s < limit_len])
            elif tag == 273:
                s_off = _read_int_array(data, start, endian, dtype, count, val_off)
            elif tag == 279:
                s_cnt = _read_int_array(data, start, endian, dtype, count, val_off)
            elif tag == 324:
                t_off = _read_int_array(data, start, endian, dtype, count, val_off)
            elif tag == 325:
                t_cnt = _read_int_array(data, start, endian, dtype, count, val_off)
            elif tag == 513:
                j_off = val_off
            elif tag == 514:
                j_len = val_off

        for o, c in zip(s_off, s_cnt):
            if o + c <= limit_len and o + c > max_end:
                max_end = o + c
        for o, c in zip(t_off, t_cnt):
            if o + c <= limit_len and o + c > max_end:
                max_end = o + c
        if j_off and j_len and (j_off + j_len <= limit_len):
            if j_off + j_len > max_end:
                max_end = j_off + j_len
            if j_len > best_j_len:
                best_j_off = j_off
                best_j_len = j_len

        next_pos = entry_base + num_entries * 12
        if next_pos + 4 <= len(data):
            nxt = struct.unpack(endian + "I", data[next_pos : next_pos + 4])[0]
            if nxt != 0 and nxt < limit_len:
                queue_ifd.append(nxt)

    info["end_pos"] = start + ((max_end + 511) // 512) * 512
    info["thumb_offset"] = best_j_off
    info["thumb_length"] = best_j_len
    return info


def extract_jpeg_exif_date(jpeg_bytes: bytes) -> tuple[str, str, str]:
    date_str = "Không rõ ngày giờ"
    brand_str = ""
    model_str = "JPEG"
    exif_idx = jpeg_bytes.find(b"Exif\x00\x00", 0, min(len(jpeg_bytes), 65536))
    if exif_idx != -1:
        tiff_start = exif_idx + 6
        meta = extract_tiff_exif_details(jpeg_bytes, tiff_start, min(len(jpeg_bytes) - tiff_start, 65536))
        if meta["date_taken"] != "Không rõ ngày giờ":
            date_str = meta["date_taken"]
        if meta["brand"]:
            brand_str = meta["brand"]
        if meta["model"]:
            model_str = meta["model"]
    return date_str, brand_str, model_str


def extract_mp4_creation_date(mp4_bytes: bytes) -> str:
    mvhd_idx = mp4_bytes.find(b"mvhd", 0, min(len(mp4_bytes), 2 * 1024 * 1024))
    if mvhd_idx != -1 and mvhd_idx + 16 <= len(mp4_bytes):
        version = mp4_bytes[mvhd_idx + 4]
        try:
            if version == 0:
                mac_time = struct.unpack(">I", mp4_bytes[mvhd_idx + 8 : mvhd_idx + 12])[0]
            else:
                mac_time = struct.unpack(">Q", mp4_bytes[mvhd_idx + 8 : mvhd_idx + 16])[0]
            unix_time = mac_time - 2082844800
            if 946684800 < unix_time < 2208988800:
                return time.strftime("%d/%m/%Y %H:%M", time.localtime(unix_time))
        except Exception:
            pass
    return "Không rõ ngày giờ"


# ==============================================================================
# 2. BỘ PHÂN TÍCH ĐA ĐỊNH DẠNG
# ==============================================================================

def parse_file_at(buffer: bytes, pos: int, opts: dict) -> dict | None:
    head4 = buffer[pos : pos + 4]

    # --- A. NHÓM TIFF / RAW ---
    if head4 in (b"\x49\x49\x2a\x00", b"\x4d\x4d\x00\x2a", b"\x49\x49\x52\x4f", b"\x49\x49\x55\x00"):
        if not (opts["raw"] or opts["old_img"]):
            return None

        next_tiff_rel = -1
        s_pos = pos + 1024 * 1024
        s_limit = min(len(buffer), pos + opts["max_photo"])
        while s_pos < s_limit:
            cand = buffer.find(head4, s_pos, s_limit)
            if cand == -1:
                break
            if cand + 8 <= len(buffer):
                endian = ">" if head4 == b"\x4d\x4d\x00\x2a" else "<"
                c_ifd = struct.unpack(endian + "I", buffer[cand + 4 : cand + 8])[0]
                if 8 <= c_ifd <= opts["max_photo"]:
                    next_tiff_rel = cand - pos
                    break
            s_pos = cand + 512

        upper = next_tiff_rel if next_tiff_rel != -1 else min(opts["max_photo"], len(buffer) - pos)
        if upper < 256 * 1024:
            return None

        meta = extract_tiff_exif_details(buffer, pos, upper)
        region = buffer[pos : pos + upper]

        ext = meta["ext"]
        brand = meta["brand"]
        if not ext:
            if any(m in region for m in (b"SONY", b"ILCE-", b"ILME-", b"DSC-", b"ZV-")):
                ext, brand = "arw", "SONY"
            elif b"NIKON" in region:
                ext, brand = "nef", "NIKON"
            elif b"Adobe" in region and b"DNG" in region:
                ext, brand = "dng", "DNG"
            elif b"Canon" in region:
                ext, brand = "cr2", "CANON"
            else:
                ext, brand = "tif", "TIFF"

        if not brand:
            brand = ext.upper()

        model = meta["model"]
        if not model:
            m_search = re.search(rb"(ILCE-[A-Z0-9-]+|ILME-[A-Z0-9-]+|DSC-[A-Z0-9-]+|ZV-[A-Z0-9-]+|NIKON [A-Z0-9_]+|Canon EOS [A-Za-z0-9 ]+)", region)
            if m_search:
                model = re.sub(r"[^A-Za-z0-9_-]", "", m_search.group(1).decode("ascii", errors="ignore"))
            else:
                model = "Camera"

        camera_label = f"{brand}_{model}" if brand.upper() not in model.upper() else model

        if ext == "tif" and not opts["old_img"]:
            return None
        if ext != "tif" and not opts["raw"]:
            return None

        end_pos = meta["end_pos"]
        status = "Tốt (Nguyên vẹn)"
        if not (2 * 1024 * 1024 <= end_pos - pos <= upper):
            if next_tiff_rel != -1 and next_tiff_rel >= 4 * 1024 * 1024:
                end_pos = pos + next_tiff_rel
                status = "Khá (Cắt theo ranh giới)"
            else:
                return None

        t_off, t_len = meta["thumb_offset"], meta["thumb_length"]
        if t_len < 16384:
            emb_off, emb_len = find_embedded_jpeg_preview(buffer[pos : min(end_pos, pos + 4 * 1024 * 1024)])
            if emb_len > t_len:
                t_off, t_len = emb_off, emb_len

        return {
            "ext": ext,
            "end_pos": end_pos,
            "brand": brand,
            "model": camera_label,
            "date_taken": meta["date_taken"],
            "category": "Ảnh RAW" if ext != "tif" else "Ảnh Cổ Điển",
            "status": status,
            "thumb_offset": t_off,
            "thumb_length": t_len,
        }

    # --- B. NHÓM JPEG ---
    if head4[:3] == b"\xff\xd8\xff" and opts["jpg"]:
        if pos + 10 > len(buffer) or buffer[pos + 3] not in (0xE0, 0xE1, 0xE2, 0xE8, 0xDB, 0xC0, 0xC4, 0xEE):
            return None
        search_limit = min(len(buffer), pos + opts["max_photo"])
        cur = pos + 30 * 1024
        while cur < search_limit:
            end_idx = buffer.find(b"\xff\xd9", cur, search_limit)
            if end_idx == -1:
                break
            if buffer[end_idx + 2 : end_idx + 3] in (b"", b"\x00", b"\xff"):
                end_pos = end_idx + 2
                date_str, brand_str, model_str = extract_jpeg_exif_date(buffer[pos : min(end_pos, pos + 65536)])
                cam_label = f"{brand_str}_{model_str}" if (brand_str and brand_str.upper() not in model_str.upper()) else model_str
                return {
                    "ext": "jpg",
                    "end_pos": end_pos,
                    "brand": brand_str or "JPEG",
                    "model": cam_label,
                    "date_taken": date_str,
                    "category": "Ảnh Phổ Thông",
                    "status": "Tốt (Nguyên vẹn)",
                    "thumb_offset": 0,
                    "thumb_length": end_pos - pos,
                }
            cur = end_idx + 2
        return None

    # --- C. NHÓM ISO BASE MEDIA (MP4, MOV, CR3, HEIC, 3GP) ---
    if buffer[pos + 4 : pos + 8] == b"ftyp":
        box_size = struct.unpack(">I", head4)[0]
        if 16 <= box_size <= 128 and pos + box_size <= len(buffer):
            major = buffer[pos + 8 : pos + 12]
            compat = buffer[pos + 16 : pos + box_size]
            if major == b"crx ":
                ext, cat, brand, label = "cr3", "Ảnh RAW", "CANON", "CANON_CR3"
            elif major in (b"heic", b"heix", b"hevc", b"mif1", b"msf1") or b"heic" in compat:
                ext, cat, brand, label = "heic", "Ảnh Hiện Đại", "APPLE", "HEIC_Photo"
            elif major == b"qt  ":
                ext, cat, brand, label = "mov", "Video", "MOV", "MOV_Video"
            elif major[:3] == b"3gp":
                ext, cat, brand, label = "3gp", "Video", "3GP", "3GP_Video"
            elif major in (b"mp41", b"mp42", b"isom", b"iso2", b"avc1", b"M4V ", b"XAVC") or b"mp4" in compat.lower():
                ext, cat, brand, label = "mp4", "Video", "MP4", "MP4_Video"
            else:
                return None

            if (ext in ("mp4", "mov", "3gp") and not opts["video"]) or (ext == "cr3" and not opts["raw"]) or (ext == "heic" and not opts["heic"]):
                return None

            max_sz = opts["max_video"] if ext in ("mp4", "mov", "3gp") else opts["max_photo"]
            valid_boxes = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"meta", b"prvw", b"thmb", b"pdin", b"moof", b"mfra", b"udta"}
            cur = pos
            has_payload = False
            while cur + 8 <= len(buffer):
                b_size = struct.unpack(">I", buffer[cur : cur + 4])[0]
                b_type = buffer[cur + 4 : cur + 8]
                if b_type not in valid_boxes:
                    break
                if b_size == 1:
                    if cur + 16 > len(buffer):
                        return None
                    b_size = struct.unpack(">Q", buffer[cur + 8 : cur + 16])[0]
                elif b_size == 0:
                    break
                if b_size < 8 or (cur + b_size - pos) > max_sz:
                    break
                if b_type in (b"mdat", b"moov", b"meta"):
                    has_payload = True
                cur += b_size

            if has_payload and (cur - pos) >= 32 * 1024 and cur <= len(buffer):
                date_str = extract_mp4_creation_date(buffer[pos:cur]) if ext in ("mp4", "mov", "3gp") else "Không rõ ngày giờ"
                t_off, t_len = (-1, 0)
                if ext == "cr3":
                    t_off, t_len = find_embedded_jpeg_preview(buffer[pos : min(cur, pos + 4 * 1024 * 1024)])
                elif ext == "heic":
                    t_off, t_len = 0, cur - pos

                return {
                    "ext": ext,
                    "end_pos": cur,
                    "brand": brand,
                    "model": label,
                    "date_taken": date_str,
                    "category": cat,
                    "status": "Tốt (Nguyên vẹn)",
                    "thumb_offset": t_off,
                    "thumb_length": t_len,
                }
        return None

    # --- D. PNG ---
    if head4 == b"\x89\x50\x4e\x47" and buffer[pos + 4 : pos + 8] == b"\x0d\x0a\x1a\x0a" and opts["png_webp"]:
        end_idx = buffer.find(b"\x49\x45\x4e\x44\xae\x42\x60\x82", pos + 16, min(len(buffer), pos + opts["max_photo"]))
        if end_idx != -1:
            end_pos = end_idx + 8
            return {
                "ext": "png",
                "end_pos": end_pos,
                "brand": "PNG",
                "model": "PNG_Image",
                "date_taken": "Không rõ ngày giờ",
                "category": "Ảnh Đồ Họa",
                "status": "Tốt (Nguyên vẹn)",
                "thumb_offset": 0,
                "thumb_length": end_pos - pos,
            }
        return None

    # --- E. RIFF (WEBP, AVI, WAV) ---
    if head4 == b"RIFF" and pos + 12 <= len(buffer):
        riff_sz = struct.unpack("<I", buffer[pos + 4 : pos + 8])[0] + 8
        fourcc = buffer[pos + 8 : pos + 12]
        if fourcc == b"WEBP" and opts["png_webp"] and 4096 <= riff_sz <= opts["max_photo"] and pos + riff_sz <= len(buffer):
            return {
                "ext": "webp",
                "end_pos": pos + riff_sz,
                "brand": "WEBP",
                "model": "WEBP_Image",
                "date_taken": "Không rõ ngày giờ",
                "category": "Ảnh Đồ Họa",
                "status": "Tốt (Nguyên vẹn)",
                "thumb_offset": 0,
                "thumb_length": riff_sz,
            }
        if fourcc == b"AVI " and opts["video"] and 32768 <= riff_sz <= opts["max_video"] and pos + riff_sz <= len(buffer):
            return {
                "ext": "avi",
                "end_pos": pos + riff_sz,
                "brand": "AVI",
                "model": "AVI_Video",
                "date_taken": "Không rõ ngày giờ",
                "category": "Video",
                "status": "Tốt (Nguyên vẹn)",
                "thumb_offset": -1,
                "thumb_length": 0,
            }
        if fourcc == b"WAVE" and opts["pro_files"] and 16384 <= riff_sz <= opts["max_video"] and pos + riff_sz <= len(buffer):
            return {
                "ext": "wav",
                "end_pos": pos + riff_sz,
                "brand": "WAV",
                "model": "WAV_Audio",
                "date_taken": "Không rõ ngày giờ",
                "category": "Đồ Họa & Khác",
                "status": "Tốt (Nguyên vẹn)",
                "thumb_offset": -1,
                "thumb_length": 0,
            }
        return None

    # --- F. FUJIFILM RAF ---
    if head4 == b"FUJI" and buffer[pos : pos + 15] == b"FUJIFILMCCD-RAW" and opts["raw"] and pos + 112 <= len(buffer):
        cfa_off, cfa_len = struct.unpack(">II", buffer[pos + 100 : pos + 108])
        total = ((cfa_off + cfa_len + 511) // 512) * 512
        if 1024 * 1024 <= total <= opts["max_photo"] and pos + total <= len(buffer):
            t_off, t_len = find_embedded_jpeg_preview(buffer[pos : min(pos + total, pos + 3 * 1024 * 1024)])
            return {
                "ext": "raf",
                "end_pos": pos + total,
                "brand": "FUJIFILM",
                "model": "FUJIFILM_RAF",
                "date_taken": "Không rõ ngày giờ",
                "category": "Ảnh RAW",
                "status": "Tốt (Nguyên vẹn)",
                "thumb_offset": t_off,
                "thumb_length": t_len,
            }
        return None

    # --- G. ĐỒ HỌA NÂNG CAO & TÀI LIỆU (PSD, PDF, FLAC) ---
    if opts["pro_files"]:
        if head4 == b"8BPS" and buffer[pos + 4 : pos + 6] in (b"\x00\x01", b"\x00\x02"):
            search_limit = min(len(buffer), pos + opts["max_photo"])
            nxt = buffer.find(b"8BPS", pos + 10240, search_limit)
            if nxt != -1:
                t_off, t_len = find_embedded_jpeg_preview(buffer[pos : min(nxt, pos + 2 * 1024 * 1024)])
                return {
                    "ext": "psd",
                    "end_pos": nxt,
                    "brand": "ADOBE",
                    "model": "Photoshop_PSD",
                    "date_taken": "Không rõ ngày giờ",
                    "category": "Đồ Họa & Khác",
                    "status": "Khá (Cắt theo ranh giới)",
                    "thumb_offset": t_off,
                    "thumb_length": t_len,
                }
        elif head4 == b"%PDF":
            eof = buffer.find(b"%%EOF", pos + 1024, min(len(buffer), pos + opts["max_photo"]))
            if eof != -1:
                return {
                    "ext": "pdf",
                    "end_pos": eof + 5,
                    "brand": "PDF",
                    "model": "PDF_Document",
                    "date_taken": "Không rõ ngày giờ",
                    "category": "Đồ Họa & Khác",
                    "status": "Tốt (Nguyên vẹn)",
                    "thumb_offset": -1,
                    "thumb_length": 0,
                }
        elif head4 == b"fLaC":
            nxt = buffer.find(b"fLaC", pos + 32768, min(len(buffer), pos + opts["max_photo"]))
            if nxt != -1:
                return {
                    "ext": "flac",
                    "end_pos": nxt,
                    "brand": "FLAC",
                    "model": "FLAC_Audio",
                    "date_taken": "Không rõ ngày giờ",
                    "category": "Đồ Họa & Khác",
                    "status": "Khá (Cắt theo ranh giới)",
                    "thumb_offset": -1,
                    "thumb_length": 0,
                }

    # --- H. ẢNH CỔ ĐIỂN (GIF, BMP) ---
    if opts["old_img"]:
        if head4 == b"GIF8" and buffer[pos + 4 : pos + 6] in (b"7a", b"9a"):
            search_limit = min(len(buffer), pos + opts["max_photo"])
            cur = pos + 10 * 1024
            while cur < search_limit:
                idx = buffer.find(b"\x00\x3b", cur, search_limit)
                if idx == -1:
                    break
                if buffer[idx + 2 : idx + 3] in (b"", b"\x00"):
                    end_pos = idx + 2
                    return {
                        "ext": "gif",
                        "end_pos": end_pos,
                        "brand": "GIF",
                        "model": "GIF_Image",
                        "date_taken": "Không rõ ngày giờ",
                        "category": "Ảnh Cổ Điển",
                        "status": "Tốt (Nguyên vẹn)",
                        "thumb_offset": 0,
                        "thumb_length": end_pos - pos,
                    }
                cur = idx + 2
        elif head4[:2] == b"BM" and pos + 18 <= len(buffer):
            f_sz = struct.unpack("<I", buffer[pos + 2 : pos + 6])[0]
            res = struct.unpack("<I", buffer[pos + 6 : pos + 10])[0]
            dib = struct.unpack("<I", buffer[pos + 14 : pos + 18])[0]
            if res == 0 and dib in (40, 52, 56, 108, 124) and 10240 <= f_sz <= opts["max_photo"] and pos + f_sz <= len(buffer):
                return {
                    "ext": "bmp",
                    "end_pos": pos + f_sz,
                    "brand": "BMP",
                    "model": "BMP_Image",
                    "date_taken": "Không rõ ngày giờ",
                    "category": "Ảnh Cổ Điển",
                    "status": "Tốt (Nguyên vẹn)",
                    "thumb_offset": 0,
                    "thumb_length": f_sz,
                }

    return None


def get_available_drives():
    """Chỉ lấy thẻ nhớ / ổ đĩa rời & phân vùng phụ (LOCK hoàn toàn ổ C: hệ thống)"""
    drives = []
    if os.name == "nt":
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for letter in string.ascii_uppercase:
            if bitmask & 1:
                if letter != "C":
                    drive_root = f"{letter}:\\"
                    drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive_root)
                    if drive_type in (2, 3):
                        try:
                            total_bytes = ctypes.c_ulonglong(0)
                            ctypes.windll.kernel32.GetDiskFreeSpaceExW(
                                ctypes.c_wchar_p(drive_root), None, ctypes.pointer(total_bytes), None
                            )
                            gb = total_bytes.value / (1024**3)
                            vol_name = ctypes.create_unicode_buffer(1024)
                            ctypes.windll.kernel32.GetVolumeInformationW(
                                ctypes.c_wchar_p(drive_root), vol_name, 1024, None, None, None, None, 0
                            )
                            my_pc_name = f"{vol_name.value} ({letter}:)" if vol_name.value else f"Local Disk ({letter}:)"
                            kind = "Thẻ nhớ / USB" if drive_type == 2 else "Ổ cứng rời"
                            drives.append(f"{my_pc_name} — {gb:.1f} GB [{kind}]  |  \\\\.\\{letter}:")
                        except Exception:
                            drives.append(f"Ổ đĩa ({letter}:)  |  \\\\.\\{letter}:")
            bitmask >>= 1

        for i in range(1, 10):
            phys = f"\\\\.\\PhysicalDrive{i}"
            try:
                with open(phys, "rb") as f:
                    f.read(512)
                drives.append(f"Đọc sâu toàn bộ thẻ nhớ (Disk {i})  |  {phys}")
            except Exception:
                pass
    return drives


# ==============================================================================
# 3. GIAO DIỆN ĐA LUỒNG & TẠM DỪNG/QUÉT TIẾP — LÂM NAM PHƯỚC
# ==============================================================================

class ProMediaRecoveryStudio:
    def __init__(self, root):
        self.root = root
        self.root.title(f"Pro Media Recovery Studio v{APP_VERSION} — Lâm Nam Phước")
        self.root.geometry("1340x830")

        self.scan_state = "idle"
        self.resume_offset = 0
        self.total_read_bytes = 0
        self.elapsed_before_pause = 0.0

        self.found_records = []
        self.seen_md5 = set()
        self.active_drive_path = ""
        self.current_preview_img = None
        self.current_selected_rec = None
        self.thumb_cache = {}
        self.grid_images = []
        self._last_grid_cols = 0
        self._rendered_grid_ids = []
        self._resize_job = None
        self._search_job = None
        self._last_ui_update = 0.0

        cpu_workers = max(2, min(8, (os.cpu_count() or 4)))
        self.cpu_pool = ThreadPoolExecutor(max_workers=cpu_workers)

        self.config = self.load_config()
        self.build_ui()
        check_for_updates(self.root)

    def load_config(self):
        cfg = {
            "output_dir": "",
            "mode": "preview",
            "skip_gb": "0.0",
            "stop_gb": "0.0",
            "min_kb": "100",
            "max_photo_mb": "120",
            "max_video_mb": "1024",
            "thumb_width": 220,
            "rename_by_date": True,
            "sort_by_ext": True,
            "skip_exact_dup": False,
            "fmt_raw": True,
            "fmt_jpg": True,
            "fmt_png_webp": True,
            "fmt_heic": True,
            "fmt_old_img": True,
            "fmt_video": True,
            "fmt_pro": True,
        }
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    cfg.update(json.load(f))
            except Exception:
                pass
        return cfg

    def save_config(self):
        cfg = {
            "output_dir": self.out_entry.get().strip(),
            "mode": self.var_mode.get(),
            "skip_gb": self.skip_entry.get().strip(),
            "stop_gb": self.stop_entry.get().strip(),
            "min_kb": self.min_kb_entry.get().strip(),
            "max_photo_mb": self.max_photo_entry.get().strip(),
            "max_video_mb": self.max_video_entry.get().strip(),
            "thumb_width": int(self.thumb_size_var.get()),
            "rename_by_date": self.var_rename_date.get(),
            "sort_by_ext": self.var_sort_ext.get(),
            "skip_exact_dup": self.var_skip_dup.get(),
            "fmt_raw": self.var_raw.get(),
            "fmt_jpg": self.var_jpg.get(),
            "fmt_png_webp": self.var_png_webp.get(),
            "fmt_heic": self.var_heic.get(),
            "fmt_old_img": self.var_old_img.get(),
            "fmt_video": self.var_video.get(),
            "fmt_pro": self.var_pro.get(),
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    def build_ui(self):
        top_panel = ttk.LabelFrame(self.root, text="Cấu hình Thiết Bị, Định Dạng & Chế Độ Khôi Phục", padding="8")
        top_panel.pack(fill=tk.X, padx=10, pady=(8, 4))

        # Hàng 1
        r1 = ttk.Frame(top_panel)
        r1.pack(fill=tk.X, pady=2)

        ttk.Label(r1, text="1. Thẻ nhớ / Ổ đĩa (Đã khóa ổ C:):", font=("Arial", 9, "bold")).pack(side=tk.LEFT)
        self.drive_combo = ttk.Combobox(r1, state="readonly", width=44)
        self.drive_combo.pack(side=tk.LEFT, padx=(5, 4))
        ttk.Button(r1, text="Làm mới", command=self.refresh_drives).pack(side=tk.LEFT, padx=(0, 15))
        self.refresh_drives()

        ttk.Label(r1, text="2. Chế độ:", font=("Arial", 9, "bold")).pack(side=tk.LEFT)
        self.var_mode = tk.StringVar(value=self.config["mode"])
        ttk.Radiobutton(
            r1, text="Lựa chọn 1: Quét lập bảng & Xem trước Thumbnail rồi mới lưu",
            variable=self.var_mode, value="preview", command=self.on_mode_change
        ).pack(side=tk.LEFT, padx=(6, 12))
        ttk.Radiobutton(
            r1, text="Lựa chọn 2: Lưu tự động ngay khi quét",
            variable=self.var_mode, value="autodump", command=self.on_mode_change
        ).pack(side=tk.LEFT)

        # Hàng 2
        r2 = ttk.Frame(top_panel)
        r2.pack(fill=tk.X, pady=4)

        ttk.Label(r2, text="Thư mục lưu file:", font=("Arial", 9, "bold")).pack(side=tk.LEFT)
        self.out_entry = ttk.Entry(r2, width=32)
        self.out_entry.insert(0, self.config["output_dir"])
        self.out_entry.pack(side=tk.LEFT, padx=(5, 4))
        ttk.Button(r2, text="Chọn...", command=self.pick_folder).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(r2, text="Bỏ qua (Skip GB):").pack(side=tk.LEFT)
        self.skip_entry = ttk.Entry(r2, width=6)
        self.skip_entry.insert(0, self.config["skip_gb"])
        self.skip_entry.pack(side=tk.LEFT, padx=(3, 10))

        ttk.Label(r2, text="Dừng ở GB (0=Hết):").pack(side=tk.LEFT)
        self.stop_entry = ttk.Entry(r2, width=6)
        self.stop_entry.insert(0, self.config["stop_gb"])
        self.stop_entry.pack(side=tk.LEFT, padx=(3, 10))

        ttk.Label(r2, text="Lọc rác < (KB):").pack(side=tk.LEFT)
        self.min_kb_entry = ttk.Entry(r2, width=6)
        self.min_kb_entry.insert(0, self.config["min_kb"])
        self.min_kb_entry.pack(side=tk.LEFT, padx=(3, 10))

        ttk.Label(r2, text="Max Ảnh/Video (MB):").pack(side=tk.LEFT)
        self.max_photo_entry = ttk.Entry(r2, width=5)
        self.max_photo_entry.insert(0, self.config["max_photo_mb"])
        self.max_photo_entry.pack(side=tk.LEFT, padx=(3, 2))
        ttk.Label(r2, text="/").pack(side=tk.LEFT)
        self.max_video_entry = ttk.Entry(r2, width=6)
        self.max_video_entry.insert(0, self.config["max_video_mb"])
        self.max_video_entry.pack(side=tk.LEFT, padx=(2, 0))

        # Hàng 3
        r3 = ttk.Frame(top_panel)
        r3.pack(fill=tk.X, pady=2)

        self.var_raw = tk.BooleanVar(value=self.config["fmt_raw"])
        self.var_jpg = tk.BooleanVar(value=self.config["fmt_jpg"])
        self.var_png_webp = tk.BooleanVar(value=self.config["fmt_png_webp"])
        self.var_heic = tk.BooleanVar(value=self.config["fmt_heic"])
        self.var_old_img = tk.BooleanVar(value=self.config["fmt_old_img"])
        self.var_video = tk.BooleanVar(value=self.config["fmt_video"])
        self.var_pro = tk.BooleanVar(value=self.config["fmt_pro"])
        self.var_rename_date = tk.BooleanVar(value=self.config["rename_by_date"])
        self.var_sort_ext = tk.BooleanVar(value=self.config["sort_by_ext"])
        self.var_skip_dup = tk.BooleanVar(value=self.config["skip_exact_dup"])

        ttk.Checkbutton(r3, text="RAW (ARW,NEF,CR2/3,RAF,DNG,ORF,RW2)", variable=self.var_raw).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="JPG", variable=self.var_jpg).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="PNG/WEBP", variable=self.var_png_webp).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="HEIC", variable=self.var_heic).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="Ảnh cũ (BMP,GIF,TIF)", variable=self.var_old_img).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="Video (MP4,MOV,AVI,3GP)", variable=self.var_video).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(r3, text="Nâng cao (PSD,PDF,WAV,FLAC)", variable=self.var_pro).pack(side=tk.LEFT)

        # Hàng 4: Các nút điều khiển Tạm dừng / Quét tiếp / Kết thúc
        r4 = ttk.Frame(top_panel)
        r4.pack(fill=tk.X, pady=(6, 2))

        self.start_btn = ttk.Button(r4, text="▶ Bắt Đầu Quét", command=self.on_start_or_resume)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.pause_btn = ttk.Button(r4, text="⏸ Tạm Dừng", command=self.on_pause, state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.stop_btn = ttk.Button(r4, text="⏹ Kết Thúc", command=self.on_stop_reset, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.recover_sel_btn = ttk.Button(r4, text="💾 Khôi Phục Đã Chọn (0)", command=self.recover_selected)
        self.recover_sel_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.recover_all_btn = ttk.Button(r4, text="💾 Khôi Phục Tất Cả", command=self.recover_all)
        self.recover_all_btn.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(r4, text="Lưu phiên", command=self.save_session).pack(side=tk.LEFT, padx=(0, 3))
        ttk.Button(r4, text="Mở phiên", command=self.load_session).pack(side=tk.LEFT, padx=(0, 8))

        ttk.Checkbutton(r4, text="Tên kèm Ngày Giờ", variable=self.var_rename_date).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(r4, text="Chia thư mục đuôi", variable=self.var_sort_ext).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(r4, text="Bỏ qua trùng 100% (MD5)", variable=self.var_skip_dup).pack(side=tk.LEFT)

        self.lbl_realtime = ttk.Label(
            r4, text="Sẵn sàng | 0.00 GB | 0.0 MB/s | 0 tệp",
            font=("Consolas", 9, "bold"), foreground="#0052cc"
        )
        self.lbl_realtime.pack(side=tk.RIGHT)

        # --- KHU VỰC LÀM VIỆC 3 CỘT ---
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=(2, 8))

        # CỘT 1: CÂY THƯ MỤC PHÂN LOẠI
        left_frame = ttk.LabelFrame(paned, text="Mục phân loại", padding="5")
        paned.add(left_frame, weight=1)

        self.cat_tree = ttk.Treeview(left_frame, show="tree")
        self.cat_tree.pack(fill=tk.BOTH, expand=True)
        self.cat_tree.bind("<<TreeviewSelect>>", self.on_category_select)
        self.init_category_tree()

        # CỘT 2: BẢNG CHI TIẾT & LƯỚI THUMBNAIL CO GIÃN
        center_frame = ttk.Frame(paned)
        paned.add(center_frame, weight=5)

        filter_bar = ttk.Frame(center_frame)
        filter_bar.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(filter_bar, text="Tìm kiếm (Hãng SONY/NIKON, Tên máy, Ngày VD: 25/11):").pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", self.on_search_typed)
        ttk.Entry(filter_bar, textvariable=self.search_var, width=22).pack(side=tk.LEFT, padx=4)
        ttk.Button(filter_bar, text="Xóa lọc", command=lambda: self.search_var.set("")).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(filter_bar, text="Cỡ ảnh:").pack(side=tk.LEFT)
        self.thumb_size_var = tk.IntVar(value=self.config.get("thumb_width", 220))
        self.thumb_slider = ttk.Scale(
            filter_bar, from_=150, to=360, orient=tk.HORIZONTAL, length=95,
            variable=self.thumb_size_var, command=self.on_thumb_size_change
        )
        self.thumb_slider.pack(side=tk.LEFT, padx=3)
        self.lbl_thumb_px = ttk.Label(filter_bar, text=f"{self.thumb_size_var.get()}px", width=5)
        self.lbl_thumb_px.pack(side=tk.LEFT)

        ttk.Button(filter_bar, text="Chọn tất cả đang hiện", command=self.select_all_visible).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(filter_bar, text="Bỏ chọn", command=self.deselect_all).pack(side=tk.RIGHT)

        self.view_tabs = ttk.Notebook(center_frame)
        self.view_tabs.pack(fill=tk.BOTH, expand=True)
        self.view_tabs.bind("<<NotebookTabChanged>>", lambda *_: self.render_thumbnail_grid(force=True))

        # Tab 1: Bảng Chi Tiết
        tab_list = ttk.Frame(self.view_tabs)
        self.view_tabs.add(tab_list, text="📋 Bảng Chi Tiết (Hãng máy, Ngày giờ chụp & Vị trí)")

        cols = ("chk", "name", "brand", "ext", "size", "date", "offset", "status")
        self.file_tree = ttk.Treeview(tab_list, columns=cols, show="headings", selectmode="browse")
        self.file_tree.heading("chk", text="Chọn")
        self.file_tree.heading("name", text="Tên tệp dự kiến")
        self.file_tree.heading("brand", text="Hãng / Máy")
        self.file_tree.heading("ext", text="Đuôi")
        self.file_tree.heading("size", text="Dung lượng")
        self.file_tree.heading("date", text="Ngày/Tháng/Năm Giờ:Phút")
        self.file_tree.heading("offset", text="Vị trí (GB)")
        self.file_tree.heading("status", text="Tình trạng")

        self.file_tree.column("chk", width=45, anchor=tk.CENTER)
        self.file_tree.column("name", width=215)
        self.file_tree.column("brand", width=115, anchor=tk.CENTER)
        self.file_tree.column("ext", width=50, anchor=tk.CENTER)
        self.file_tree.column("size", width=80, anchor=tk.E)
        self.file_tree.column("date", width=150, anchor=tk.CENTER)
        self.file_tree.column("offset", width=75, anchor=tk.E)
        self.file_tree.column("status", width=120)

        sb_y = ttk.Scrollbar(tab_list, orient=tk.VERTICAL, command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=sb_y.set)
        self.file_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_y.pack(side=tk.RIGHT, fill=tk.Y)

        self.file_tree.bind("<<TreeviewSelect>>", self.on_row_select)
        self.file_tree.bind("<Double-1>", self.on_row_double_click)

        # Tab 2: Lưới Xem Trước Thumbnail
        tab_grid = ttk.Frame(self.view_tabs)
        self.view_tabs.add(tab_grid, text="🖼️ Lưới Xem Trước Thumbnail")

        self.grid_canvas = tk.Canvas(tab_grid, bg="#f0f2f5", highlightthickness=0)
        grid_sb = ttk.Scrollbar(tab_grid, orient=tk.VERTICAL, command=self.grid_canvas.yview)
        self.grid_inner = ttk.Frame(self.grid_canvas)

        self.grid_inner.bind("<Configure>", lambda e: self.grid_canvas.configure(scrollregion=self.grid_canvas.bbox("all")))
        self.grid_window_id = self.grid_canvas.create_window((0, 0), window=self.grid_inner, anchor="nw")
        self.grid_canvas.configure(yscrollcommand=grid_sb.set)

        self.grid_canvas.bind("<Configure>", self.on_grid_canvas_resize)
        self.grid_canvas.bind("<Enter>", lambda _: self.grid_canvas.bind_all("<MouseWheel>", self._on_mousewheel))
        self.grid_canvas.bind("<Leave>", lambda _: self.grid_canvas.unbind_all("<MouseWheel>"))

        self.grid_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        grid_sb.pack(side=tk.RIGHT, fill=tk.Y)

        # CỘT 3: KHUNG XEM TRƯỚC LỚN & THÔNG SỐ EXIF
        right_frame = ttk.LabelFrame(paned, text="Xem Trước Ảnh & Thông Số EXIF (Nhấp đúp để phóng to)", padding="8")
        paned.add(right_frame, weight=3)

        self.preview_canvas = tk.Label(
            right_frame, text="Chọn một tệp để xem trước ảnh",
            bg="#e9ecef", fg="#495057", relief=tk.SUNKEN, cursor="hand2"
        )
        self.preview_canvas.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.preview_canvas.bind("<Configure>", self.on_preview_box_resize)
        self.preview_canvas.bind("<Double-1>", self.open_fullscreen_preview)

        self.meta_text = tk.Text(right_frame, height=11, state=tk.DISABLED, bg="#f8f9fa", fg="#212529", font=("Consolas", 9))
        self.meta_text.pack(fill=tk.X)

        self.on_mode_change()

    def _on_mousewheel(self, event):
        self.grid_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def on_search_typed(self, *_):
        if self._search_job:
            self.root.after_cancel(self._search_job)
        self._search_job = self.root.after(200, self.refresh_views)

    def on_thumb_size_change(self, _val):
        px = int(self.thumb_size_var.get())
        self.lbl_thumb_px.config(text=f"{px}px")
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(180, lambda: self.render_thumbnail_grid(force=True))

    def on_grid_canvas_resize(self, event):
        self.grid_canvas.itemconfig(self.grid_window_id, width=event.width)
        card_w = int(self.thumb_size_var.get()) + 24
        new_cols = max(1, event.width // card_w)
        if new_cols != self._last_grid_cols:
            if self._resize_job:
                self.root.after_cancel(self._resize_job)
            self._resize_job = self.root.after(150, lambda: self.render_thumbnail_grid(force=True))

    def on_preview_box_resize(self, _event):
        if self.current_selected_rec:
            if hasattr(self, "_prev_job") and self._prev_job:
                self.root.after_cancel(self._prev_job)
            self._prev_job = self.root.after(180, lambda: self.update_preview_image_only(self.current_selected_rec))

    def open_fullscreen_preview(self, _event=None):
        if not self.current_selected_rec or not HAS_PIL:
            return
        tk_img = self.load_preview_pil_image(self.current_selected_rec, max_dim=(1100, 750))
        if not tk_img:
            return
        win = tk.Toplevel(self.root)
        win.title(f"Xem Ảnh Lớn — {self.current_selected_rec['name']} ({self.current_selected_rec['date']})")
        win.configure(bg="#111111")
        lbl = tk.Label(win, image=tk_img, bg="#111111")
        lbl.image = tk_img
        lbl.pack(padx=10, pady=10)

    def clear_inspector(self):
        self.current_selected_rec = None
        self.current_preview_img = None
        self.preview_canvas.config(image="", text="Chọn một tệp để xem trước ảnh")
        self.meta_text.config(state=tk.NORMAL)
        self.meta_text.delete("1.0", tk.END)
        self.meta_text.config(state=tk.DISABLED)

    def reset_workspace_data(self):
        self.found_records.clear()
        self.seen_md5.clear()
        self.thumb_cache.clear()
        self.grid_images.clear()
        self._rendered_grid_ids.clear()
        self.file_tree.delete(*self.file_tree.get_children())
        self.init_category_tree()
        self.update_selected_counter()
        self.clear_inspector()
        for widget in self.grid_inner.winfo_children():
            widget.destroy()

    def init_category_tree(self):
        self.cat_tree.delete(*self.cat_tree.get_children())
        self.cat_tree.insert("", "end", iid="ALL", text="📂 Tất cả tệp tìm thấy (0)", open=True)
        self.cat_tree.insert("ALL", "end", iid="CAT_RAW", text="📷 Ảnh RAW (0)", open=True)
        self.cat_tree.insert("ALL", "end", iid="CAT_IMG", text="🖼️ Ảnh Phổ Thông & Hiện Đại (0)", open=True)
        self.cat_tree.insert("ALL", "end", iid="CAT_VID", text="🎬 Video (0)", open=True)
        self.cat_tree.insert("ALL", "end", iid="CAT_PRO", text="🎨 Đồ Họa & Khác (0)", open=True)
        self.cat_tree.insert("ALL", "end", iid="CAT_DATE", text="📅 Theo ngày chụp (0)", open=True)
        self.cat_tree.selection_set("ALL")

    def on_mode_change(self):
        if self.var_mode.get() == "autodump":
            self.recover_sel_btn.config(state=tk.DISABLED)
        else:
            self.recover_sel_btn.config(state=tk.NORMAL)

    def refresh_drives(self):
        drives = get_available_drives()
        self.drive_combo["values"] = drives
        if drives:
            self.drive_combo.current(0)

    def pick_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.out_entry.delete(0, tk.END)
            self.out_entry.insert(0, folder)

    # ==========================================================================
    # LƯU / MỞ PHIÊN QUÉT (.JSON)
    # ==========================================================================

    def save_session(self):
        if not self.found_records:
            messagebox.showinfo("Trống", "Chưa có dữ liệu quét nào để lưu phiên!")
            return
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("Phiên quét phục hồi", "*.json")])
        if not path:
            return
        export_list = [{k: v for k, v in r.items() if k != "thumb_bytes"} for r in self.found_records]
        with open(path, "w", encoding="utf-8") as f:
            json.dump({
                "drive": self.active_drive_path,
                "resume_offset": self.resume_offset,
                "records": export_list
            }, f, ensure_ascii=False, indent=2)
        messagebox.showinfo("Đã lưu phiên", f"Đã lưu {len(export_list)} chỉ mục tệp thành công!")

    def load_session(self):
        path = filedialog.askopenfilename(filetypes=[("Phiên quét phục hồi", "*.json")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            self.reset_workspace_data()
            self.found_records = payload.get("records", [])
            if payload.get("drive"):
                self.active_drive_path = payload["drive"]
            self.resume_offset = payload.get("resume_offset", 0)
            for r in self.found_records:
                self.append_record_to_ui(r, batch_mode=True)
            self.refresh_views()
            messagebox.showinfo("Đã nạp phiên", f"Đã khôi phục danh sách {len(self.found_records)} tệp!")
        except Exception as e:
            messagebox.showerror("Lỗi mở phiên", str(e))

    # ==========================================================================
    # ĐIỀU KHIỂN TẠM DỪNG (PAUSE) / QUÉT TIẾP (RESUME) / KẾT THÚC (STOP)
    # ==========================================================================

    def on_start_or_resume(self):
        selected = self.drive_combo.get()
        if not selected:
            messagebox.showwarning("Thiếu thông tin", "Vui lòng chọn thẻ nhớ hoặc ổ đĩa!")
            return

        drive_path = selected.split("|")[-1].strip()
        if "C:" in drive_path.upper() or "PHYSICALDRIVE0" in drive_path.upper():
            messagebox.showerror("Đã khóa ổ C:", "Ổ hệ thống C: đã bị khóa để bảo vệ dữ liệu Windows!")
            return

        out_dir = self.out_entry.get().strip()
        if self.var_mode.get() == "autodump" and not out_dir:
            messagebox.showwarning("Thiếu thư mục", "Chế độ Lưu tự động yêu cầu chọn trước Thư mục lưu file!")
            return

        try:
            skip_gb = max(0.0, float(self.skip_entry.get().strip()))
            stop_gb = max(0.0, float(self.stop_entry.get().strip()))
            min_bytes = max(1, int(float(self.min_kb_entry.get().strip()) * 1024))
            max_photo = max(1, int(float(self.max_photo_entry.get().strip()) * 1024 * 1024))
            max_video = max(1, int(float(self.max_video_entry.get().strip()) * 1024 * 1024))
        except ValueError:
            messagebox.showerror("Sai thông số", "Vui lòng nhập đúng định dạng số!")
            return

        self.save_config()
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        is_resuming = (self.scan_state == "paused" and self.active_drive_path == drive_path and self.resume_offset > 0)
        if not is_resuming:
            self.reset_workspace_data()
            self.active_drive_path = drive_path
            self.resume_offset = ((int(skip_gb * (1024**3)) + 511) // 512) * 512
            self.total_read_bytes = 0
            self.elapsed_before_pause = 0.0

        opts = {
            "drive_path": self.active_drive_path,
            "out_dir": out_dir,
            "mode": self.var_mode.get(),
            "start_offset": self.resume_offset,
            "stop_gb": stop_gb,
            "min_bytes": min_bytes,
            "max_photo": max_photo,
            "max_video": max_video,
            "step": 512,
            "rename_date": self.var_rename_date.get(),
            "sort_ext": self.var_sort_ext.get(),
            "skip_dup": self.var_skip_dup.get(),
            "raw": self.var_raw.get(),
            "jpg": self.var_jpg.get(),
            "png_webp": self.var_png_webp.get(),
            "heic": self.var_heic.get(),
            "old_img": self.var_old_img.get(),
            "video": self.var_video.get(),
            "pro_files": self.var_pro.get(),
        }

        self.scan_state = "running"
        self.start_btn.config(state=tk.DISABLED, text="▶ Đang Quét...")
        self.pause_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.NORMAL)
        self.drive_combo.config(state=tk.DISABLED)

        threading.Thread(target=self.multi_threaded_scan_pipeline, args=(opts,), daemon=True).start()

    def on_pause(self):
        if self.scan_state == "running":
            self.scan_state = "paused"
            self.pause_btn.config(state=tk.DISABLED)
            self.lbl_realtime.config(text=f"⏸ Đã tạm dừng tại {self.resume_offset / (1024**3):.2f} GB — Bấm 'Quét Tiếp' để chạy tiếp")

    def on_stop_reset(self):
        was_running_or_paused = self.scan_state in ("running", "paused")
        self.scan_state = "idle"
        self.resume_offset = 0
        self.start_btn.config(state=tk.NORMAL, text="▶ Bắt Đầu Quét")
        self.pause_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.DISABLED)
        self.drive_combo.config(state="readonly")
        if was_running_or_paused:
            self.lbl_realtime.config(text=f"Đã kết thúc | Tổng tìm thấy: {len(self.found_records)} tệp")

    # ==========================================================================
    # KIẾN TRÚC PIPELINE ĐA LUỒNG
    # ==============================================================================

    def multi_threaded_scan_pipeline(self, opts):
        start_offset = opts["start_offset"]
        stop_offset = int(opts["stop_gb"] * (1024**3)) if opts["stop_gb"] > 0 else 0
        max_window = opts["max_video"] if (opts["video"] or opts["pro_files"]) else opts["max_photo"]

        read_chunk_size = 64 * 1024 * 1024
        data_queue = queue.Queue(maxsize=3)
        reader_done = threading.Event()
        reader_error = []
        session_start_time = time.time()

        def disk_reader_thread():
            pos_on_disk = start_offset
            try:
                with open(opts["drive_path"], "rb") as disk:
                    if pos_on_disk > 0:
                        disk.seek(pos_on_disk)

                    while self.scan_state == "running":
                        if stop_offset > 0 and pos_on_disk >= stop_offset:
                            break

                        raw_chunk = disk.read(read_chunk_size)
                        if not raw_chunk:
                            break

                        self.total_read_bytes += len(raw_chunk)
                        while self.scan_state == "running":
                            try:
                                data_queue.put((pos_on_disk, raw_chunk), timeout=0.2)
                                break
                            except queue.Full:
                                continue

                        pos_on_disk += len(raw_chunk)
            except PermissionError:
                reader_error.append("Vui lòng chạy phần mềm bằng quyền Administrator!")
            except Exception as e:
                reader_error.append(str(e))
            finally:
                reader_done.set()

        threading.Thread(target=disk_reader_thread, daemon=True).start()

        buffer = b""
        buffer_base_offset = start_offset
        step = opts["step"]
        zero_block = b"\x00" * 65536

        try:
            while True:
                if self.scan_state != "running":
                    break

                try:
                    chunk_offset, chunk = data_queue.get(timeout=0.1)
                    if not buffer:
                        buffer_base_offset = chunk_offset
                    buffer += chunk
                except queue.Empty:
                    if reader_done.is_set():
                        break
                    continue

                elapsed_total = self.elapsed_before_pause + (time.time() - session_start_time)
                speed = (self.total_read_bytes / (1024 * 1024)) / max(0.001, elapsed_total)

                is_final_block = reader_done.is_set() and data_queue.empty()
                limit = len(buffer) if is_final_block else max(0, len(buffer) - max_window)
                if limit <= 0:
                    continue

                candidates = []
                scan_p = 0
                while scan_p < limit:
                    if scan_p + 65536 <= limit and buffer[scan_p : scan_p + 65536] == zero_block:
                        scan_p += 65536
                        continue

                    b0 = buffer[scan_p]
                    if b0 in (0x49, 0x4D, 0xFF, 0x89, 0x52, 0x46, 0x38, 0x25, 0x66, 0x47, 0x42) or buffer[scan_p + 4 : scan_p + 8] == b"ftyp":
                        candidates.append(scan_p)
                    scan_p += step

                parsed_results = {}
                if candidates:
                    futures = {self.cpu_pool.submit(parse_file_at, buffer, c_pos, opts): c_pos for c_pos in candidates}
                    for fut in futures:
                        c_pos = futures[fut]
                        try:
                            res = fut.result()
                            if res:
                                parsed_results[c_pos] = res
                        except Exception:
                            pass

                cur_p = 0
                for c_pos in sorted(parsed_results.keys()):
                    if self.scan_state != "running":
                        break
                    if c_pos < cur_p or c_pos >= limit:
                        continue

                    parsed = parsed_results[c_pos]
                    if parsed["end_pos"] > len(buffer):
                        continue

                    file_size = parsed["end_pos"] - c_pos
                    if file_size >= opts["min_bytes"]:
                        if opts["skip_dup"]:
                            full_md5 = hashlib.md5(buffer[c_pos : parsed["end_pos"]]).hexdigest()
                            if full_md5 in self.seen_md5:
                                cur_p = ((parsed["end_pos"] + step - 1) // step) * step
                                continue
                            self.seen_md5.add(full_md5)

                        rec_id = len(self.found_records) + 1
                        abs_start = buffer_base_offset + c_pos
                        ext = parsed["ext"]

                        date_prefix = ""
                        if opts["rename_date"] and parsed["date_taken"] != "Không rõ ngày giờ":
                            clean_dt = re.sub(r"[^0-9]", "", parsed["date_taken"])
                            if len(clean_dt) >= 8:
                                date_prefix = f"{clean_dt[:8]}_{clean_dt[8:]}_"

                        filename = f"{date_prefix}{parsed['model']}_{rec_id:04d}.{ext}"
                        folder_group = f"Reconstructed / {ext.upper()}"

                        pre_thumb_bytes = None
                        if parsed["thumb_offset"] >= 0 and parsed["thumb_length"] > 0:
                            t_start = c_pos + parsed["thumb_offset"]
                            t_end = min(parsed["end_pos"], t_start + parsed["thumb_length"])
                            if t_end > t_start:
                                pre_thumb_bytes = buffer[t_start:t_end]

                        record = {
                            "id": rec_id,
                            "selected": True,
                            "name": filename,
                            "brand": parsed["brand"],
                            "model": parsed["model"],
                            "ext": ext.upper(),
                            "size": file_size,
                            "date": parsed["date_taken"],
                            "folder": folder_group,
                            "category": parsed["category"],
                            "abs_start": abs_start,
                            "status": parsed["status"],
                            "thumb_offset": parsed["thumb_offset"],
                            "thumb_length": parsed["thumb_length"],
                            "thumb_bytes": pre_thumb_bytes,
                        }
                        self.found_records.append(record)

                        if opts["mode"] == "autodump" and opts["out_dir"]:
                            target_dir = os.path.join(opts["out_dir"], ext.upper()) if opts["sort_ext"] else opts["out_dir"]
                            os.makedirs(target_dir, exist_ok=True)
                            with open(os.path.join(target_dir, filename), "wb") as f_out:
                                f_out.write(buffer[c_pos : parsed["end_pos"]])

                        self.root.after(0, lambda r=record: self.append_record_to_ui(r))
                        cur_p = ((parsed["end_pos"] + step - 1) // step) * step

                consumed = max(limit, cur_p)
                consumed = min(consumed, len(buffer))
                buffer = buffer[consumed:]
                buffer_base_offset += consumed
                self.resume_offset = buffer_base_offset
                self.update_status_bar_throttled(buffer_base_offset, speed, len(self.found_records))

            self.elapsed_before_pause += (time.time() - session_start_time)

            if reader_error:
                self.root.after(0, lambda: messagebox.showerror("Lỗi đọc thiết bị", reader_error[0]))
                self.root.after(0, self.on_stop_reset)
            elif self.scan_state == "paused":
                self.root.after(0, lambda: [
                    self.start_btn.config(state=tk.NORMAL, text="▶ Quét Tiếp"),
                    self.pause_btn.config(state=tk.DISABLED),
                    self.stop_btn.config(state=tk.NORMAL),
                ])
            elif self.scan_state == "running":
                self.root.after(0, lambda: [
                    messagebox.showinfo("Hoàn tất", f"Quét xong toàn bộ! Tìm thấy {len(self.found_records)} tệp."),
                    self.on_stop_reset()
                ])

        except Exception as e:
            self.root.after(0, lambda: messagebox.showerror("Lỗi", str(e)))
            self.root.after(0, self.on_stop_reset)

    def update_status_bar_throttled(self, pos_bytes, speed, total_found):
        now = time.time()
        if now - self._last_ui_update >= 0.25 and self.scan_state == "running":
            self._last_ui_update = now
            self.root.after(0, lambda: self.lbl_realtime.config(
                text=f"Quét: {pos_bytes / (1024**3):.2f} GB | {speed:.1f} MB/s | Tìm thấy: {total_found} tệp"
            ))

    # ==========================================================================
    # HIỂN THỊ BẢNG, CÂY THƯ MỤC & LƯỚI THUMBNAIL
    # ==========================================================================

    def append_record_to_ui(self, rec, batch_mode=False):
        ext_node = f"EXT_{rec['ext']}"
        if rec["category"] == "Ảnh RAW":
            parent_node = "CAT_RAW"
        elif rec["category"] == "Video":
            parent_node = "CAT_VID"
        elif rec["category"] == "Đồ Họa & Khác":
            parent_node = "CAT_PRO"
        else:
            parent_node = "CAT_IMG"

        if not self.cat_tree.exists(ext_node):
            self.cat_tree.insert(parent_node, "end", iid=ext_node, text=f"📁 {rec['ext']} (1)")
        else:
            cnt = sum(1 for r in self.found_records if r["ext"] == rec["ext"])
            self.cat_tree.item(ext_node, text=f"📁 {rec['ext']} ({cnt})")

        day_str = rec["date"][:10] if rec["date"] != "Không rõ ngày giờ" else "Không rõ ngày"
        day_node = f"DAY_{day_str}"
        if not self.cat_tree.exists(day_node):
            self.cat_tree.insert("CAT_DATE", "end", iid=day_node, text=f"📆 {day_str} (1)")
        else:
            d_cnt = sum(1 for r in self.found_records if (r["date"][:10] if r["date"] != "Không rõ ngày giờ" else "Không rõ ngày") == day_str)
            self.cat_tree.item(day_node, text=f"📆 {day_str} ({d_cnt})")

        total_all = len(self.found_records)
        cnt_raw = sum(1 for r in self.found_records if r["category"] == "Ảnh RAW")
        cnt_vid = sum(1 for r in self.found_records if r["category"] == "Video")
        cnt_pro = sum(1 for r in self.found_records if r["category"] == "Đồ Họa & Khác")
        cnt_img = total_all - cnt_raw - cnt_vid - cnt_pro

        self.cat_tree.item("ALL", text=f"📂 Tất cả tệp tìm thấy ({total_all})")
        self.cat_tree.item("CAT_RAW", text=f"📷 Ảnh RAW ({cnt_raw})")
        self.cat_tree.item("CAT_IMG", text=f"🖼️ Ảnh Phổ Thông & Hiện Đại ({cnt_img})")
        self.cat_tree.item("CAT_VID", text=f"🎬 Video ({cnt_vid})")
        self.cat_tree.item("CAT_PRO", text=f"🎨 Đồ Họa & Khác ({cnt_pro})")
        self.cat_tree.item("CAT_DATE", text=f"📅 Theo ngày chụp ({len(self.cat_tree.get_children('CAT_DATE'))} ngày)")

        self.update_selected_counter()

        if not batch_mode and self.record_matches_filter(rec):
            self.insert_tree_row(rec)
            if self.view_tabs.index(self.view_tabs.select()) == 1 and len(self._rendered_grid_ids) < 120:
                self.append_single_thumbnail_card(rec)

    def insert_tree_row(self, rec):
        chk_mark = "☑" if rec["selected"] else "☐"
        size_str = f"{rec['size'] / (1024 * 1024):.2f} MB"
        gb_str = f"{rec['abs_start'] / (1024**3):.2f} GB"
        self.file_tree.insert(
            "", "end", iid=str(rec["id"]),
            values=(chk_mark, rec["name"], rec["model"], rec["ext"], size_str, rec["date"], gb_str, rec["status"])
        )

    def record_matches_filter(self, rec) -> bool:
        sel = self.cat_tree.selection()
        cat_id = sel[0] if sel else "ALL"
        if cat_id == "CAT_RAW" and rec["category"] != "Ảnh RAW":
            return False
        if cat_id == "CAT_VID" and rec["category"] != "Video":
            return False
        if cat_id == "CAT_PRO" and rec["category"] != "Đồ Họa & Khác":
            return False
        if cat_id == "CAT_IMG" and rec["category"] in ("Ảnh RAW", "Video", "Đồ Họa & Khác"):
            return False
        if cat_id.startswith("EXT_") and rec["ext"] != cat_id[4:]:
            return False
        if cat_id.startswith("DAY_"):
            target_day = cat_id[4:]
            rec_day = rec["date"][:10] if rec["date"] != "Không rõ ngày giờ" else "Không rõ ngày"
            if rec_day != target_day:
                return False

        q = self.search_var.get().strip().lower()
        if q:
            haystack = f"{rec['name']} {rec['brand']} {rec['model']} {rec['date']} {rec['ext']}".lower()
            if q not in haystack:
                return False
        return True

    def on_category_select(self, _event):
        self.refresh_views()

    def refresh_views(self):
        self.file_tree.delete(*self.file_tree.get_children())
        for rec in self.found_records:
            if self.record_matches_filter(rec):
                self.insert_tree_row(rec)
        if self.view_tabs.index(self.view_tabs.select()) == 1:
            self.render_thumbnail_grid(force=True)

    def on_row_double_click(self, _event):
        sel = self.file_tree.selection()
        if not sel:
            return
        rec = self.found_records[int(sel[0]) - 1]
        rec["selected"] = not rec["selected"]
        self.file_tree.set(sel[0], "chk", "☑" if rec["selected"] else "☐")
        self.update_selected_counter()

    def select_all_visible(self):
        for iid in self.file_tree.get_children():
            rec = self.found_records[int(iid) - 1]
            rec["selected"] = True
            self.file_tree.set(iid, "chk", "☑")
        self.update_selected_counter()
        if self.view_tabs.index(self.view_tabs.select()) == 1:
            self.render_thumbnail_grid(force=True)

    def deselect_all(self):
        for rec in self.found_records:
            rec["selected"] = False
        for iid in self.file_tree.get_children():
            self.file_tree.set(iid, "chk", "☐")
        self.update_selected_counter()
        if self.view_tabs.index(self.view_tabs.select()) == 1:
            self.render_thumbnail_grid(force=True)

    def update_selected_counter(self):
        cnt = sum(1 for r in self.found_records if r["selected"])
        self.recover_sel_btn.config(text=f"💾 Khôi Phục Đã Chọn ({cnt})")

    # ==========================================================================
    # XEM TRƯỚC ẢNH RAW & LƯỚI THUMBNAIL
    # ==========================================================================

    def load_preview_pil_image(self, rec, max_dim=(360, 280)):
        if not HAS_PIL:
            return None

        cache_key = (rec["id"], max_dim[0])
        if cache_key in self.thumb_cache:
            return self.thumb_cache[cache_key]

        try:
            img_bytes = rec.get("thumb_bytes")

            if not img_bytes and self.active_drive_path:
                with open(self.active_drive_path, "rb") as disk:
                    if rec["thumb_offset"] >= 0 and rec["thumb_length"] > 0:
                        disk.seek(rec["abs_start"] + rec["thumb_offset"])
                        img_bytes = disk.read(min(rec["thumb_length"], 15 * 1024 * 1024))
                    elif rec["category"] == "Ảnh RAW":
                        disk.seek(rec["abs_start"])
                        head_raw = disk.read(min(rec["size"], 4 * 1024 * 1024))
                        t_off, t_len = find_embedded_jpeg_preview(head_raw)
                        if t_off != -1:
                            rec["thumb_offset"] = t_off
                            rec["thumb_length"] = t_len
                            img_bytes = head_raw[t_off : t_off + t_len]
                            rec["thumb_bytes"] = img_bytes

            if not img_bytes:
                return None

            pil_img = Image.open(io.BytesIO(img_bytes))
            pil_img.thumbnail(max_dim, Image.Resampling.BILINEAR)
            tk_img = ImageTk.PhotoImage(pil_img)
            self.thumb_cache[cache_key] = tk_img
            return tk_img
        except Exception:
            return None

    def on_row_select(self, _event):
        sel = self.file_tree.selection()
        if not sel:
            return
        rec = self.found_records[int(sel[0]) - 1]
        self.show_inspector(rec)

    def show_inspector(self, rec):
        self.current_selected_rec = rec
        self.meta_text.config(state=tk.NORMAL)
        self.meta_text.delete("1.0", tk.END)
        details = (
            f"Tên tệp    : {rec['name']}\n"
            f"Hãng / Máy : {rec['brand']} / {rec['model']}\n"
            f"Định dạng  : {rec['ext']} ({rec['category']})\n"
            f"Dung lượng : {rec['size'] / (1024*1024):.2f} MB ({rec['size']:,} bytes)\n"
            f"Ngày chụp  : {rec['date']}\n"
            f"Vị trí đĩa : {rec['abs_start'] / (1024**3):.3f} GB (Byte {rec['abs_start']:,})\n"
            f"Tình trạng : {rec['status']}\n"
        )
        self.meta_text.insert("1.0", details)
        self.meta_text.config(state=tk.DISABLED)
        self.update_preview_image_only(rec)

    def update_preview_image_only(self, rec):
        box_w = max(280, self.preview_canvas.winfo_width() - 16)
        box_h = max(220, self.preview_canvas.winfo_height() - 16)
        tk_img = self.load_preview_pil_image(rec, max_dim=(box_w, box_h))
        if tk_img:
            self.current_preview_img = tk_img
            self.preview_canvas.config(image=tk_img, text="")
        else:
            self.current_preview_img = None
            msg = "🎬 Video / Âm thanh (Bấm Khôi phục để mở)" if rec["category"] in ("Video", "Đồ Họa & Khác") else "Không trích xuất được ảnh xem trước"
            self.preview_canvas.config(image="", text=msg)

    def append_single_thumbnail_card(self, rec):
        cols_per_row = max(1, self._last_grid_cols or 4)
        idx = len(self._rendered_grid_ids)
        self._rendered_grid_ids.append(rec["id"])

        r_idx = idx // cols_per_row
        c_idx = idx % cols_per_row

        thumb_w = int(self.thumb_size_var.get())
        thumb_h = int(thumb_w * 0.72)

        card = tk.Frame(self.grid_inner, bg="#ffffff", bd=1, relief=tk.SOLID, padx=6, pady=6)
        card.grid(row=r_idx, column=c_idx, padx=5, pady=5, sticky="nsew")

        tk_img = self.load_preview_pil_image(rec, max_dim=(thumb_w, thumb_h))
        if tk_img:
            self.grid_images.append(tk_img)
            lbl_img = tk.Label(card, image=tk_img, bg="#e9ecef", height=thumb_h)
        else:
            lbl_img = tk.Label(card, text=f"[{rec['ext']}]", fg="#0052cc", bg="#e9ecef", height=max(6, thumb_h // 16), font=("Arial", 10, "bold"))
        lbl_img.pack(fill=tk.X)

        var_chk = tk.BooleanVar(value=rec["selected"])

        def _toggle(r=rec, v=var_chk):
            r["selected"] = v.get()
            self.update_selected_counter()

        max_chars = max(18, thumb_w // 8)
        chk = tk.Checkbutton(
            card, text=rec["name"][:max_chars], variable=var_chk, command=_toggle,
            bg="#ffffff", fg="#212529", activebackground="#ffffff", font=("Arial", 8, "bold")
        )
        chk.pack(anchor=tk.W, pady=(4, 0))

        lbl_date = tk.Label(card, text=f"🕒 {rec['date']}", bg="#ffffff", fg="#0052cc", font=("Arial", 8))
        lbl_date.pack(anchor=tk.W)

        lbl_sub = tk.Label(card, text=f"📷 {rec['model']} | {rec['size']/(1024*1024):.1f} MB", bg="#ffffff", fg="#6c757d", font=("Arial", 7))
        lbl_sub.pack(anchor=tk.W)

        lbl_img.bind("<Button-1>", lambda _e, r=rec: self.show_inspector(r))

    def render_thumbnail_grid(self, force=False):
        canvas_w = self.grid_canvas.winfo_width()
        if canvas_w < 100:
            canvas_w = 780

        thumb_w = int(self.thumb_size_var.get())
        card_outer_w = thumb_w + 24
        cols_per_row = max(1, canvas_w // card_outer_w)

        if not force and cols_per_row == self._last_grid_cols:
            return
        self._last_grid_cols = cols_per_row

        for widget in self.grid_inner.winfo_children():
            widget.destroy()
        self.grid_images.clear()
        self._rendered_grid_ids.clear()

        for c in range(12):
            self.grid_inner.columnconfigure(c, weight=(1 if c < cols_per_row else 0))

        visible = [r for r in self.found_records if self.record_matches_filter(r)][:120]
        for rec in visible:
            self.append_single_thumbnail_card(rec)

    # ==========================================================================
    # KHÔI PHỤC & XUẤT TỆP RA Ổ CỨNG
    # ==========================================================================

    def recover_selected(self):
        targets = [r for r in self.found_records if r["selected"]]
        self._export_records(targets)

    def recover_all(self):
        self._export_records(self.found_records)

    def _export_records(self, records):
        if not records:
            messagebox.showwarning("Chưa chọn tệp", "Không có tệp nào được chọn để khôi phục!")
            return

        out_dir = self.out_entry.get().strip()
        if not out_dir:
            out_dir = filedialog.askdirectory(title="Chọn thư mục lưu các tệp khôi phục")
            if not out_dir:
                return
            self.out_entry.delete(0, tk.END)
            self.out_entry.insert(0, out_dir)

        sort_ext = self.var_sort_ext.get()

        def _worker():
            success = 0
            try:
                with open(self.active_drive_path, "rb") as disk:
                    for idx, rec in enumerate(records, 1):
                        self.root.after(0, lambda i=idx, n=rec["name"]: self.lbl_realtime.config(
                            text=f"Đang xuất {i}/{len(records)}: {n}..."
                        ))
                        disk.seek(rec["abs_start"])
                        remaining = rec["size"]
                        target_folder = os.path.join(out_dir, rec["ext"]) if sort_ext else out_dir
                        os.makedirs(target_folder, exist_ok=True)

                        with open(os.path.join(target_folder, rec["name"]), "wb") as f_out:
                            while remaining > 0:
                                chunk = disk.read(min(16 * 1024 * 1024, remaining))
                                if not chunk:
                                    break
                                f_out.write(chunk)
                                remaining -= len(chunk)
                        success += 1

                self.root.after(0, lambda: [
                    messagebox.showinfo("Hoàn tất", f"Đã khôi phục thành công {success} tệp vào:\n{out_dir}"),
                    os.startfile(out_dir)
                ])
            except Exception as e:
                self.root.after(0, lambda: messagebox.showerror("Lỗi xuất file", str(e)))

        threading.Thread(target=_worker, daemon=True).start()


if __name__ == "__main__":
    root = tk.Tk()
    app = ProMediaRecoveryStudio(root)
    root.mainloop()
