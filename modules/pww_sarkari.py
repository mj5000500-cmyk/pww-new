"""
Standalone module for https://pww.sarkarkiiresult.online (AS Multiverse / PW Web Portal).

Supports:
1. Per-user authentication via JWT accessToken or Mobile + OTP (/api/auth/send, /api/auth/verify-otp).
2. Browsing / searching Batches, Subjects, and Topics (/api/AboutMe, /api/AllBatches, /api/searchBatch,
   /api/BatchInfo, /api/SubjectInfo, /api/TopicInfo).
3. Resolving downloadable Video URLs + Widevine ClearKeys (/api/resolve/video-url-details,
   /api/get-video-url + /api/get-otp, /api/Schedule) and PDFs (/api/GetPdf).
4. Exporting Subject / Topic / Batch contents into structured .txt files for batch uploading.
"""

import base64
import concurrent.futures
import json
import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote_plus, urlparse

import requests

logger = logging.getLogger("pww_sarkari")

PWW_BASE = "https://pww.sarkarkiiresult.online"
PWW_HOST = "pww.sarkarkiiresult.online"
MODULES_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_ROOT = os.path.dirname(MODULES_DIR)
PWW_AUTH_DIR = os.path.join(BOT_ROOT, "pw_cache")
os.makedirs(PWW_AUTH_DIR, exist_ok=True)


# =========================================================================
# URL Detection & Parameter Parsing
# =========================================================================

def is_pww_url(url: str) -> bool:
    """Returns True if URL belongs to pww.sarkarkiiresult.online."""
    if not url or not isinstance(url, str):
        return False
    return PWW_HOST in url.lower()


def extract_pww_batch_url_id(url: str) -> str:
    """Extracts batchId from a /study/batches/<batchId> portal URL if present."""
    if not is_pww_url(url):
        return ""
    m = re.search(r'/study/batches/([a-zA-Z0-9_-]+)', url)
    return m.group(1).strip() if m else ""


def extract_pww_watch_params(url: str) -> Dict[str, str]:
    """Extracts batchId, subjectId, childId, type, videoUrl from a /watch?... URL."""
    parsed = urlparse(url or "")
    qs = {k.lower(): (v[0] if v else "").strip() for k, v in parse_qs(parsed.query).items()}
    return {
        "batch_id": qs.get("batchid") or qs.get("parentid") or "",
        "subject_id": qs.get("subjectid") or "",
        "child_id": qs.get("childid") or qs.get("videoid") or "",
        "url_type": qs.get("type") or "",
        "video_url": qs.get("videourl") or "",
        "title": qs.get("title") or "",
    }


def _normalize_yt_url(url: str) -> str:
    if not url:
        return ""
    if "youtube.com/embed/" in url.lower():
        m = re.search(r'youtube\.com/embed/([a-zA-Z0-9_-]+)', url)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}"
    return url


# =========================================================================
# Per-User Token Storage & HTTP Session
# =========================================================================

def _auth_path(user_id: int) -> str:
    return os.path.join(PWW_AUTH_DIR, f"pww_auth_{user_id}.json")


def _latest_auth_path() -> str:
    return os.path.join(PWW_AUTH_DIR, "pww_auth_latest.json")


def decode_jwt_info(token: str) -> Dict[str, Any]:
    """Decodes JWT payload metadata (userId, name, exp) locally without modifying signature."""
    try:
        parts = (token or "").strip().split(".")
        if len(parts) != 3:
            return {}
        b64 = parts[1].replace("-", "+").replace("_", "/")
        b64 += "=" * ((4 - len(b64) % 4) % 4)
        payload = json.loads(base64.b64decode(b64).decode("utf-8", errors="ignore"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def save_pww_token(user_id: int, access_token: str, user_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    tok = (access_token or "").strip()
    jwt_data = decode_jwt_info(tok)
    info = user_info or {}
    payload = {
        "accessToken": tok,
        "name": info.get("name") or jwt_data.get("name") or "User",
        "userId": info.get("userId") or jwt_data.get("userId") or "",
        "exp": int(jwt_data.get("exp") or 0),
        "updated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    }
    for path in {_auth_path(user_id), _latest_auth_path()}:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception as exc:
            logger.error(f"Failed saving PWW auth file {path}: {exc}")
    return payload


def _read_auth_file(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_pww_token(user_id: int = 0) -> str:
    """Returns saved accessToken for user_id, falling back to latest saved token."""
    paths = [_auth_path(user_id)] if user_id else []
    paths.append(_latest_auth_path())
    for p in paths:
        data = _read_auth_file(p)
        tok = str(data.get("accessToken") or "").strip()
        if tok:
            return tok
    return ""


def get_pww_token_status(user_id: int) -> Dict[str, Any]:
    data = _read_auth_file(_auth_path(user_id)) or _read_auth_file(_latest_auth_path())
    tok = str(data.get("accessToken") or "").strip()
    if not tok:
        return {"exists": False}
    exp = int(data.get("exp") or 0)
    expired = bool(exp and datetime.utcnow().timestamp() > exp)
    exp_str = datetime.utcfromtimestamp(exp).strftime("%Y-%m-%d %H:%M UTC") if exp else "Unknown"
    return {
        "exists": True,
        "accessToken": tok,
        "name": data.get("name") or "User",
        "userId": data.get("userId") or "",
        "exp_str": exp_str,
        "expired": expired,
        "updated_at": data.get("updated_at") or "",
    }


def clear_pww_token(user_id: int):
    for p in (_auth_path(user_id), _latest_auth_path()):
        if os.path.isfile(p):
            try:
                os.remove(p)
            except Exception:
                pass


def _make_session(token: str) -> requests.Session:
    s = requests.Session()
    tok = (token or "").strip()
    if tok:
        s.cookies.set("accessToken", tok, domain=PWW_HOST, path="/")
        s.headers.update({"Authorization": f"Bearer {tok}", "x-access-token": tok})
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
    })
    return s


# =========================================================================
# OTP Login & Session Verification
# =========================================================================

def send_pww_otp(mobile: str, sms_type: int = 0) -> Dict[str, Any]:
    """Requests OTP via SMS (sms_type=0) or WhatsApp (sms_type=1) on pww.sarkarkiiresult.online."""
    digits = re.sub(r'\D+', '', mobile or "")[-10:]
    if len(digits) != 10:
        return {"success": False, "error": "Enter a valid 10-digit mobile number."}
    try:
        resp = requests.post(
            f"{PWW_BASE}/api/auth/send",
            json={"mobile": digits, "smsType": int(sms_type)},
            timeout=20,
        )
        data = resp.json() if resp.text else {}
        if resp.ok and data.get("success", True):
            return {"success": True, "mobile": digits, "data": data}
        return {"success": False, "error": data.get("message") or f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def verify_pww_otp(user_id: int, mobile: str, otp: str) -> Dict[str, Any]:
    """Verifies OTP and stores the returned accessToken for user_id."""
    digits = re.sub(r'\D+', '', mobile or "")[-10:]
    code = re.sub(r'\D+', '', otp or "").strip()
    if len(digits) != 10 or len(code) < 4:
        return {"success": False, "error": "Invalid mobile number or 4-digit OTP."}
    try:
        resp = requests.post(
            f"{PWW_BASE}/api/auth/verify-otp",
            json={"phoneNumber": digits, "otp": code},
            timeout=20,
        )
        data = resp.json() if resp.text else {}
        tok = data.get("accessToken") or ""
        if resp.ok and data.get("success") and tok:
            saved = save_pww_token(user_id, tok, user_info=data.get("user"))
            return {
                "success": True,
                "accessToken": tok,
                "user": saved,
                "enrolled_count": len(data.get("purchasedBatches") or []),
            }
        return {"success": False, "error": data.get("message") or f"OTP verification failed ({resp.status_code})"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def verify_pww_token(token: str) -> Dict[str, Any]:
    """Validates token against /api/AboutMe and returns user profile + enrolledBatches."""
    tok = (token or "").strip()
    if not tok:
        return {"success": False, "error": "Empty token."}
    try:
        s = _make_session(tok)
        resp = s.get(f"{PWW_BASE}/api/AboutMe", timeout=15)
        data = resp.json() if resp.text else {}
        if resp.ok and data.get("success"):
            enrolled = []
            for b in data.get("enrolledBatches") or []:
                bid = str(b.get("batchId") or b.get("_id") or b.get("id") or "").strip()
                bname = str(b.get("name") or b.get("batchName") or "Enrolled Batch").strip()
                if bid:
                    enrolled.append({"id": bid, "name": bname, "by_name": "Enrolled"})
            return {
                "success": True,
                "user": data.get("user") or {},
                "enrolled": enrolled,
            }
        return {"success": False, "error": data.get("message") or f"Unauthorized ({resp.status_code})"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# =========================================================================
# Batches / Subjects / Topics Discovery
# =========================================================================

def _normalize_batch_list(raw_list: Any) -> List[Dict[str, Any]]:
    out = []
    if not isinstance(raw_list, list):
        return out
    seen = set()
    for b in raw_list:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("batchId") or b.get("_id") or b.get("id") or "").strip()
        if not bid or bid in seen:
            continue
        seen.add(bid)
        out.append({
            "id": bid,
            "name": str(b.get("batchName") or b.get("name") or "PW Batch").strip(),
            "by_name": str(b.get("byName") or "").strip(),
            "language": str(b.get("language") or "").strip(),
        })
    return out


def fetch_pww_batches(token: str, page: int = 1, query: str = "") -> Dict[str, Any]:
    """Fetches paginated all batches or searches batches by name."""
    s = _make_session(token)
    q = (query or "").strip()
    endpoints = (
        [
            f"{PWW_BASE}/api/searchBatch?name={quote_plus(q)}&page={page}",
            f"{PWW_BASE}/api/deepSearchBatch?name={quote_plus(q)}&page={page}",
        ]
        if q
        else [f"{PWW_BASE}/api/AllBatches?page={page}"]
    )
    last_err = "Failed to fetch batches"
    for ep in endpoints:
        try:
            resp = s.get(ep, timeout=20)
            if not resp.ok:
                last_err = f"HTTP {resp.status_code}"
                continue
            payload = resp.json()
            raw = payload.get("data") if isinstance(payload, dict) else payload
            batches = _normalize_batch_list(raw)
            if batches or not q:
                return {"success": True, "batches": batches, "page": page, "has_next": len(batches) >= 10}
        except Exception as exc:
            last_err = str(exc)
    return {"success": False, "batches": [], "page": page, "has_next": False, "error": last_err}


def fetch_pww_subjects(token: str, batch_id: str) -> Dict[str, Any]:
    """Fetches batch title and subjects list via /api/BatchInfo?BatchId=...&Type=details."""
    s = _make_session(token)
    try:
        resp = s.get(f"{PWW_BASE}/api/BatchInfo?BatchId={quote_plus(batch_id)}&Type=details", timeout=20)
        payload = resp.json() if resp.text else {}
        if not resp.ok or not payload.get("success"):
            return {"success": False, "error": payload.get("message") or f"HTTP {resp.status_code}"}
        data = payload.get("data") or {}
        batch_name = str(data.get("batchName") or data.get("name") or f"Batch_{batch_id[:8]}").strip()
        subjects = []
        for idx, subj in enumerate(data.get("subjects") or []):
            if not isinstance(subj, dict):
                continue
            sid = str(subj.get("_id") or subj.get("id") or subj.get("subjectId") or "").strip()
            sname = str(subj.get("subject") or subj.get("name") or f"Subject {idx + 1}").strip()
            if sid:
                subjects.append({
                    "index": idx,
                    "id": sid,
                    "name": sname,
                    "lecture_count": int(subj.get("lectureCount") or 0),
                })
        return {"success": True, "batch_id": batch_id, "batch_name": batch_name, "subjects": subjects}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def fetch_pww_topics(token: str, batch_id: str, subject_id: str) -> Dict[str, Any]:
    """Fetches all paginated topics in a subject via /api/SubjectInfo."""
    s = _make_session(token)
    topics = []
    seen = set()
    try:
        for page in range(1, 51):
            resp = s.get(
                f"{PWW_BASE}/api/SubjectInfo?BatchId={quote_plus(batch_id)}"
                f"&SubjectId={quote_plus(subject_id)}&page={page}",
                timeout=20,
            )
            if not resp.ok:
                if page == 1:
                    return {"success": False, "error": f"HTTP {resp.status_code}"}
                break
            payload = resp.json()
            rows = payload.get("data") if isinstance(payload, dict) else []
            if not rows:
                break
            added = 0
            for t in rows:
                if not isinstance(t, dict):
                    continue
                tid = str(t.get("_id") or t.get("id") or "").strip()
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                added += 1
                v_cnt = int(t.get("videos") or t.get("lectureVideos") or 0)
                n_cnt = int(t.get("notes") or 0)
                e_cnt = int(t.get("exercises") or 0)
                topics.append({
                    "index": len(topics),
                    "id": tid,
                    "name": str(t.get("name") or "Topic").strip(),
                    "videos": v_cnt,
                    "notes": n_cnt,
                    "exercises": e_cnt,
                    "total": v_cnt + n_cnt,
                })
            if added == 0 or len(rows) < 10:
                break
        return {"success": True, "topics": topics}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# =========================================================================
# Topic Item & PDF Extraction
# =========================================================================

def _resolve_attachment_url(session: requests.Session, batch_id: str, subject_id: str, schedule_id: str, att: dict) -> str:
    base_u = str(att.get("baseUrl") or "").strip()
    key = str(att.get("key") or "").strip()
    if base_u and key:
        return base_u.rstrip("/") + "/" + key.lstrip("/")
    if not schedule_id:
        return ""
    try:
        resp = session.get(
            f"{PWW_BASE}/api/GetPdf?BatchId={quote_plus(batch_id)}"
            f"&SubjectId={quote_plus(subject_id)}&PdfId={quote_plus(schedule_id)}",
            timeout=15,
        )
        if resp.ok:
            d = (resp.json() or {}).get("data") or {}
            b2 = str(d.get("baseUrl") or "").strip()
            k2 = str(d.get("key") or "").strip()
            if b2 and k2:
                return b2.rstrip("/") + "/" + k2.lstrip("/")
    except Exception as exc:
        logger.debug(f"GetPdf fallback error for {schedule_id}: {exc}")
    return ""


def _fetch_topic_page_type(
    session: requests.Session,
    batch_id: str,
    subject_id: str,
    topic_id: str,
    content_type: str,
) -> List[dict]:
    items = []
    seen = set()
    for page in range(1, 51):
        resp = session.get(
            f"{PWW_BASE}/api/TopicInfo?BatchId={quote_plus(batch_id)}"
            f"&SubjectId={quote_plus(subject_id)}&TopicId={quote_plus(topic_id)}"
            f"&ContentType={quote_plus(content_type)}&page={page}",
            timeout=20,
        )
        if not resp.ok:
            break
        rows = (resp.json() or {}).get("data") or []
        if not rows:
            break
        added = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("_id") or "").strip()
            if not rid or rid in seen:
                continue
            seen.add(rid)
            added += 1
            items.append(row)
        if added == 0 or len(rows) < 20:
            break
    return items


def fetch_pww_topic_items(
    token: str,
    batch_id: str,
    subject_id: str,
    topic_id: str = "all",
    mode: str = "all",
) -> Dict[str, Any]:
    """
    Fetches downloadable (title, url) items for a subject/topic from pww.sarkarkiiresult.online.
    mode: 'all' | 'videos' | 'notes' | 'dpp' | 'dpp_videos' | 'pdfs'
    """
    mode_map = {
        "videos": ["videos"],
        "notes": ["notes"],
        "dpp": ["DppNotes"],
        "dpp_videos": ["DppVideos"],
        "pdfs": ["notes", "DppNotes"],
        "all": ["videos", "notes", "DppNotes", "DppVideos"],
    }
    ctypes = mode_map.get(mode, mode_map["all"])
    s = _make_session(token)

    result_items: List[Tuple[str, str]] = []
    seen_urls = set()
    pdf_tasks = []  # (title, schedule_id, att_dict, tag)

    for ct in ctypes:
        rows = _fetch_topic_page_type(s, batch_id, subject_id, topic_id or "all", ct)
        if ct in ("videos", "DppVideos"):
            for r in rows:
                cid = str(r.get("_id") or "").strip()
                if not cid:
                    continue
                vd = r.get("videoDetails") or {}
                title = str(r.get("topic") or vd.get("name") or "Lecture").strip()
                url_type = str(r.get("urlType") or "penpencilvdo").strip()
                watch_url = (
                    f"{PWW_BASE}/watch?batchId={batch_id}"
                    f"&SubjectId={subject_id}&ChildId={cid}&Type={url_type}"
                )
                if watch_url not in seen_urls:
                    seen_urls.add(watch_url)
                    result_items.append((title, watch_url))
        else:
            for r in rows:
                sched_id = str(r.get("_id") or "").strip()
                for hw in r.get("homeworkIds") or []:
                    if not isinstance(hw, dict):
                        continue
                    hw_title = str(hw.get("topic") or hw.get("name") or ("DPP" if ct == "DppNotes" else "Notes")).strip()
                    for att in hw.get("attachmentIds") or []:
                        if not isinstance(att, dict):
                            continue
                        att_name = str(att.get("name") or "").strip()
                        label = hw_title if len(hw.get("attachmentIds") or []) <= 1 else (att_name or hw_title)
                        pdf_tasks.append((label, sched_id, att))

    if pdf_tasks:
        def _resolve_one(task):
            lbl, sid_row, att = task
            # Thread-local session reuse
            url = _resolve_attachment_url(_make_session(token), batch_id, subject_id, sid_row, att)
            return lbl, url

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            for lbl, pdf_url in pool.map(_resolve_one, pdf_tasks):
                if pdf_url and pdf_url not in seen_urls:
                    seen_urls.add(pdf_url)
                    result_items.append((lbl, pdf_url))

    return {"success": True, "items": result_items, "total": len(result_items)}


def build_pww_txt_export(
    token: str,
    batch_id: str,
    batch_name: str,
    subject_id: str,
    subject_name: str,
    topic_id: str = "all",
    topic_name: str = "",
) -> Tuple[str, Dict[str, int]]:
    """Generates a structured .txt batch file compatible with the bot's .txt topic parser."""
    videos_res = fetch_pww_topic_items(token, batch_id, subject_id, topic_id=topic_id, mode="videos")
    notes_res = fetch_pww_topic_items(token, batch_id, subject_id, topic_id=topic_id, mode="notes")
    dpp_res = fetch_pww_topic_items(token, batch_id, subject_id, topic_id=topic_id, mode="dpp")
    dpp_v_res = fetch_pww_topic_items(token, batch_id, subject_id, topic_id=topic_id, mode="dpp_videos")

    vids = videos_res["items"] + dpp_v_res["items"]
    pdfs = notes_res["items"] + dpp_res["items"]

    lines = [
        "==========================================================",
        f"  📚 COURSE: {batch_name}",
        f"  🆔 BATCH ID: {batch_id}",
        f"  📅 EXTRACTED AT: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"  🎬 VIDEOS: {len(vids)} | 📄 PDFs: {len(pdfs)}",
        "==========================================================",
        "",
        f"📁 {subject_name}",
        "=" * (len(subject_name) + 4),
    ]
    if topic_name:
        lines.append(f"  📁 {subject_name} - {topic_name}")
        lines.append("  " + "=" * (len(subject_name) + len(topic_name) + 6))
        indent = "    "
    else:
        indent = "  "

    for title, url in vids:
        lines.append(f"{indent}🎬 {title}: {url}")
    for title, url in pdfs:
        lines.append(f"{indent}📄 {title}: {url}")

    return "\n".join(lines), {"videos": len(vids), "pdfs": len(pdfs), "total": len(vids) + len(pdfs)}


# =========================================================================
# Stream & ClearKey Resolution for /watch URLs
# =========================================================================

def resolve_pww_stream(url: str, user_id: int = 0, explicit_token: str = "") -> Dict[str, Any]:
    """
    Resolves a https://pww.sarkarkiiresult.online/watch?... link into a playable
    CloudFront MPD / HLS / YouTube URL plus Widevine clearKeys (kid:key).
    """
    params = extract_pww_watch_params(url)
    batch_id = params["batch_id"]
    subject_id = params["subject_id"]
    child_id = params["child_id"]
    url_type = params["url_type"].lower()

    if not (batch_id and subject_id and child_id):
        return {"success": False, "error": "Missing batchId, SubjectId, or ChildId in PWW URL."}

    tok = ""
    if explicit_token and explicit_token.strip().lower() not in ("no", "ok", "default"):
        if "." in explicit_token:
            tok = explicit_token.strip()
    if not tok:
        tok = get_pww_token(user_id)
    if not tok:
        return {"success": False, "error": "PWW session token missing. Please use /pww to login first."}

    s = _make_session(tok)

    # 1. Primary resolver endpoint (/api/resolve/video-url-details)
    try:
        resp = s.get(
            f"{PWW_BASE}/api/resolve/video-url-details",
            params={
                "batchId": batch_id,
                "subjectId": subject_id,
                "childId": child_id,
                "videoId": child_id,
                "type": "BATCHES",
                "videoContainerType": "DASH",
                "fresh": "1",
            },
            timeout=25,
        )
        if resp.ok:
            payload = resp.json()
            stream_url = _normalize_yt_url(
                str(
                    payload.get("directUrl")
                    or payload.get("url")
                    or payload.get("streamUrl")
                    or payload.get("rawurl")
                    or ""
                ).strip()
            )
            keys: List[str] = []
            ck_map = payload.get("clearKeys") or (payload.get("data") or {}).get("clearKeys") or {}
            if isinstance(ck_map, dict):
                for kid, key in ck_map.items():
                    if kid and key:
                        keys.append(f"{str(kid).strip()}:{str(key).strip()}")
            if not keys and payload.get("clearkey") and ":" in str(payload.get("clearkey")):
                keys.append(str(payload.get("clearkey")).strip())

            if payload.get("success") and stream_url:
                return {
                    "success": True,
                    "url": stream_url,
                    "fallback_url": "",
                    "keys": keys,
                    "media_type": "PWW Portal (CloudFront)" if "youtube" not in stream_url else "PWW YouTube",
                }
    except Exception as exc:
        logger.warning(f"PWW resolve/video-url-details error: {exc}")

    # 2. Schedule fallback (helpful for YouTube lectures)
    if url_type == "youtube":
        try:
            r_sch = s.get(
                f"{PWW_BASE}/api/Schedule?BatchId={quote_plus(batch_id)}"
                f"&SubjectId={quote_plus(subject_id)}&ContentId={quote_plus(child_id)}",
                timeout=20,
            )
            if r_sch.ok:
                d = (r_sch.json() or {}).get("data") or {}
                yt_u = _normalize_yt_url(str(d.get("url") or "").strip())
                if yt_u:
                    return {"success": True, "url": yt_u, "fallback_url": "", "keys": [], "media_type": "PWW YouTube"}
        except Exception:
            pass

    # 3. Fallback /api/get-video-url + /api/get-otp?kid=
    try:
        r2 = s.get(
            f"{PWW_BASE}/api/get-video-url",
            params={
                "batchId": batch_id,
                "subjectId": subject_id,
                "childId": child_id,
                "videoContainerType": "DASH",
            },
            timeout=25,
        )
        if r2.ok:
            p2 = r2.json() or {}
            d2 = p2.get("data") or {}
            full_url = _normalize_yt_url(f"{d2.get('url') or ''}{d2.get('signedUrl') or ''}".strip())
            if full_url:
                keys = []
                if ".mpd" in full_url.lower():
                    try:
                        mpd_txt = requests.get(full_url, timeout=15).text
                        m_kid = re.search(r'default_KID=["\']([0-9a-fA-F-]+)["\']', mpd_txt)
                        if m_kid:
                            kid_hex = m_kid.group(1).replace("-", "").lower()
                            r_otp = s.get(f"{PWW_BASE}/api/get-otp?kid={kid_hex}", timeout=15)
                            if r_otp.ok:
                                for k, v in ((r_otp.json() or {}).get("clearKeys") or {}).items():
                                    if k and v:
                                        keys.append(f"{k}:{v}")
                    except Exception as otp_exc:
                        logger.warning(f"PWW get-otp fallback error: {otp_exc}")
                return {
                    "success": True,
                    "url": full_url,
                    "fallback_url": "",
                    "keys": keys,
                    "media_type": "PWW Portal (OTP)",
                }
    except Exception as exc:
        return {"success": False, "error": f"PWW fallback error: {exc}"}

    return {"success": False, "error": "Could not resolve PWW stream URL (token expired or unauthorized)."}
