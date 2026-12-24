"""Per-chat completion status tracking and local verification."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set, Tuple

STATUS_FILENAME = ".download_status.json"

# Bounded in-memory cache for parsed export JSON summaries:
# path_str -> (mtime_ns, size_bytes, summary_dict)
_JSON_SUMMARY_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}

_DOWNLOADABLE_MEDIA_TYPES = {
    "MessageMediaPhoto",
    "MessageMediaDocument",
    "MessageMediaContact",
    "MessageMediaGeo",
    "MessageMediaGeoLive",
    "MessageMediaVenue",
    "MessageMediaPoll",
    "MessageMediaDice",
    "MessageMediaGame",
}


def sanitize_chat_dirname(name: str) -> str:
    """Mirror ``EntitiesMixin.get_entity_name`` filesystem sanitization."""
    cleaned = re.sub(r"[^\w\-_.]", "_", (name or "").strip())
    return cleaned or "chat_history"


def _id_variants(target: str) -> Set[str]:
    t = str(target or "").strip()
    if not t:
        return set()
    variants = {t}
    if t.startswith("-100") and len(t) > 4 and t[4:].isdigit():
        variants.add(t[4:])
    elif t.lstrip("-").isdigit():
        bare = t.lstrip("-")
        variants.add(bare)
        variants.add(f"-100{bare}")
    return variants


def _is_serialized_media_downloadable(media: Any) -> bool:
    if not isinstance(media, dict):
        return False
    mtype = media.get("_", "")
    if mtype in _DOWNLOADABLE_MEDIA_TYPES:
        return True
    if mtype == "MessageMediaWebPage":
        wp = media.get("webpage")
        if isinstance(wp, dict) and wp.get("_") == "WebPage":
            return bool(wp.get("document") or wp.get("photo"))
    return False


def _scan_dir_files(attachments_dir: Path) -> Tuple[Dict[str, int], int]:
    """Return ({normalized_rel_path: size}, part_file_count) inside ``attachments_dir``."""
    files: Dict[str, int] = {}
    part_count = 0
    if not attachments_dir.is_dir():
        return files, part_count

    try:
        with os.scandir(attachments_dir) as cat_entries:
            for cat_entry in cat_entries:
                if not cat_entry.is_dir(follow_symlinks=False):
                    continue
                cat_name = cat_entry.name
                try:
                    with os.scandir(cat_entry.path) as sub_entries:
                        for fe in sub_entries:
                            if not fe.is_file(follow_symlinks=False):
                                continue
                            fname = fe.name
                            if fname.endswith(".part"):
                                part_count += 1
                                continue
                            if fname.endswith(".part.meta"):
                                continue
                            try:
                                sz = fe.stat(follow_symlinks=False).st_size
                            except OSError:
                                sz = 0
                            rel = os.path.normcase(f"{cat_name}/{fname}")
                            files[rel] = sz
                except OSError:
                    continue
    except OSError:
        pass
    return files, part_count


def _read_status_manifest(chat_dir: Path) -> Optional[Dict[str, Any]]:
    manifest = chat_dir / STATUS_FILENAME
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_download_status(
    chat_dir: Path,
    *,
    chat_id: Any,
    chat_title: str,
    stopped: bool,
    messages_total: int,
    posts_count: int,
    comments_count: int,
    options: Dict[str, Any],
    media_failed_count: int = 0,
    comment_media_failed_count: int = 0,
    effective_split: Optional[str] = None,
) -> Path:
    """Persist completion metadata for ``chat_dir`` atomically."""
    chat_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "chat_id": str(chat_id or ""),
        "chat_title": str(chat_title or ""),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stopped": bool(stopped),
        "messages_total": int(messages_total),
        "posts_count": int(posts_count),
        "comments_count": int(comments_count),
        "media_failed_count": int(media_failed_count),
        "comment_media_failed_count": int(comment_media_failed_count),
        "options": dict(options or {}),
        "effective_split": (
            effective_split
            if effective_split is not None
            else str((options or {}).get("split") or "")
        ),
    }
    target = chat_dir / STATUS_FILENAME
    tmp = chat_dir / f"{STATUS_FILENAME}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def resolve_chat_dir(
    base_downloads_dir: Path,
    chat_target: str,
    chat_name: str = "",
    output_file: str = "",
) -> Optional[Path]:
    """Locate the local directory corresponding to ``chat_target`` if it exists."""
    if output_file and output_file.strip():
        p = Path(output_file.strip()).expanduser().parent
        return p if p.is_dir() else None

    if not base_downloads_dir.is_dir():
        return None

    candidates: List[Path] = []
    if chat_name and chat_name.strip():
        candidates.append(base_downloads_dir / sanitize_chat_dirname(chat_name))
    if chat_target and chat_target.strip():
        raw = chat_target.strip().lstrip("@")
        if "//" in raw:
            raw = raw.split("?")[0].rstrip("/").split("/")[-1]
            if raw.startswith("+"):
                raw = "invite_" + raw[1:]
        candidates.append(base_downloads_dir / sanitize_chat_dirname(raw))

    for cand in candidates:
        if cand.is_dir():
            return cand

    target_variants = _id_variants(chat_target)
    if target_variants:
        try:
            with os.scandir(base_downloads_dir) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    manifest = Path(entry.path) / STATUS_FILENAME
                    if manifest.is_file():
                        data = _read_status_manifest(Path(entry.path))
                        if data and _id_variants(data.get("chat_id", "")) & target_variants:
                            return Path(entry.path)
        except OSError:
            pass

    return None


def _summarize_json_file(json_path: Path) -> Dict[str, Any]:
    """Parse or return cached per-file counts for one exported messages JSON file."""
    key = str(json_path)
    try:
        st = json_path.stat()
    except OSError:
        return {
            "posts": 0,
            "comments": 0,
            "media_ids": [],
            "attachment_refs": [],
            "media_missing_no_path": 0,
        }

    cached = _JSON_SUMMARY_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "posts": 0,
            "comments": 0,
            "media_ids": [],
            "attachment_refs": [],
            "media_missing_no_path": 0,
        }

    if not isinstance(data, list):
        data = []

    posts = 0
    comments = 0
    attachment_refs: List[str] = []
    media_missing_no_path = 0

    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("comment_of") is not None:
            comments += 1
        elif not item.get("cited_outside_window"):
            posts += 1

        att = item.get("attachment_path")
        if isinstance(att, str) and att.strip():
            attachment_refs.append(os.path.normcase(att.strip().replace("\\", "/")))
        elif _is_serialized_media_downloadable(item.get("media")):
            media_missing_no_path += 1

    summary = {
        "posts": posts,
        "comments": comments,
        "attachment_refs": attachment_refs,
        "media_missing_no_path": media_missing_no_path,
    }
    if len(_JSON_SUMMARY_CACHE) > 256:
        _JSON_SUMMARY_CACHE.clear()
    _JSON_SUMMARY_CACHE[key] = (st.st_mtime_ns, st.st_size, summary)
    return summary


def _collect_export_folders(chat_dir: Path, output_file: str = "") -> List[Tuple[Path, List[Path]]]:
    """Return list of (folder_path, [json_files]) covering flat, date-split, and topic-split."""
    folders: List[Tuple[Path, List[Path]]] = []
    if output_file and output_file.strip():
        out_p = Path(output_file.strip()).expanduser()
        stem = out_p.stem
        jsons = sorted(
            p
            for p in chat_dir.glob("*.json")
            if p.name != STATUS_FILENAME
            and (p.stem == stem or p.stem.startswith(f"{stem}_"))
        )
        if jsons:
            folders.append((chat_dir, jsons))
        try:
            with os.scandir(chat_dir) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name == "attachments":
                        continue
                    sub_dir = Path(entry.path)
                    sub_jsons = sorted(
                        p
                        for p in sub_dir.glob("*.json")
                        if p.name != STATUS_FILENAME
                        and (p.stem == stem or p.stem.startswith(f"{stem}_"))
                    )
                    if sub_jsons:
                        folders.append((sub_dir, sub_jsons))
        except OSError:
            pass
        return folders

    root_jsons = sorted(
        p
        for p in chat_dir.glob("*.json")
        if p.name != STATUS_FILENAME and not p.name.endswith(".part.meta")
    )
    if root_jsons:
        folders.append((chat_dir, root_jsons))

    # Also check one level down for --split topics folders (<topic>/messages.json)
    try:
        with os.scandir(chat_dir) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name == "attachments":
                    continue
                sub_dir = Path(entry.path)
                sub_jsons = sorted(
                    p for p in sub_dir.glob("*.json") if p.name != STATUS_FILENAME
                )
                if sub_jsons:
                    folders.append((sub_dir, sub_jsons))
    except OSError:
        pass
    return folders


def inspect_chat_completion(
    base_downloads_dir: Path,
    chat_target: str,
    options: Dict[str, Any],
    *,
    chat_name: str = "",
    output_file: str = "",
) -> Dict[str, Any]:
    """Verify locally whether all currently checked/configured items for a chat finished."""
    target = str(chat_target or "").strip()
    if not target:
        return {
            "state": "idle",
            "headline": "未选择目标（无法校验下载状态）",
            "details": [],
            "chat_dir": "",
        }

    chat_dir = resolve_chat_dir(base_downloads_dir, target, chat_name=chat_name, output_file=output_file)
    if chat_dir is None:
        return {
            "state": "not_started",
            "headline": "⏳ 本地暂无该聊天的下载记录（尚未下载过）",
            "details": [],
            "chat_dir": "",
        }

    manifest = _read_status_manifest(chat_dir)
    export_folders = _collect_export_folders(chat_dir, output_file=output_file)

    partial_jsonl_count = 0
    try:
        partial_jsonl_count = sum(1 for _ in chat_dir.glob("*.part.jsonl"))
    except OSError:
        pass

    if manifest is None and not export_folders and partial_jsonl_count == 0:
        # Check if attachments alone exist
        att_files, part_cnt = _scan_dir_files(chat_dir / "attachments")
        if not att_files and part_cnt == 0:
            return {
                "state": "not_started",
                "headline": "⏳ 本地目录为空（尚未开始下载）",
                "details": [],
                "chat_dir": str(chat_dir),
            }

    total_posts = 0
    total_comments = 0
    media_ok = 0
    media_missing = 0
    part_files_total = 0
    json_files_count = 0
    has_txt = False
    has_html = False
    has_pdf = False

    seen_att_dirs: Set[Path] = set()
    for folder, jsons in export_folders:
        att_dir = folder / "attachments"
        if not att_dir.is_dir():
            att_dir = folder
        disk_files, part_cnt = _scan_dir_files(att_dir)
        if att_dir not in seen_att_dirs:
            part_files_total += part_cnt
            seen_att_dirs.add(att_dir)

        for jp in jsons:
            json_files_count += 1
            if jp.with_suffix(".txt").is_file():
                has_txt = True
            if jp.with_suffix(".html").is_file():
                has_html = True
            if jp.with_suffix(".pdf").is_file():
                has_pdf = True

            s = _summarize_json_file(jp)
            total_posts += s["posts"]
            total_comments += s["comments"]
            media_missing += s["media_missing_no_path"]
            for rel_ref in s["attachment_refs"]:
                sz = disk_files.get(rel_ref)
                if sz is not None and sz > 0:
                    media_ok += 1
                else:
                    media_missing += 1

    # Also check top-level attachments/.part if no json folders were saved yet
    root_att = chat_dir / "attachments"
    root_att_files: Dict[str, int] = {}
    if root_att not in seen_att_dirs:
        root_att_files, root_parts = _scan_dir_files(root_att)
        part_files_total += root_parts
    else:
        root_att_files, _ = _scan_dir_files(root_att)

    issues: List[str] = []
    done_parts: List[str] = []

    if manifest and manifest.get("stopped"):
        issues.append("上次手动停止，未运行到最终收尾")
    if partial_jsonl_count > 0:
        issues.append(f"残留 {partial_jsonl_count} 个未收尾消息缓存 (.part.jsonl)")
    if json_files_count == 0:
        if root_att_files:
            issues.append(
                f"attachments 中已有 {len(root_att_files)} 个文件，但消息记录 (.json/.txt) 尚未收尾写入"
            )
        else:
            issues.append("尚未生成 messages.json / messages.txt")
    else:
        msg_label = f"消息 {total_posts:,} 贴 ✔" if has_txt else f"JSON {total_posts:,} 贴 ✔"
        done_parts.append(msg_label)

    # Check currently checked options against disk + manifest
    want_media = bool(options.get("media"))
    want_comments = bool(options.get("comments"))
    want_html = bool(options.get("html"))
    want_pdf = bool(options.get("pdf"))

    prev_opts = (manifest or {}).get("options", {}) if isinstance(manifest, dict) else {}

    if want_media:
        if part_files_total > 0:
            issues.append(f"还有 {part_files_total} 个半截断点 (.part) 未续传完")
        if media_missing > 0:
            issues.append(f"缺少/失败 {media_missing} 个媒体文件")
        if manifest and not prev_opts.get("media", False):
            issues.append("上次下载未勾选「下载媒体文件」")
        elif manifest and int(manifest.get("media_failed_count", 0)) > 0 and media_missing == 0:
            issues.append(f"上次有 {manifest['media_failed_count']} 个媒体下载失败")
        if not issues or (part_files_total == 0 and media_missing == 0 and json_files_count > 0):
            if media_ok > 0:
                done_parts.append(f"媒体 {media_ok:,} 个 ✔")
            elif root_att_files and json_files_count == 0:
                done_parts.append(f"已落盘附件 {len(root_att_files):,} 个")

    if want_comments:
        if manifest:
            if not prev_opts.get("comments", False):
                issues.append("上次下载未勾选「抓取频道评论区」")
            else:
                prev_cl = prev_opts.get("comments_limit")
                cur_cl = options.get("comments_limit")
                if prev_cl is not None and (cur_cl is None or int(cur_cl) > int(prev_cl)):
                    issues.append("单帖评论上限已调大，需重新抓取补全")
                elif int(manifest.get("comment_media_failed_count", 0)) > 0 and want_media:
                    issues.append(
                        f"有 {manifest['comment_media_failed_count']} 个评论媒体下载失败"
                    )
                else:
                    done_parts.append(f"评论 {total_comments:,} 条 ✔")
        else:
            if total_comments > 0:
                done_parts.append(f"评论 {total_comments:,} 条 ✔")
            elif json_files_count > 0:
                issues.append("旧版目录尚无评论完成记录（若需确认评论，请重跑一次）")

    if want_html:
        if has_html:
            done_parts.append("HTML ✔")
        else:
            issues.append("尚未导出 HTML")

    if want_pdf:
        if has_pdf:
            done_parts.append("PDF ✔")
        else:
            issues.append("尚未导出 PDF")

    # Compare scope options (limit / dates / filter) if manifest is present
    if manifest and not manifest.get("stopped"):
        cur_limit = int(options.get("limit") or 0)
        prev_limit = int(prev_opts.get("limit") or 0)
        if prev_limit > 0 and (cur_limit == 0 or cur_limit > prev_limit):
            issues.append(
                f"消息上限已扩大（已完 {prev_limit} -> 当前 {'不限' if cur_limit == 0 else cur_limit}）"
            )

        cur_days = int(options.get("last_days") or 0)
        prev_days = int(prev_opts.get("last_days") or 0)
        if prev_days > 0 and (cur_days == 0 or cur_days > prev_days):
            issues.append("最近天数范围已扩大")

        if (options.get("min_date") or "") != (prev_opts.get("min_date") or "") or (
            options.get("max_date") or ""
        ) != (prev_opts.get("max_date") or ""):
            issues.append("日期范围筛选已更改")

        if (options.get("subchat") or "") != (prev_opts.get("subchat") or "") or (
            options.get("user") or ""
        ) != (prev_opts.get("user") or ""):
            issues.append("子话题或发言人筛选已更改")

        cur_split = str(options.get("split") or "")
        prev_req_split = str(prev_opts.get("split") or "")
        prev_eff_split = str(manifest.get("effective_split", prev_req_split) or "")
        if cur_split != prev_req_split and cur_split != prev_eff_split:
            issues.append("拆分方式已更改")

    if issues:
        headline = f"⚠️ 尚未下载完毕：{'；'.join(issues[:3])}"
        if len(issues) > 3:
            headline += f" 等共 {len(issues)} 项"
        state = "incomplete"
    else:
        summary_txt = " · ".join(done_parts) if done_parts else "所有文件就绪"
        headline = f"✅ 该聊天已勾选内容已全部下载完毕（{summary_txt}）"
        state = "complete"

    return {
        "state": state,
        "headline": headline,
        "issues": issues,
        "done_parts": done_parts,
        "chat_dir": str(chat_dir),
        "stats": {
            "posts": total_posts,
            "comments": total_comments,
            "media_ok": media_ok,
            "media_missing": media_missing,
            "part_files": part_files_total,
            "has_html": has_html,
            "has_pdf": has_pdf,
        },
    }
