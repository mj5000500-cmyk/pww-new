import os
import re
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import requests

logger = logging.getLogger("pw_manager")

MODULES_DIR = os.path.dirname(os.path.abspath(__file__))
BOT_ROOT = os.path.abspath(os.path.join(MODULES_DIR, ".."))
PW_CACHE_DIR = os.path.join(BOT_ROOT, "pw_json_cache")
PW_PLAY_API = "https://pw.sarkarkiiresult.online/play.php"

UUID_RE = re.compile(r'/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/')


def is_pw_url(url: str) -> bool:
    """Checks whether the given URL belongs to PhysicsWallah or PW Play API."""
    if not url:
        return False
    u = url.lower().strip()
    return any(x in u for x in [
        "d1d34p8vz63oiq",
        "sec1.pw.live",
        "pw.live",
        "penpencil",
        "pw.sarkarkiiresult.online",
        "asmultiverse.site",
    ])


def is_pw_batch_json(data: Any) -> bool:
    """Checks whether a parsed JSON object matches PW batch export structure."""
    if not isinstance(data, dict):
        return False
    return isinstance(data.get("subjects"), list) and (
        isinstance(data.get("batch"), dict) or len(data.get("subjects", [])) > 0
    )


def _get_index_path(user_id: int) -> str:
    os.makedirs(PW_CACHE_DIR, exist_ok=True)
    return os.path.join(PW_CACHE_DIR, f"pw_index_{int(user_id)}.json")


def _get_latest_index_path() -> str:
    os.makedirs(PW_CACHE_DIR, exist_ok=True)
    return os.path.join(PW_CACHE_DIR, "pw_index_latest.json")


def _load_index_file(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Failed loading PW JSON index {path}: {e}")
        return {}


def save_pw_json_index(user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Indexes batchId, subjectId, childId (videoId), stream UUIDs, and token from a PW JSON file.
    Merges with existing entries so multiple batches remain searchable.
    """
    batch_info = data.get("batch") or {}
    batch_id = str(batch_info.get("id") or "").strip()
    batch_name = str(batch_info.get("name") or "PW Batch").strip()
    token = str(data.get("token") or "").strip()

    user_path = _get_index_path(user_id) if user_id else _get_latest_index_path()
    existing = _load_index_file(user_path)

    by_child_id = existing.get("by_child_id", {})
    by_uuid = existing.get("by_uuid", {})

    added_lectures = 0
    for subj in data.get("subjects", []):
        if not isinstance(subj, dict):
            continue
        subject_id = str(subj.get("subjectId") or "").strip()
        for topic in subj.get("topics", []):
            if not isinstance(topic, dict):
                continue
            for lec in topic.get("lectures", []):
                if not isinstance(lec, dict):
                    continue
                child_id = str(lec.get("videoId") or lec.get("childId") or "").strip()
                lec_url = str(lec.get("url") or "").strip()
                if not (batch_id and subject_id and child_id):
                    continue
                entry = {
                    "batchId": batch_id,
                    "subjectId": subject_id,
                    "childId": child_id,
                }
                by_child_id[child_id] = entry
                added_lectures += 1
                if lec_url:
                    m = UUID_RE.search(lec_url)
                    if m:
                        by_uuid[m.group(1).lower()] = entry

    index_payload = {
        "batch_id": batch_id,
        "batch_name": batch_name,
        "token": token or existing.get("token", ""),
        "updated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "last_added_lectures": added_lectures,
        "by_child_id": by_child_id,
        "by_uuid": by_uuid,
    }

    for target_path in {user_path, _get_latest_index_path()}:
        try:
            with open(target_path, "w", encoding="utf-8") as f:
                json.dump(index_payload, f)
        except Exception as e:
            logger.error(f"Failed writing PW JSON index {target_path}: {e}")

    return {
        "batch_id": batch_id,
        "batch_name": batch_name,
        "has_token": bool(token),
        "added_lectures": added_lectures,
        "total_indexed": len(by_child_id),
    }


def get_pw_json_status(user_id: int) -> Dict[str, Any]:
    """Returns summary info of saved PW JSON credentials for a user."""
    idx = _load_index_file(_get_index_path(user_id))
    if not idx:
        idx = _load_index_file(_get_latest_index_path())
    if not idx:
        return {"exists": False}
    return {
        "exists": True,
        "batch_id": idx.get("batch_id", ""),
        "batch_name": idx.get("batch_name", ""),
        "token": idx.get("token", ""),
        "has_token": bool(idx.get("token")),
        "child_count": len(idx.get("by_child_id", {})),
        "uuid_count": len(idx.get("by_uuid", {})),
        "updated_at": idx.get("updated_at", ""),
    }


def _get_subject_name(subj: Dict[str, Any], idx: int = 0) -> str:
    return (
        str(
            subj.get("subject")
            or subj.get("name")
            or subj.get("title")
            or f"Subject {idx + 1}"
        ).strip()
        or f"Subject {idx + 1}"
    )


def _get_topic_name(topic: Dict[str, Any], idx: int = 0) -> str:
    return (
        str(
            topic.get("name")
            or topic.get("topic")
            or topic.get("title")
            or f"Topic {idx + 1}"
        ).strip()
        or f"Topic {idx + 1}"
    )


def _collect_topic_items(
    topic: Dict[str, Any],
    batch_id: str,
    subject_id: str,
    mode: str = "all",
    seen_urls: Optional[set] = None,
) -> Tuple[List[Tuple[str, str]], int, int, int]:
    """Extracts (items, videos_count, notes_count, dpp_count) from one PW topic dict."""
    if seen_urls is None:
        seen_urls = set()

    items: List[Tuple[str, str]] = []
    videos_count = 0
    notes_count = 0
    dpp_count = 0

    if mode in ("all", "videos"):
        for lec in topic.get("lectures", []):
            if not isinstance(lec, dict):
                continue
            title = str(lec.get("title") or "Lecture").strip()
            child_id = str(lec.get("videoId") or lec.get("childId") or "").strip()
            raw_url = str(lec.get("url") or "").strip()

            if batch_id and subject_id and child_id:
                item_url = (
                    f"{PW_PLAY_API}?batchId={batch_id}"
                    f"&subjectId={subject_id}&childId={child_id}"
                )
            elif raw_url.startswith("http"):
                item_url = raw_url
            else:
                continue

            if item_url in seen_urls:
                continue
            seen_urls.add(item_url)
            items.append((title, item_url))
            videos_count += 1

    if mode in ("all", "pdfs", "notes"):
        for note in topic.get("notes", []):
            if not isinstance(note, dict):
                continue
            n_url = str(note.get("url") or "").strip()
            if not n_url.startswith("http") or n_url in seen_urls:
                continue
            seen_urls.add(n_url)
            n_title = str(note.get("name") or "Notes").strip()
            items.append((n_title, n_url))
            notes_count += 1

    if mode in ("all", "pdfs", "dpp"):
        for dpp in topic.get("dpp", []):
            if not isinstance(dpp, dict):
                continue
            d_url = str(dpp.get("url") or "").strip()
            if not d_url.startswith("http") or d_url in seen_urls:
                continue
            seen_urls.add(d_url)
            d_title = str(dpp.get("name") or "DPP").strip()
            items.append((d_title, d_url))
            dpp_count += 1

    return items, videos_count, notes_count, dpp_count


def _collect_subject_items(
    subj: Dict[str, Any],
    batch_id: str,
    mode: str = "all",
    seen_urls: Optional[set] = None,
    topic_index: Optional[int] = None,
) -> Tuple[List[Tuple[str, str]], int, int, int, str]:
    """Extracts (items, videos_count, notes_count, dpp_count, selected_topic) from one PW subject."""
    if seen_urls is None:
        seen_urls = set()

    items: List[Tuple[str, str]] = []
    videos_count = 0
    notes_count = 0
    dpp_count = 0
    selected_topic = ""
    subject_id = str(subj.get("subjectId") or "").strip()

    for t_idx, topic in enumerate(subj.get("topics", [])):
        if not isinstance(topic, dict):
            continue
        if topic_index is not None and t_idx != topic_index:
            continue
        if topic_index is not None:
            selected_topic = _get_topic_name(topic, t_idx)

        t_items, tv, tn, td = _collect_topic_items(
            topic, batch_id, subject_id, mode=mode, seen_urls=seen_urls
        )
        items.extend(t_items)
        videos_count += tv
        notes_count += tn
        dpp_count += td

    return items, videos_count, notes_count, dpp_count, selected_topic


def analyze_pw_json_subjects(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Returns per-subject and per-topic metadata & counts for interactive button navigation."""
    batch_info = data.get("batch") or {}
    batch_id = str(batch_info.get("id") or "").strip()
    subjects_out: List[Dict[str, Any]] = []

    for idx, subj in enumerate(data.get("subjects", [])):
        if not isinstance(subj, dict):
            continue
        subject_id = str(subj.get("subjectId") or "").strip()
        topics_out: List[Dict[str, Any]] = []
        sub_seen = set()
        sub_videos = 0
        sub_notes = 0
        sub_dpp = 0

        for t_idx, topic in enumerate(subj.get("topics", [])):
            if not isinstance(topic, dict):
                continue
            t_items, tv, tn, td = _collect_topic_items(topic, batch_id, subject_id, mode="all")
            if t_items:
                topics_out.append({
                    "index": t_idx,
                    "topic_id": str(topic.get("topicId") or "").strip(),
                    "name": _get_topic_name(topic, t_idx),
                    "videos": tv,
                    "notes": tn,
                    "dpp": td,
                    "pdfs": tn + td,
                    "total": len(t_items),
                })
            # Track subject-level unique counts consistently with parse_pw_json_items
            u_items, uv, un, ud = _collect_topic_items(
                topic, batch_id, subject_id, mode="all", seen_urls=sub_seen
            )
            sub_videos += uv
            sub_notes += un
            sub_dpp += ud

        sub_total = sub_videos + sub_notes + sub_dpp
        if sub_total == 0:
            continue
        subjects_out.append({
            "index": idx,
            "subject_id": subject_id,
            "name": _get_subject_name(subj, idx),
            "videos": sub_videos,
            "notes": sub_notes,
            "dpp": sub_dpp,
            "pdfs": sub_notes + sub_dpp,
            "total": sub_total,
            "topics": topics_out,
        })

    return subjects_out


def parse_pw_json_items(
    data: Dict[str, Any],
    mode: str = "all",
    subject_id: Optional[str] = None,
    subject_index: Optional[int] = None,
    topic_index: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Extracts downloadable items (lectures, notes, DPPs) from a PW batch JSON.
    mode: 'all' | 'videos' | 'pdfs' | 'notes' | 'dpp'
    Optionally filtered by subject_index / subject_id and topic_index.
    """
    batch_info = data.get("batch") or {}
    batch_id = str(batch_info.get("id") or "").strip()
    batch_name = str(batch_info.get("name") or "PW_Batch").strip()
    token = str(data.get("token") or "").strip()

    items: List[Tuple[str, str]] = []
    videos_count = 0
    notes_count = 0
    dpp_count = 0
    seen_urls = set()
    selected_subject = ""
    selected_topic = ""

    for idx, subj in enumerate(data.get("subjects", [])):
        if not isinstance(subj, dict):
            continue
        s_id = str(subj.get("subjectId") or "").strip()
        if subject_index is not None and idx != subject_index:
            continue
        if subject_id and s_id != subject_id:
            continue
        if subject_index is not None or subject_id:
            selected_subject = _get_subject_name(subj, idx)

        sub_items, v_cnt, n_cnt, d_cnt, t_name = _collect_subject_items(
            subj, batch_id, mode=mode, seen_urls=seen_urls, topic_index=topic_index
        )
        if t_name:
            selected_topic = t_name
        items.extend(sub_items)
        videos_count += v_cnt
        notes_count += n_cnt
        dpp_count += d_cnt

    return {
        "success": True,
        "batch_id": batch_id,
        "batch_name": batch_name,
        "selected_subject": selected_subject,
        "selected_topic": selected_topic,
        "token": token,
        "items": items,
        "stats": {
            "videos": videos_count,
            "notes": notes_count,
            "dpp": dpp_count,
            "pdfs": notes_count + dpp_count,
            "total": len(items),
        },
    }


def extract_pw_params(url: str, user_id: int = 0) -> Tuple[str, str, str]:
    """
    Extracts (batchId, subjectId, childId) from URL parameters and/or saved PW JSON index.
    Supports both '?batchId=...&subjectId=...&childId=...' and '.txt' '&parentId=...&childId=...' formats,
    as well as raw CloudFront UUID lookups against the saved JSON index.
    """
    params_found: Dict[str, str] = {}
    for key, val in re.findall(
        r'(?:[?&])(batchId|parentId|subjectId|childId|videoId)=([^&\s]+)',
        url or "",
        flags=re.IGNORECASE,
    ):
        params_found[key.lower()] = val.strip()

    batch_id = params_found.get("batchid") or params_found.get("parentid") or ""
    subject_id = params_found.get("subjectid") or ""
    child_id = params_found.get("childid") or params_found.get("videoid") or ""

    if batch_id and subject_id and child_id:
        return batch_id, subject_id, child_id

    # Lookup missing credentials from cached PW JSON index
    candidate_paths = []
    if user_id:
        candidate_paths.append(_get_index_path(user_id))
    candidate_paths.append(_get_latest_index_path())

    uuid_match = UUID_RE.search(url or "")
    stream_uuid = uuid_match.group(1).lower() if uuid_match else ""

    for p in candidate_paths:
        idx = _load_index_file(p)
        if not idx:
            continue
        by_child = idx.get("by_child_id", {})
        by_uuid = idx.get("by_uuid", {})

        entry = None
        if child_id and child_id in by_child:
            entry = by_child[child_id]
        elif stream_uuid and stream_uuid in by_uuid:
            entry = by_uuid[stream_uuid]

        if entry:
            batch_id = batch_id or entry.get("batchId", "")
            subject_id = subject_id or entry.get("subjectId", "")
            child_id = child_id or entry.get("childId", "")
            if batch_id and subject_id and child_id:
                return batch_id, subject_id, child_id

    return batch_id, subject_id, child_id


def resolve_pw_play_api(url: str, user_id: int = 0) -> Dict[str, Any]:
    """
    Calls https://pw.sarkarkiiresult.online/play.php?batchId=...&subjectId=...&childId=...
    and extracts the playable signed URL + Widevine clearKeys (kid:key).
    """
    batch_id, subject_id, child_id = extract_pw_params(url, user_id=user_id)
    if not (batch_id and subject_id and child_id):
        return {
            "success": False,
            "error": "Missing batchId/subjectId/childId (upload PW JSON file first to bind credentials)",
        }

    try:
        resp = requests.get(
            PW_PLAY_API,
            params={
                "batchId": batch_id,
                "subjectId": subject_id,
                "childId": child_id,
            },
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as err:
        return {"success": False, "error": f"PW Play API request failed: {err}"}

    if not isinstance(payload, dict) or not payload.get("success"):
        err_msg = payload.get("error") or payload.get("message") if isinstance(payload, dict) else "Invalid response"
        return {"success": False, "error": f"PW Play API returned error: {err_msg}"}

    data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    # Prefer fast direct CloudFront URL (directUrl/signedUrl), keeping proxy 'url' as fallback
    primary_url = (
        payload.get("directUrl")
        or payload.get("signedUrl")
        or data_obj.get("directUrl")
        or data_obj.get("signedUrl")
        or payload.get("url")
        or data_obj.get("url")
        or ""
    ).strip()

    fallback_url = (
        payload.get("url")
        or data_obj.get("url")
        or payload.get("signedUrl")
        or data_obj.get("signedUrl")
        or ""
    ).strip()

    if not primary_url:
        return {"success": False, "error": "PW Play API returned empty stream URL"}

    # Normalize YouTube embed URLs returned by play.php so yt-dlp downloads cleanly
    if "youtube.com/embed/" in primary_url.lower():
        yt_m = re.search(r'youtube\.com/embed/([a-zA-Z0-9_-]+)', primary_url)
        if yt_m:
            primary_url = f"https://www.youtube.com/watch?v={yt_m.group(1)}"
    if "youtube.com/embed/" in fallback_url.lower():
        yt_m = re.search(r'youtube\.com/embed/([a-zA-Z0-9_-]+)', fallback_url)
        if yt_m:
            fallback_url = f"https://www.youtube.com/watch?v={yt_m.group(1)}"

    # Extract clearKeys -> ["kid:key", ...]
    keys: List[str] = []
    clear_keys = data_obj.get("clearKeys") or payload.get("clearKeys") or {}
    if isinstance(clear_keys, dict):
        for kid, key in clear_keys.items():
            if kid and key:
                keys.append(f"{str(kid).strip()}:{str(key).strip()}")

    return {
        "success": True,
        "url": primary_url,
        "fallback_url": fallback_url if fallback_url != primary_url else "",
        "keys": keys,
        "batch_id": batch_id,
        "subject_id": subject_id,
        "child_id": child_id,
    }
