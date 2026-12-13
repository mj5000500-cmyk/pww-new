import os
import re
import glob
import shutil
import time
import datetime
import hashlib
import aiohttp
import aiofiles
import asyncio
import logging
import requests
import subprocess
import concurrent.futures
from urllib.parse import urlparse, urljoin
from xml.etree import ElementTree as ET

try:
    from Crypto.Cipher import AES
except ImportError:
    AES = None

try:
    import tgcrypto
except ImportError:
    pass

try:
    asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

from utils import progress_bar
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.enums import ParseMode

logger = logging.getLogger("core")


def duration(filename: str) -> float:
    """Returns video duration in seconds via ffprobe."""
    if not os.path.isfile(filename):
        return 0.0
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration", "-of",
                "default=noprint_wrappers=1:nokey=1", filename
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15
        )
        return float(result.stdout.decode().strip())
    except Exception:
        return 0.0


def get_video_resolution(filename: str) -> tuple[int, int]:
    """Returns (width, height) of video file via ffprobe, default (1280, 720)."""
    if not os.path.isfile(filename):
        return 1280, 720
    try:
        cmd = [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", filename
        ]
        res = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=15).decode().strip()
        parts = res.split("x")
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 1280, 720


def exec(cmd):
    process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output = process.stdout.decode()
    return output


def pull_run(work, cmds):
    with concurrent.futures.ThreadPoolExecutor(max_workers=work) as executor:
        fut = list(executor.map(exec, cmds))
        return fut


async def aio(url: str, name: str) -> str:
    return await download(url, name)


async def download(url: str, name: str) -> str:
    clean_name = re.sub(r'[\\/*?:"<>|]', '', name).strip().rstrip(". ")
    if clean_name.lower().endswith(".pdf"):
        clean_name = clean_name[:-4].strip()
    ka = f'{clean_name}.pdf'

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': '*/*'
    }

    downloaded = False
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=600)) as resp:
                if resp.status == 200:
                    f = await aiofiles.open(ka, mode='wb')
                    while True:
                        chunk = await resp.content.read(1024 * 64)
                        if not chunk:
                            break
                        await f.write(chunk)
                    await f.close()
                    downloaded = True
                else:
                    logger.warning(f"aiohttp status {resp.status} for {url}")
    except Exception as e:
        logger.warning(f"aiohttp exception for {url}: {e}")

    # Fallback to requests if aiohttp failed
    if not downloaded or not os.path.isfile(ka) or os.path.getsize(ka) == 0:
        def req_dl():
            r = requests.get(url, headers=headers, stream=True, timeout=60)
            if r.status_code == 200:
                with open(ka, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=1024 * 64):
                        if chunk:
                            f.write(chunk)
            else:
                raise Exception(f"HTTP Error {r.status_code}")

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, req_dl)

    if not os.path.isfile(ka) or os.path.getsize(ka) == 0:
        raise Exception(f"Failed to download PDF or file is empty: {name}")

    return ka


def parse_txt_line(line: str) -> tuple[str, str]:
    """
    Parses a single line from a batch .txt file.
    Supports formats:
      - Title : https://url...
      - Title:https://url...
      - Title | https://url...
      - https://url... (extracts filename as title)
      - https://url... Title
      - contentHashId
    """
    line = line.strip()
    if not line:
        return "", ""

    url_match = re.search(r'(https?://[^\s]+)', line)
    if url_match:
        url = url_match.group(1).strip()
        title_part = line.replace(url, '').strip()
        title_part = re.sub(r'^[ :|\-\t]+|[ :|\-\t]+$', '', title_part).strip()
        if not title_part:
            path = urlparse(url).path
            base = os.path.basename(path)
            title_part = os.path.splitext(base)[0] or "Video"
        return title_part, url
    else:
        # Check if it's a raw Classplus contentHashId or token
        clean = line.strip()
        # Must not be separator lines (e.g. ====, ----, ****) and must contain alphanumeric chars
        if not re.search(r'[a-zA-Z0-9]', clean):
            return "", ""
        if len(clean) > 8 and " " not in clean and not set(clean).issubset(set("=-_~*#")):
            if clean.startswith("U2Fsd") or len(re.findall(r'[a-zA-Z0-9]', clean)) >= 8:
                return "Classplus_Stream", clean
        return "", ""


def is_doc_item(title: str, url: str) -> bool:
    """Returns True if an item URL/title points to a document (PDF/ebook/archive/office doc)."""
    u_low = (url or "").lower()
    t_low = (title or "").lower()
    if "youtu" in u_low:
        return False
    return (
        ".pdf" in u_low
        or urlparse(url or "").path.lower().endswith(('.pdf', '.epub', '.zip', '.doc', '.docx', '.xlsx', '.ppt', '.pptx'))
        or t_low.endswith(('.pdf', '.epub', '.zip', '.doc', '.docx'))
    )


def _strip_parent_folder_prefix(folder_name: str, parent_full_name: str) -> str:
    """Strips repeated 'Parent Name - ' prefix from Classplus subfolder headers for clean button labels."""
    if parent_full_name and folder_name.startswith(parent_full_name):
        rest = folder_name[len(parent_full_name):].lstrip(" -:\t")
        if rest:
            return rest
    return folder_name


def parse_batch_txt_tree(lines: list[str], default_name: str = "Batch_TXT") -> dict:
    """
    Parses a Classplus/batch .txt file into a hierarchical folder/topic tree.
    Supports nested '📁 Folder' headers, '📚 COURSE: ...' header, loose root items, and flat .txt files.
    """
    course_name = (default_name or "Batch_TXT").strip()
    nodes = {
        0: {
            "id": 0,
            "parent_id": None,
            "name": course_name,
            "display_name": course_name,
            "direct_items": [],
            "children": [],
            "videos": 0,
            "pdfs": 0,
            "total": 0,
            "all_items": [],
        }
    }
    stack = [(-1, 0)]  # (indent_cols, node_id)
    next_id = 1
    found_course_header = False

    for raw_line in lines:
        if not raw_line or not raw_line.strip():
            continue

        if not found_course_header:
            cm = re.match(r'^\s*📚\s*COURSE\s*:\s*(.+?)\s*$', raw_line, flags=re.IGNORECASE)
            if cm and cm.group(1).strip():
                course_name = cm.group(1).strip()
                nodes[0]["name"] = course_name
                nodes[0]["display_name"] = course_name
                found_course_header = True
                continue

        fm = re.match(r'^(\s*)📁\s*(.+?)\s*$', raw_line)
        if fm:
            indent = len(fm.group(1).expandtabs(2))
            folder_name = fm.group(2).strip()
            if not folder_name:
                continue
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
            parent_id = stack[-1][1]
            parent_name = "" if parent_id == 0 else nodes[parent_id]["name"]
            disp_name = _strip_parent_folder_prefix(folder_name, parent_name)

            nid = next_id
            next_id += 1
            nodes[nid] = {
                "id": nid,
                "parent_id": parent_id,
                "name": folder_name,
                "display_name": disp_name,
                "direct_items": [],
                "children": [],
                "videos": 0,
                "pdfs": 0,
                "total": 0,
                "all_items": [],
            }
            nodes[parent_id]["children"].append(nid)
            stack.append((indent, nid))
            continue

        title, url = parse_txt_line(raw_line)
        if url:
            item_indent = len(raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))].expandtabs(2))
            if item_indent > 0:
                while len(stack) > 1 and stack[-1][0] >= item_indent:
                    stack.pop()
            curr_id = stack[-1][1]
            doc_flag = is_doc_item(title, url)
            nodes[curr_id]["direct_items"].append((title, url, doc_flag))

    def finalize_node(nid: int) -> list:
        node = nodes[nid]
        ordered = list(node["direct_items"])
        valid_children = []
        for cid in node["children"]:
            c_items = finalize_node(cid)
            if c_items:
                valid_children.append(cid)
                ordered.extend(c_items)

        # Expose loose direct items alongside subfolders so they stay selectable individually
        if node["direct_items"] and valid_children:
            nonlocal next_id
            gid = next_id
            next_id += 1
            g_items = list(node["direct_items"])
            g_pdfs = sum(1 for _, _, d in g_items if d)
            nodes[gid] = {
                "id": gid,
                "parent_id": nid,
                "name": "General / Direct Files",
                "display_name": "General / Direct",
                "direct_items": g_items,
                "children": [],
                "videos": len(g_items) - g_pdfs,
                "pdfs": g_pdfs,
                "total": len(g_items),
                "all_items": g_items,
            }
            valid_children.insert(0, gid)

        node["children"] = valid_children
        node["all_items"] = ordered
        p_cnt = sum(1 for _, _, d in ordered if d)
        node["pdfs"] = p_cnt
        node["videos"] = len(ordered) - p_cnt
        node["total"] = len(ordered)
        return ordered

    finalize_node(0)
    return {
        "course_name": course_name,
        "nodes": nodes,
        "has_folders": len(nodes[0]["children"]) > 0,
    }


def get_txt_tree_items(tree: dict, node_id: int = 0, mode: str = "all") -> tuple[list, dict, str]:
    """Extracts filtered (title, url) list, node dict, and suggested batch label for a TXT tree node."""
    nodes = tree.get("nodes", {})
    node = nodes.get(node_id) or nodes.get(0)
    if not node:
        return [], {}, "Batch_TXT"

    raw_items = node.get("all_items", [])
    if mode == "videos":
        items = [(t, u) for t, u, is_d in raw_items if not is_d]
    elif mode == "pdfs":
        items = [(t, u) for t, u, is_d in raw_items if is_d]
    else:
        items = [(t, u) for t, u, _ in raw_items]

    # Build clean breadcrumb batch name (e.g. Course - Parent - Topic)
    parts = []
    cur = node
    while cur is not None:
        if cur["id"] == 0:
            parts.append(cur["display_name"])
            break
        parts.append(cur["display_name"])
        cur = nodes.get(cur["parent_id"])
    parts.reverse()
    batch_label = " - ".join(p for p in parts if p)
    return items, node, batch_label


def compute_batch_hash(items: list) -> str:
    """Computes a consistent 16-character MD5 fingerprint for a batch list of (title, url)."""
    if not items:
        return "empty_batch"
    seed = "|".join(url for _, url in items[:25])
    return hashlib.md5(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]


def extract_keys_from_url_string(text: str) -> tuple[str, list[str]]:
    """
    Checks if a URL has embedded decryption keys.
    Examples:
      - https://domain.com/manifest.mpd * 3d4a...:82bc...
      - https://domain.com/manifest.mpd --key 3d4a...:82bc...
      - https://domain.com/manifest.mpd | 3d4a...:82bc...
    """
    text = text.strip()
    keys = []
    
    # Check for * or | separator
    for sep in [" * ", " | ", " --key "]:
        if sep in text:
            parts = text.split(sep)
            url = parts[0].strip()
            for p in parts[1:]:
                # Extract any hex:hex pattern
                matches = re.findall(r'([a-fA-F0-9]{32}:[a-fA-F0-9]{32})', p)
                if matches:
                    keys.extend(matches)
                else:
                    k_clean = p.strip().strip('"').strip("'")
                    if ":" in k_clean:
                        keys.append(k_clean)
            return url, keys

    # Check for direct hex:hex key pattern anywhere after URL
    url_m = re.match(r'^(https?://[^\s]+)', text)
    if url_m:
        url = url_m.group(1).strip()
        remainder = text[len(url):]
        hex_keys = re.findall(r'([a-fA-F0-9]{32}:[a-fA-F0-9]{32})', remainder)
        if hex_keys:
            return url, hex_keys
        return url, []

    return text, []


def human_readable_size(size, decimal_places=2):
    for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
        if size < 1024.0 or unit == 'PB':
            break
        size /= 1024.0
    return f"{size:.{decimal_places}f} {unit}"


def time_name():
    date = datetime.date.today()
    now = datetime.datetime.now()
    current_time = now.strftime("%H%M%S")
    return f"{date} {current_time}.mp4"


def get_mp4decrypt_bin() -> str | None:
    """Finds Bento4 mp4decrypt binary on Linux/Windows/Docker, or auto-downloads if missing."""
    candidates = [
        "/usr/local/bin/mp4decrypt",
        "/usr/bin/mp4decrypt",
        os.path.join(os.getcwd(), "bin", "mp4decrypt"),
        os.path.join(os.getcwd(), "bin", "mp4decrypt.exe"),
        os.path.join(os.getcwd(), "mp4decrypt"),
        os.path.join(os.getcwd(), "mp4decrypt.exe"),
        os.path.join(os.path.dirname(__file__), "..", "bin", "mp4decrypt"),
        os.path.join(os.path.dirname(__file__), "..", "bin", "mp4decrypt.exe"),
        os.path.join(os.path.dirname(__file__), "..", "mp4decrypt"),
        os.path.join(os.path.dirname(__file__), "..", "mp4decrypt.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            if os.name != 'nt':
                try:
                    os.chmod(c, 0o755)
                except Exception:
                    pass
            return os.path.abspath(c)
    w = shutil.which("mp4decrypt") or shutil.which("mp4decrypt.exe")
    if w:
        return w

    # Fallback: Auto-download Bento4 mp4decrypt if missing
    bin_dir = os.path.join(os.path.dirname(__file__), "..", "bin")
    os.makedirs(bin_dir, exist_ok=True)
    if os.name == 'nt':
        target = os.path.join(bin_dir, "mp4decrypt.exe")
        zip_url = "https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-microsoft-win32.zip"
        inner_name = "Bento4-SDK-1-6-0-641.x86_64-microsoft-win32/bin/mp4decrypt.exe"
    else:
        target = os.path.join(bin_dir, "mp4decrypt")
        zip_url = "https://www.bok.net/Bento4/binaries/Bento4-SDK-1-6-0-641.x86_64-unknown-linux.zip"
        inner_name = "Bento4-SDK-1-6-0-641.x86_64-unknown-linux/bin/mp4decrypt"

    if not os.path.isfile(target):
        try:
            import zipfile
            print("[Auto-Installer] mp4decrypt not found. Downloading Bento4 binary...")
            tmp_zip = os.path.join(bin_dir, "bento4_tmp.zip")
            resp = requests.get(
                zip_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                timeout=60,
            )
            resp.raise_for_status()
            with open(tmp_zip, "wb") as f:
                f.write(resp.content)
            with zipfile.ZipFile(tmp_zip, 'r') as zf:
                with zf.open(inner_name) as src, open(target, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
            if os.path.exists(tmp_zip):
                os.remove(tmp_zip)
            if os.name != 'nt':
                os.chmod(target, 0o755)
            print(f"[Auto-Installer] Successfully installed mp4decrypt at {target}")
        except Exception as e:
            print(f"[Auto-Installer] Failed to download mp4decrypt: {e}")

    if os.path.isfile(target):
        return os.path.abspath(target)
    return None


def get_n_m3u8dl_bin() -> str:
    """Finds N_m3u8DL-RE binary on Windows, Linux, and Docker, or auto-downloads if missing."""
    candidates = [
        "/usr/local/bin/N_m3u8DL-RE",
        "/usr/bin/N_m3u8DL-RE",
        os.path.join(os.getcwd(), "bin", "N_m3u8DL-RE"),
        os.path.join(os.getcwd(), "bin", "N_m3u8DL-RE.exe"),
        os.path.join(os.getcwd(), "N_m3u8DL-RE"),
        os.path.join(os.getcwd(), "N_m3u8DL-RE.exe"),
        os.path.join(os.path.dirname(__file__), "..", "bin", "N_m3u8DL-RE"),
        os.path.join(os.path.dirname(__file__), "..", "N_m3u8DL-RE"),
        os.path.join(os.path.dirname(__file__), "..", "N_m3u8DL-RE.exe"),
        os.path.join(os.path.dirname(__file__), "..", "..", "N_m3u8DL-RE.exe"),
        os.path.join(os.path.dirname(__file__), "..", "..", "N_m3u8DL-RE"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            if os.name != 'nt':
                try:
                    os.chmod(c, 0o755)
                except Exception:
                    pass
            return os.path.abspath(c)
    w = shutil.which("N_m3u8DL-RE") or shutil.which("N_m3u8DL-RE.exe")
    if w:
        return w

    # Fallback: Auto-download if not installed anywhere
    bin_dir = os.path.join(os.getcwd(), "bin")
    os.makedirs(bin_dir, exist_ok=True)

    if os.name != 'nt':
        target = os.path.join(bin_dir, "N_m3u8DL-RE")
        if not os.path.isfile(target):
            try:
                import urllib.request
                import tarfile
                print("[Auto-Installer] N_m3u8DL-RE not found on Linux. Downloading Linux x64 binary...")
                url = "https://github.com/nilaoda/N_m3u8DL-RE/releases/download/v0.5.1-beta/N_m3u8DL-RE_v0.5.1-beta_linux-x64_20251029.tar.gz"
                tmp_tar = os.path.join(bin_dir, "n_m3u8.tar.gz")
                urllib.request.urlretrieve(url, tmp_tar)
                with tarfile.open(tmp_tar, "r:gz") as tar:
                    tar.extractall(path=bin_dir)
                if os.path.exists(tmp_tar):
                    os.remove(tmp_tar)
                print(f"[Auto-Installer] Successfully installed N_m3u8DL-RE at {target}")
            except Exception as e:
                print(f"[Auto-Installer] Failed to download N_m3u8DL-RE: {e}")
        if os.path.isfile(target):
            try:
                os.chmod(target, 0o755)
            except Exception:
                pass
            return os.path.abspath(target)
        return "N_m3u8DL-RE"
    else:
        target = os.path.join(bin_dir, "N_m3u8DL-RE.exe")
        if not os.path.isfile(target):
            try:
                import urllib.request
                import zipfile
                print("[Auto-Installer] N_m3u8DL-RE.exe not found on Windows. Downloading Win x64 binary...")
                url = "https://github.com/nilaoda/N_m3u8DL-RE/releases/download/v0.5.1-beta/N_m3u8DL-RE_v0.5.1-beta_win-x64_20251029.zip"
                tmp_zip = os.path.join(bin_dir, "n_m3u8.zip")
                urllib.request.urlretrieve(url, tmp_zip)
                with zipfile.ZipFile(tmp_zip, 'r') as zip_ref:
                    zip_ref.extractall(bin_dir)
                if os.path.exists(tmp_zip):
                    os.remove(tmp_zip)
                print(f"[Auto-Installer] Successfully installed N_m3u8DL-RE.exe at {target}")
            except Exception as e:
                print(f"[Auto-Installer] Failed to download N_m3u8DL-RE.exe: {e}")
        if os.path.isfile(target):
            return os.path.abspath(target)
        return "N_m3u8DL-RE.exe"


async def download_drm_mpd(url: str, name: str, keys: list = None, quality: str = "720", fallback_url: str = ""):
    """
    Downloads and decrypts MPD / M3U8 stream using N_m3u8DL-RE with FFmpeg merging.
    Automatically falls back to pure-Python MPD + mp4decrypt + ffmpeg (and fallback_url if given).
    """
    n_bin = get_n_m3u8dl_bin()
    url = url.strip().strip('"').strip("'")
    clean_name = re.sub(r'[\\/*?:"<>|]', '', name).strip()
    
    # Remove existing files with the same name before downloading
    for ext in [".mp4", ".mkv", ".ts"]:
        f_old = f"{clean_name}{ext}"
        if os.path.isfile(f_old):
            try:
                os.remove(f_old)
            except Exception:
                pass

    global _N_M3U8DL_BROKEN
    has_mpd = ".mpd" in url.lower() or (fallback_url and ".mpd" in fallback_url.lower())
    has_hls = ".m3u8" in url.lower() and not has_mpd and not keys

    if has_mpd:
        try:
            return await _try_python_mpd_with_fallback(
                url, clean_name, keys=keys, quality=quality, fallback_url=fallback_url
            )
        except Exception as py_err:
            if _N_M3U8DL_BROKEN:
                raise
            logger.warning(f"[MPD Primary] Python MPD failed ({py_err}), trying N_m3u8DL-RE fallback...")

    if has_hls:
        try:
            return await _download_hls_python_fallback(url, clean_name, quality=quality)
        except Exception as hls_err:
            logger.warning(f"[HLS Primary] Python HLS failed ({hls_err}), trying fallback...")

    if _N_M3U8DL_BROKEN:
        ffm = shutil.which("ffmpeg") or ("ffmpeg.exe" if os.path.isfile("ffmpeg.exe") else None)
        if ".m3u8" in url.lower() and not keys and ffm:
            return await _download_hls_ffmpeg_fallback(ffm, url, clean_name)
        raise Exception("N_m3u8DL-RE segfaulted previously and Python downloader could not handle this stream.")

    cmd_args = [
        n_bin,
        url,
        "--auto-select",
        "--append-url-params",
        "-mt",
        "--save-dir", ".",
        "--save-name", clean_name,
        "-M", "format=mp4",
        "--del-after-done",
        "--no-log",
        "--thread-count", "16",
        "--download-retry-count", "5",
    ]
    if ".mpd" not in url.lower():
        cmd_args.extend(["--check-segments-count", "false"])

    # Pass decryption keys if available
    if keys:
        for k in keys:
            if k and isinstance(k, str) and k.strip():
                clean_k = k.strip().strip('"').strip("'")
                cmd_args.extend(["--key", clean_k])

    # Pass mp4decrypt binary path if present
    mp4dec = get_mp4decrypt_bin()
    if mp4dec:
        cmd_args.extend(["--decryption-binary-path", os.path.abspath(mp4dec)])

    # Selective quality with fallback
    if quality and str(quality).lower() != "best" and str(quality).lower() != "un":
        digits = re.findall(r'\d+', str(quality))
        if digits:
            q_val = digits[0]
            cmd_args.extend(["-sv", f'res=".*{q_val}.*|.*":for=best', "-sa", "for=best"])
        else:
            cmd_args.extend(["-sv", "for=best", "-sa", "for=best"])
    else:
        cmd_args.extend(["-sv", "for=best", "-sa", "for=best"])

    # Headers for ClassPlus / Testbook / CDN
    if any(x in url.lower() for x in ["classplus", "media-cdn", "testbook"]):
        cmd_args.extend([
            "-H", "Referer: https://web.classplusapp.com/",
            "-H", "Origin: https://web.classplusapp.com",
            "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ])
    else:
        cmd_args.extend([
            "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ])

    ffm = shutil.which("ffmpeg") or ("ffmpeg.exe" if os.path.isfile("ffmpeg.exe") else None)
    if ffm:
        cmd_args.extend(["--ffmpeg-binary-path", os.path.abspath(ffm)])

    # Ensure mp4decrypt, ffmpeg, and N_m3u8DL-RE directories are on PATH
    # (N_m3u8DL-RE checks PATH even when --decryption-binary-path is given)
    proc_env = os.environ.copy()
    extra_dirs = []
    for bin_path in (mp4dec, ffm, n_bin):
        if bin_path and os.path.dirname(os.path.abspath(bin_path)):
            d = os.path.dirname(os.path.abspath(bin_path))
            if d not in extra_dirs:
                extra_dirs.append(d)
    if extra_dirs:
        proc_env["PATH"] = os.pathsep.join(extra_dirs) + os.pathsep + proc_env.get("PATH", "")
    proc_env.setdefault("DOTNET_EnableWriteXorExecute", "0")

    print(f"[N_m3u8DL-RE Download] Executing: {' '.join(cmd_args)}")
    logging.info(f"[N_m3u8DL-RE Download] Executing: {' '.join(cmd_args)}")

    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        env=proc_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )
    stdout, _ = await proc.communicate()
    output_str = stdout.decode(errors='ignore') if stdout else ""

    # Check for expected output file
    for ext in [".mp4", ".mkv", ".ts"]:
        f = f"{clean_name}{ext}"
        if os.path.isfile(f) and os.path.getsize(f) > 1000:
            return f

    escaped_name = glob.escape(clean_name)
    matches = glob.glob(f"{escaped_name}*.mp4") or glob.glob(f"{escaped_name}*.mkv")
    for m in matches:
        if os.path.isfile(m) and os.path.getsize(m) > 1000 and not m.endswith(".jpg"):
            return m

    clean_lines = []
    for raw_ln in re.split(r'[\r\n]+', output_str):
        ln = re.sub(r'\x1b\[[0-9;]*m', '', raw_ln).strip()
        if not ln:
            continue
        if any(tag in ln for tag in ("ERROR", "WARN", "Exception", "403", "404", "failed")):
            clean_lines.append(ln)
    err_detail = " | ".join(clean_lines[-3:]) if clean_lines else output_str.strip()[-300:]

    if getattr(proc, "returncode", None) in (-11, 139):
        _N_M3U8DL_BROKEN = True

    # Pure-Python DASH MPD + mp4decrypt + ffmpeg fallback (never segfaults with .NET code -11)
    if ".mpd" in url.lower() or (fallback_url and ".mpd" in fallback_url.lower()):
        logger.warning(f"[Fallback] N_m3u8DL-RE failed (code {proc.returncode}), trying pure-Python MPD fallback...")
        print(f"[Fallback] N_m3u8DL-RE failed (code {proc.returncode}), switching to Python MPD downloader...")
        try:
            return await _try_python_mpd_with_fallback(
                url, clean_name, keys=keys, quality=quality, fallback_url=fallback_url
            )
        except Exception as fb_err:
            if fallback_url and fallback_url != url:
                logger.warning(f"[Fallback 2] Primary MPD URL failed ({fb_err}), trying direct fallback_url...")
                print(f"[Fallback 2] Retrying with direct CDN fallback_url...")
                try:
                    return await _download_mpd_python_fallback(fallback_url, clean_name, keys=keys, quality=quality)
                except Exception as fb2_err:
                    raise Exception(
                        f"N_m3u8DL-RE failed (code {proc.returncode}: {err_detail}) & "
                        f"Python fallbacks failed: {fb_err} | {fb2_err}"
                    )
            raise Exception(f"N_m3u8DL-RE failed (code {proc.returncode}: {err_detail}) & Python fallback failed: {fb_err}")

    # Fast parallel Python HLS (.m3u8) fallback, then ffmpeg with proper Classplus headers
    if ".m3u8" in url.lower() and not keys:
        try:
            return await _download_hls_python_fallback(url, clean_name, quality=quality)
        except Exception as hls_err:
            logger.warning(f"[Fallback] Python HLS failed ({hls_err}), trying ffmpeg HLS fallback...")
        if ffm:
            logger.warning(f"[Fallback] N_m3u8DL-RE failed (code {proc.returncode}), trying ffmpeg HLS fallback...")
            return await _download_hls_ffmpeg_fallback(ffm, url, clean_name)

    raise Exception(f"N_m3u8DL-RE failed (code {proc.returncode}): {err_detail}")


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_iso_duration(dur_str: str) -> float:
    if not dur_str:
        return 0.0
    m = re.match(r'^PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?$', dur_str.strip())
    if not m:
        return 0.0
    h = float(m.group(1) or 0)
    mins = float(m.group(2) or 0)
    s = float(m.group(3) or 0)
    return h * 3600 + mins * 60 + s


def _append_query(seg_url: str, query_str: str) -> str:
    if not query_str or any(tok in seg_url for tok in ("Signature=", "hdnts=", "token=", "Expires=")):
        return seg_url
    sep = "&" if "?" in seg_url else "?"
    return f"{seg_url}{sep}{query_str}"


def _build_stream_headers(url: str) -> dict:
    """Builds CDN headers (including Classplus/Testbook Referer & Origin when required)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    u_low = (url or "").lower()
    if any(x in u_low for x in ["classplus", "media-cdn", "testbook", "cpvod", "tencdn"]):
        headers["Referer"] = "https://web.classplusapp.com/"
        headers["Origin"] = "https://web.classplusapp.com"
    return headers


def _select_variant_by_quality(variants: list, quality: str):
    """Selects (height, bandwidth, ...) entry matching requested resolution with best fallback."""
    if not variants:
        return None
    digits = re.findall(r'\d+', str(quality or ""))
    target_h = int(digits[0]) if digits and str(quality).lower() not in ("best", "un") else 9999
    under = [v for v in variants if v[0] <= target_h]
    if under:
        return max(under, key=lambda x: (x[0], x[1]))
    return min(variants, key=lambda x: (x[0], -x[1]))


def _decrypt_aes128_cbc(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypts AES-128-CBC HLS segment payload and strips valid PKCS#7 padding."""
    if not data or not key or AES is None:
        return data
    cipher = AES.new(key, AES.MODE_CBC, iv)
    dec = cipher.decrypt(data)
    pad = dec[-1]
    if 1 <= pad <= 16 and dec.endswith(bytes([pad]) * pad):
        return dec[:-pad]
    return dec


async def _mux_tracks_with_verification(
    ffm: str,
    vid_path: str,
    aud_path: str,
    out_mp4: str,
    expected_dur: float = 0.0,
    label: str = "Stream",
) -> str:
    """Muxes video/audio tracks with ffmpeg copy and guards against truncated merges."""
    mux_cmd = [ffm, "-y"]
    if vid_path:
        mux_cmd.extend(["-i", vid_path])
    if aud_path:
        mux_cmd.extend(["-i", aud_path])
    mux_cmd.extend(["-c", "copy", "-movflags", "+faststart", out_mp4])

    p_mux = await asyncio.create_subprocess_exec(
        *mux_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    m_out, _ = await p_mux.communicate()
    if p_mux.returncode != 0 or not os.path.isfile(out_mp4) or os.path.getsize(out_mp4) < 1000:
        raise Exception(f"ffmpeg mux failed ({label}): {m_out.decode(errors='ignore')[-200:]}")
    if expected_dur >= 10:
        actual_dur = duration(out_mp4)
        if actual_dur > 0 and actual_dur < expected_dur - max(5.0, expected_dur * 0.03):
            try:
                os.remove(out_mp4)
            except Exception:
                pass
            raise Exception(
                f"Incomplete {label} merge detected ({actual_dur:.0f}s vs expected {expected_dur:.0f}s)"
            )
    return out_mp4


async def _download_hls_ffmpeg_fallback(ffm: str, url: str, clean_name: str) -> str:
    """Final ffmpeg HLS fallback carrying Classplus headers and stream reconnect flags."""
    out_hls = f"{clean_name}.mp4"
    hls_cmd = [ffm, "-y"]
    hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in _build_stream_headers(url).items())
    if hdr_lines:
        hls_cmd.extend(["-headers", hdr_lines])
    hls_cmd.extend([
        "-allowed_extensions", "ALL",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", url,
        "-c", "copy",
        "-movflags", "+faststart",
        out_hls,
    ])
    p_hls = await asyncio.create_subprocess_exec(
        *hls_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    h_out, _ = await p_hls.communicate()
    if p_hls.returncode == 0 and os.path.isfile(out_hls) and os.path.getsize(out_hls) > 1000:
        return out_hls
    raise Exception(f"ffmpeg HLS fallback failed: {h_out.decode(errors='ignore')[-250:]}")


def _build_mpd_track_urls(rep_elem, parent_base_urls: list, mpd_base: str, query_str: str, total_dur: float):
    """Builds (init_url, [segment_urls]) for a DASH MPD Representation."""
    base_url = mpd_base
    for b in parent_base_urls:
        if b:
            base_url = urljoin(base_url, b)
    for child in rep_elem:
        if _strip_ns(child.tag) == "BaseURL" and child.text:
            base_url = urljoin(base_url, child.text.strip())

    # Look for SegmentTemplate or SegmentList inside Representation (or passed via parent)
    seg_tmpl = None
    seg_list = None
    for child in rep_elem:
        tname = _strip_ns(child.tag)
        if tname == "SegmentTemplate":
            seg_tmpl = child
        elif tname == "SegmentList":
            seg_list = child

    rep_id = rep_elem.get("id", "0")
    bw = rep_elem.get("bandwidth", "0")

    def sub_vars(tmpl: str, num: int = 0, tm: int = 0) -> str:
        res = tmpl.replace("$RepresentationID$", rep_id).replace("$Bandwidth$", bw)
        res = res.replace("$Number$", str(num)).replace("$Time$", str(tm))
        # Handle formatted $Number%0Nd$ if present
        res = re.sub(r'\$Number%0(\d+)d\$', lambda m: str(num).zfill(int(m.group(1))), res)
        return res

    if seg_tmpl is not None:
        init_tmpl = seg_tmpl.get("initialization", "")
        media_tmpl = seg_tmpl.get("media", "")
        start_num = int(seg_tmpl.get("startNumber", "1") or "1")
        timescale = float(seg_tmpl.get("timescale", "1") or "1")
        seg_dur = float(seg_tmpl.get("duration", "0") or "0")

        init_url = _append_query(urljoin(base_url, sub_vars(init_tmpl)), query_str) if init_tmpl else ""
        seg_urls = []

        timeline = None
        for child in seg_tmpl:
            if _strip_ns(child.tag) == "SegmentTimeline":
                timeline = child
                break

        if timeline is not None:
            curr_num = start_num
            curr_time = 0
            for s_elem in timeline:
                if _strip_ns(s_elem.tag) != "S":
                    continue
                if s_elem.get("t") is not None:
                    curr_time = int(s_elem.get("t"))
                d = int(s_elem.get("d") or 0)
                r = int(s_elem.get("r") or 0)
                if r < 0 and total_dur > 0 and d > 0:
                    r = max(0, int((total_dur * timescale) // d) - 1)
                for _ in range(r + 1):
                    seg_urls.append(_append_query(urljoin(base_url, sub_vars(media_tmpl, curr_num, curr_time)), query_str))
                    curr_num += 1
                    curr_time += d
        elif seg_dur > 0 and total_dur > 0:
            count = int((total_dur * timescale + seg_dur - 1) // seg_dur)
            for idx in range(count):
                seg_urls.append(_append_query(urljoin(base_url, sub_vars(media_tmpl, start_num + idx, int(idx * seg_dur))), query_str))

        return init_url, seg_urls

    if seg_list is not None:
        init_url = ""
        seg_urls = []
        for child in seg_list:
            tname = _strip_ns(child.tag)
            if tname == "Initialization" and child.get("sourceURL"):
                init_url = _append_query(urljoin(base_url, child.get("sourceURL")), query_str)
            elif tname == "SegmentURL" and child.get("media"):
                seg_urls.append(_append_query(urljoin(base_url, child.get("media")), query_str))
        return init_url, seg_urls

    return "", []


async def _fetch_bytes(session: aiohttp.ClientSession, url: str, sem: asyncio.Semaphore, retries: int = 4) -> bytes:
    async with sem:
        last_err = None
        for attempt in range(retries):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=45)) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if not data:
                            last_err = "Empty segment payload"
                        elif resp.content_length and len(data) != resp.content_length:
                            last_err = f"Truncated segment ({len(data)}/{resp.content_length})"
                        else:
                            return data
                    else:
                        last_err = f"HTTP {resp.status}"
            except Exception as e:
                last_err = str(e)
            await asyncio.sleep(0.6 * (attempt + 1))
        raise Exception(f"Segment failed ({last_err}): {url[:80]}")


async def _download_track_to_file(
    session: aiohttp.ClientSession, init_url: str, seg_urls: list, out_path: str, concurrency: int = 48
):
    """Download segments concurrently within a bounded memory window and stream in-order to disk."""
    sem = asyncio.Semaphore(concurrency)
    init_data = b""
    if init_url:
        init_data = await _fetch_bytes(session, init_url, sem)

    total = len(seg_urls)
    in_flight = asyncio.Semaphore(max(concurrency * 2, 64))
    results: dict = {}
    write_idx = 0
    ready_event = asyncio.Event()
    fetch_error = []
    pending = []

    async def worker(idx: int, entry):
        try:
            if isinstance(entry, tuple):
                seg_url, key_b, iv_b = entry
                raw_data = await _fetch_bytes(session, seg_url, sem)
                results[idx] = _decrypt_aes128_cbc(raw_data, key_b, iv_b)
            else:
                results[idx] = await _fetch_bytes(session, entry, sem)
        except BaseException as exc:
            if not fetch_error:
                fetch_error.append(exc)
        finally:
            ready_event.set()

    async def producer():
        try:
            for idx, su in enumerate(seg_urls):
                if fetch_error:
                    break
                await in_flight.acquire()
                if fetch_error:
                    in_flight.release()
                    break
                pending.append(asyncio.create_task(worker(idx, su)))
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            for t in pending:
                t.cancel()
            raise
        finally:
            ready_event.set()

    prod_task = asyncio.create_task(producer())
    try:
        with open(out_path, "wb") as f:
            if init_data:
                f.write(init_data)
            while write_idx < total:
                while write_idx in results:
                    f.write(results.pop(write_idx))
                    write_idx += 1
                    in_flight.release()
                if fetch_error:
                    raise fetch_error[0]
                if write_idx >= total:
                    break
                if prod_task.done() and write_idx not in results:
                    exc = prod_task.exception() if not prod_task.cancelled() else None
                    raise exc or Exception(f"MPD producer stopped early at segment {write_idx}/{total}")
                ready_event.clear()
                if write_idx not in results and not fetch_error and not prod_task.done():
                    await ready_event.wait()
        await prod_task
    except BaseException:
        if not prod_task.done():
            prod_task.cancel()
        for t in pending:
            if not t.done():
                t.cancel()
        raise


_N_M3U8DL_BROKEN = False


async def _fetch_and_decrypt_track(
    session,
    rep,
    mpd_base: str,
    query_str: str,
    total_dur: float,
    tmp_dir: str,
    prefix: str,
    ext: str,
    mp4dec: str,
    keys: list,
    concurrency: int,
    required: bool = False,
) -> str:
    """Download an MPD track's segments concurrently and decrypt with mp4decrypt if keys exist."""
    if not rep:
        return ""
    init_url, segs = _build_mpd_track_urls(rep[2], rep[3], mpd_base, query_str, total_dur)
    if not segs:
        if required:
            raise Exception("No video segments parsed from MPD")
        return ""
    enc_path = os.path.join(tmp_dir, f"{prefix}_enc.{ext}")
    await _download_track_to_file(session, init_url, segs, enc_path, concurrency=concurrency)
    if keys and mp4dec:
        dec_path = os.path.join(tmp_dir, f"{prefix}_dec.{ext}")
        dec_cmd = [mp4dec]
        for k in keys:
            if k and ":" in str(k):
                dec_cmd.extend(["--key", str(k).strip()])
        dec_cmd.extend([enc_path, dec_path])
        p_dec = await asyncio.create_subprocess_exec(
            *dec_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        d_out, _ = await p_dec.communicate()
        if p_dec.returncode != 0 or not os.path.isfile(dec_path):
            label = "video" if required else "audio"
            raise Exception(f"mp4decrypt {label} failed: {d_out.decode(errors='ignore')[:200]}")
        return dec_path
    return enc_path


async def _try_python_mpd_with_fallback(
    url: str, clean_name: str, keys: list = None, quality: str = "720", fallback_url: str = None
) -> str:
    """Run pure-Python MPD downloader on primary URL, falling back to alternate MPD URL on error."""
    if ".mpd" in (url or "").lower():
        try:
            return await _download_mpd_python_fallback(url, clean_name, keys=keys, quality=quality)
        except Exception as primary_err:
            if fallback_url and fallback_url != url and ".mpd" in fallback_url.lower():
                logger.warning(f"[Python MPD] Primary failed ({primary_err}), retrying fallback URL...")
                return await _download_mpd_python_fallback(fallback_url, clean_name, keys=keys, quality=quality)
            raise
    if fallback_url and ".mpd" in fallback_url.lower():
        return await _download_mpd_python_fallback(fallback_url, clean_name, keys=keys, quality=quality)
    raise Exception("No .mpd URL available for Python MPD downloader")


async def _download_mpd_python_fallback(url: str, clean_name: str, keys: list = None, quality: str = "720") -> str:
    """Pure-Python DASH MPD downloader + Bento4 mp4decrypt + ffmpeg muxer."""
    parsed = urlparse(url)
    query_str = parsed.query
    mpd_base = url.split("?", 1)[0].rsplit("/", 1)[0] + "/"
    seg_concurrency = 4 if "asmultiverse.site" in url.lower() else 48
    headers = _build_stream_headers(url)

    connector = aiohttp.TCPConnector(limit=96, limit_per_host=64, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=1800, sock_connect=20, sock_read=60)
    async with aiohttp.ClientSession(headers=headers, connector=connector, timeout=timeout) as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            mpd_text = await resp.text()

        root = ET.fromstring(mpd_text)
        total_dur = _parse_iso_duration(root.get("mediaPresentationDuration", ""))

        root_bases = [c.text.strip() for c in root if _strip_ns(c.tag) == "BaseURL" and c.text]
        video_reps = []
        audio_reps = []

        for period in root:
            if _strip_ns(period.tag) != "Period":
                continue
            period_bases = root_bases + [c.text.strip() for c in period if _strip_ns(c.tag) == "BaseURL" and c.text]
            for aset in period:
                if _strip_ns(aset.tag) != "AdaptationSet":
                    continue
                aset_bases = period_bases + [c.text.strip() for c in aset if _strip_ns(c.tag) == "BaseURL" and c.text]
                ctype = (aset.get("contentType") or aset.get("mimeType") or "").lower()
                aset_tmpl = None
                for c in aset:
                    if _strip_ns(c.tag) == "SegmentTemplate":
                        aset_tmpl = c
                        break

                for rep in aset:
                    if _strip_ns(rep.tag) != "Representation":
                        continue
                    # Inherit AdaptationSet-level SegmentTemplate if Representation doesn't have one
                    has_own_seg = any(_strip_ns(c.tag) in ("SegmentTemplate", "SegmentList") for c in rep)
                    if not has_own_seg and aset_tmpl is not None:
                        rep.append(aset_tmpl)

                    rep_mime = (rep.get("mimeType") or ctype).lower()
                    bw = int(rep.get("bandwidth") or 0)
                    h = int(rep.get("height") or 0)
                    item = (h, bw, rep, aset_bases)
                    if "audio" in rep_mime:
                        audio_reps.append(item)
                    elif "video" in rep_mime or h > 0:
                        video_reps.append(item)

        if not video_reps and not audio_reps:
            raise Exception("No video/audio representations found in MPD")

        # Select video representation matching quality
        sel_vid = _select_variant_by_quality(video_reps, quality)
        sel_aud = max(audio_reps, key=lambda x: x[1]) if audio_reps else None

        tmp_dir = f"tmp_mpd_{abs(hash(clean_name)) % 1000000}"
        os.makedirs(tmp_dir, exist_ok=True)
        try:
            mp4dec = get_mp4decrypt_bin()
            ffm = shutil.which("ffmpeg") or ("ffmpeg.exe" if os.path.isfile("ffmpeg.exe") else None)
            if not ffm:
                raise Exception("ffmpeg not found for muxing")

            vid_dec, aud_dec = await asyncio.gather(
                _fetch_and_decrypt_track(
                    session, sel_vid, mpd_base, query_str, total_dur,
                    tmp_dir, "vid", "mp4", mp4dec, keys, seg_concurrency, required=True
                ),
                _fetch_and_decrypt_track(
                    session, sel_aud, mpd_base, query_str, total_dur,
                    tmp_dir, "aud", "m4a", mp4dec, keys, seg_concurrency, required=False
                ),
            )

            out_mp4 = f"{clean_name}.mp4"
            return await _mux_tracks_with_verification(
                ffm, vid_dec, aud_dec, out_mp4, expected_dur=total_dur, label="MPD"
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _parse_hls_attrs(attr_text: str) -> dict:
    """Parses HLS tag attributes like URI="...",METHOD=AES-128,RESOLUTION=1280x720."""
    attrs = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', attr_text or ""):
        key = m.group(1).strip().upper()
        val = m.group(3) if m.group(3) is not None else m.group(2).strip()
        attrs[key] = val
    return attrs


async def _download_hls_playlist_track(
    session: aiohttp.ClientSession,
    playlist_url: str,
    default_query: str,
    tmp_dir: str,
    prefix: str,
    concurrency: int,
) -> tuple[str, float]:
    """Parses a media .m3u8 playlist, downloads segments concurrently, and returns (file_path, duration_sec)."""
    if not playlist_url:
        return "", 0.0

    async with session.get(playlist_url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
        resp.raise_for_status()
        eff_url = str(resp.url)
        m3u8_text = await resp.text()

    q_str = urlparse(eff_url).query or default_query
    media_seq = 0
    init_url = ""
    curr_key_url = ""
    curr_iv = None
    key_cache: dict = {}
    key_sem = asyncio.Semaphore(8)

    seg_entries = []
    total_dur = 0.0
    seg_dur_pending = 0.0
    seq_counter = 0

    for raw_ln in m3u8_text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(ln.split(":", 1)[1].strip())
                seq_counter = media_seq
            except Exception:
                pass
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            raise Exception("HLS BYTERANGE unsupported in fast Python HLS")
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_hls_attrs(ln.split(":", 1)[1])
            if attrs.get("BYTERANGE"):
                raise Exception("HLS MAP BYTERANGE unsupported in fast Python HLS")
            if attrs.get("URI"):
                init_url = _append_query(urljoin(eff_url, attrs["URI"]), q_str)
        elif ln.startswith("#EXT-X-KEY:"):
            attrs = _parse_hls_attrs(ln.split(":", 1)[1])
            method = attrs.get("METHOD", "NONE").upper()
            if method == "NONE":
                curr_key_url = ""
                curr_iv = None
            elif method == "AES-128" and attrs.get("URI"):
                if AES is None:
                    raise Exception("pycryptodome missing for AES-128 HLS decryption")
                curr_key_url = _append_query(urljoin(eff_url, attrs["URI"]), q_str)
                iv_str = attrs.get("IV", "").strip()
                if iv_str.lower().startswith("0x"):
                    curr_iv = int(iv_str[2:], 16).to_bytes(16, "big")
                else:
                    curr_iv = None
            else:
                raise Exception(f"Unsupported HLS key method: {method}")
        elif ln.startswith("#EXTINF:"):
            try:
                dur_part = ln.split(":", 1)[1].split(",", 1)[0].strip()
                seg_dur_pending = float(dur_part)
            except Exception:
                seg_dur_pending = 0.0
        elif ln.startswith("#"):
            continue
        else:
            seg_url = _append_query(urljoin(eff_url, ln), q_str)
            total_dur += seg_dur_pending
            seg_dur_pending = 0.0

            if curr_key_url:
                if curr_key_url not in key_cache:
                    key_cache[curr_key_url] = await _fetch_bytes(session, curr_key_url, key_sem)
                iv_bytes = curr_iv if curr_iv is not None else seq_counter.to_bytes(16, "big")
                seg_entries.append((seg_url, key_cache[curr_key_url], iv_bytes))
            else:
                seg_entries.append(seg_url)
            seq_counter += 1

    if not seg_entries:
        raise Exception("No HLS segments found in playlist")

    first_u = seg_entries[0][0] if isinstance(seg_entries[0], tuple) else seg_entries[0]
    first_path = urlparse(first_u).path.lower()
    if init_url or first_path.endswith((".m4s", ".mp4", ".m4a")):
        ext = "m4a" if prefix == "aud" else "mp4"
    else:
        ext = "ts"

    raw_path = os.path.join(tmp_dir, f"{prefix}_hls.{ext}")
    await _download_track_to_file(session, init_url, seg_entries, raw_path, concurrency=concurrency)
    return raw_path, total_dur


async def _download_hls_python_fallback(url: str, clean_name: str, quality: str = "720") -> str:
    """Fast 48-thread pure-Python HLS (.m3u8) downloader with AES-128, EXT-X-MAP, and Classplus header support."""
    ffm = shutil.which("ffmpeg") or ("ffmpeg.exe" if os.path.isfile("ffmpeg.exe") else None)
    if not ffm:
        raise Exception("ffmpeg not found for HLS muxing")

    seg_concurrency = 4 if "asmultiverse.site" in url.lower() else 48
    headers = _build_stream_headers(url)
    connector = aiohttp.TCPConnector(limit=96, limit_per_host=64, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=1800, sock_connect=20, sock_read=60)

    async with aiohttp.ClientSession(headers=headers, connector=connector, timeout=timeout) as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            eff_url = str(resp.url)
            master_text = await resp.text()

        default_q = urlparse(eff_url).query or urlparse(url).query
        vid_playlist_url = eff_url
        aud_playlist_url = ""

        if "#EXT-X-STREAM-INF" in master_text:
            audio_groups: dict = {}
            variants = []
            lines = master_text.splitlines()
            pending_stream_attrs = None

            for raw_ln in lines:
                ln = raw_ln.strip()
                if not ln:
                    continue
                if ln.startswith("#EXT-X-MEDIA:"):
                    attrs = _parse_hls_attrs(ln.split(":", 1)[1])
                    if attrs.get("TYPE", "").upper() == "AUDIO" and attrs.get("URI"):
                        gid = attrs.get("GROUP-ID", "")
                        uri = _append_query(urljoin(eff_url, attrs["URI"]), default_q)
                        is_def = attrs.get("DEFAULT", "").upper() == "YES"
                        if gid not in audio_groups or is_def:
                            audio_groups[gid] = uri
                elif ln.startswith("#EXT-X-STREAM-INF:"):
                    pending_stream_attrs = _parse_hls_attrs(ln.split(":", 1)[1])
                elif not ln.startswith("#") and pending_stream_attrs is not None:
                    res_str = pending_stream_attrs.get("RESOLUTION", "")
                    h = 0
                    if "x" in res_str.lower():
                        try:
                            h = int(res_str.lower().split("x", 1)[1])
                        except Exception:
                            h = 0
                    bw = int(pending_stream_attrs.get("BANDWIDTH") or pending_stream_attrs.get("AVERAGE-BANDWIDTH") or 0)
                    audio_grp = pending_stream_attrs.get("AUDIO", "")
                    v_url = _append_query(urljoin(eff_url, ln), default_q)
                    variants.append((h, bw, audio_grp, v_url))
                    pending_stream_attrs = None

            if not variants:
                raise Exception("No stream variants parsed from master HLS playlist")
            sel = _select_variant_by_quality(variants, quality)
            vid_playlist_url = sel[3]
            if sel[2] and sel[2] in audio_groups:
                aud_playlist_url = audio_groups[sel[2]]

        tmp_dir = f"tmp_hls_{abs(hash(clean_name)) % 1000000}"
        os.makedirs(tmp_dir, exist_ok=True)
        try:
            tasks = [
                _download_hls_playlist_track(
                    session, vid_playlist_url, default_q, tmp_dir, "vid", seg_concurrency
                )
            ]
            if aud_playlist_url:
                tasks.append(
                    _download_hls_playlist_track(
                        session, aud_playlist_url, default_q, tmp_dir, "aud", seg_concurrency
                    )
                )
            results = await asyncio.gather(*tasks)
            vid_path, vid_dur = results[0]
            aud_path = results[1][0] if len(results) > 1 else ""

            out_mp4 = f"{clean_name}.mp4"
            return await _mux_tracks_with_verification(
                ffm, vid_path, aud_path, out_mp4, expected_dur=vid_dur, label="HLS"
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def _run_shell_async(cmd_str: str) -> tuple[int, str]:
    """Runs a shell command asynchronously so Pyrogram's event loop is never blocked."""
    proc = await asyncio.create_subprocess_shell(
        cmd_str,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )
    stdout, _ = await proc.communicate()
    out = stdout.decode(errors="ignore") if stdout else ""
    if out:
        print(out[-1000:])
    return proc.returncode or 0, out


failed_counter = 0

async def download_video(url, cmd, name):
    """Downloads video using yt-dlp with aria2c or native multi-fragment acceleration."""
    global failed_counter
    is_yt = any(k in (url or "").lower() for k in ["youtube.com", "youtu.be", "youtube-nocookie"])
    if is_yt:
        download_cmd = f'{cmd} -R 25 --fragment-retries 25 --concurrent-fragments 16'
    else:
        download_cmd = f'{cmd} -R 25 --fragment-retries 25 --external-downloader aria2c --downloader-args "aria2c: -x 16 -s 16 -j 32 -k 1M"'
    print(download_cmd)
    logging.info(download_cmd)
    
    # Run command asynchronously; if it fails, fall back to simple yt-dlp
    rc, out = await _run_shell_async(download_cmd)
    if rc != 0:
        fallback_cmd = f'{cmd} -R 25 --fragment-retries 25'
        print(f"[Fallback yt-dlp]: {fallback_cmd}")
        rc, out = await _run_shell_async(fallback_cmd)

    # Extra fallback for YouTube if saved cookies fail on cloud/Colab IP
    if is_yt and rc != 0 and "--cookies" in cmd:
        no_cookie_cmd = re.sub(r'--cookies\s+"[^"]*"\s*', '', cmd) + ' -R 25 --fragment-retries 25'
        print(f"[YouTube Fallback without cookies]: {no_cookie_cmd}")
        rc, out = await _run_shell_async(no_cookie_cmd)

    if "visionias" in cmd and rc != 0 and failed_counter <= 10:
        failed_counter += 1
        await asyncio.sleep(5)
        await download_video(url, cmd, name)
    failed_counter = 0

    clean_name = name.replace('"', '').replace("'", "").strip()
    for ext in ["", ".mp4", ".mkv", ".webm", ".mp4.webm"]:
        cand = f"{clean_name}{ext}" if not clean_name.endswith(ext) or not ext else clean_name
        if os.path.isfile(cand) and os.path.getsize(cand) > 1000:
            return cand

    name_no_ext = os.path.splitext(clean_name)[0]
    for ext in [".mp4", ".mkv", ".webm", ".mp4.webm"]:
        cand = f"{name_no_ext}{ext}"
        if os.path.isfile(cand) and os.path.getsize(cand) > 1000:
            return cand

    escaped_no_ext = glob.escape(name_no_ext)
    matches = glob.glob(f"{escaped_no_ext}*")
    for m in matches:
        if os.path.isfile(m) and os.path.getsize(m) > 1000 and not m.endswith(".jpg"):
            return m

    err_tail = out.strip()[-250:] if out else "No output"
    raise Exception(f"Video download failed for {name}: {err_tail}")


async def send_doc(bot: Client, m: Message, cc, ka, cc1, prog, count, name, target_chat_id=None):
    dest_chat = target_chat_id if target_chat_id else m.chat.id
    reply = await m.reply_text(f"Uploading » `{name}`")
    try:
        await bot.send_document(chat_id=dest_chat, document=ka, caption=cc1, parse_mode=ParseMode.HTML)
    finally:
        try:
            await reply.delete(True)
        except Exception:
            pass
        if os.path.isfile(ka):
            try:
                os.remove(ka)
            except Exception:
                pass


async def send_vid(bot: Client, m: Message, cc, filename, thumb, name, prog, target_chat_id=None):
    """Sends video to Telegram with duration, resolution, thumbnail, and live progress bar."""
    if not os.path.isfile(filename):
        raise Exception(f"Video file to upload does not exist: {filename}")

    dest_chat = target_chat_id if target_chat_id else m.chat.id
    dur = int(duration(filename))
    width, height = get_video_resolution(filename)

    # Fast keyframe-seek frame capture without blocking the event loop
    ss_time = "00:00:01" if dur < 10 else ("00:00:05" if dur < 60 else "00:01:00")
    thumb_proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-ss", ss_time, "-i", filename, "-vframes", "1", f"{filename}.jpg",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await thumb_proc.wait()

    try:
        await prog.delete(True)
    except Exception:
        pass

    reply = await m.reply_text(f"**⥣ Uploading ...** » `{name}`")
    try:
        if thumb == "no" or not os.path.isfile(str(thumb)):
            thumbnail = f"{filename}.jpg" if os.path.isfile(f"{filename}.jpg") else None
        else:
            thumbnail = thumb
    except Exception:
        thumbnail = None

    start_time = time.time()

    try:
        await bot.send_video(
            chat_id=dest_chat,
            video=filename,
            caption=cc,
            parse_mode=ParseMode.HTML,
            supports_streaming=True,
            height=height,
            width=width,
            thumb=thumbnail,
            duration=dur,
            progress=progress_bar,
            progress_args=(reply, start_time)
        )
    except Exception as err:
        logger.warning(f"send_video to {dest_chat} failed ({err}), falling back to send_document...")
        # Fallback to document upload if video streaming/format is rejected
        await bot.send_document(
            chat_id=dest_chat,
            document=filename,
            caption=cc,
            parse_mode=ParseMode.HTML,
            thumb=thumbnail,
            progress=progress_bar,
            progress_args=(reply, start_time)
        )

    # Cleanup temp files
    if os.path.isfile(filename):
        try:
            os.remove(filename)
        except Exception:
            pass
    if os.path.isfile(f"{filename}.jpg"):
        try:
            os.remove(f"{filename}.jpg")
        except Exception:
            pass
    try:
        await reply.delete(True)
    except Exception:
        pass
