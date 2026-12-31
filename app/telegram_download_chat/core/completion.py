"""Per-chat completion status tracking and local verification."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .topics import TopicDirectories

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


def _scan_dir_files(attachments_dir: Path, *, direct: bool = False) -> Tuple[Dict[str, int], int]:
    """Return ({normalized_rel_path: size}, part_file_count) inside ``attachments_dir``."""
    files: Dict[str, int] = {}
    part_count = 0
    if not attachments_dir.is_dir():
        return files, part_count

    if direct:
        from .media import MEDIA_CATEGORY_ALIASES

        categories = {name.casefold() for names in MEDIA_CATEGORY_ALIASES.values() for name in names}

    try:
        with os.scandir(attachments_dir) as cat_entries:
            for cat_entry in cat_entries:
                if direct and cat_entry.is_file(follow_symlinks=False):
                    # Some other clients put files beside the category folders.
                    if not cat_entry.name.casefold().endswith((".part", ".part.meta")):
                        try:
                            files[os.path.normcase(cat_entry.name)] = cat_entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
                    continue
                if not cat_entry.is_dir(follow_symlinks=False):
                    continue
                cat_name = cat_entry.name
                if direct and (cat_name.casefold() not in categories or _is_link(Path(cat_entry.path))):
                    continue
                try:
                    with os.scandir(cat_entry.path) as sub_entries:
                        for fe in sub_entries:
                            if not fe.is_file(follow_symlinks=False):
                                continue
                            fname = fe.name
                            if fname.endswith(".part"):
                                # Foreign .part files remain untouched and cannot be resumed here.
                                if not direct or _has_resume_metadata(Path(fe.path)):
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


def _is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _add_topic_alias_files(
    folder: Path, topics: TopicDirectories, referenced: Set[str], disk_files: Dict[str, int],
) -> None:
    """Add references from verified siblings without opening any JSON-supplied path."""
    for alias in topics.aliases_for(folder.name):
        sibling = folder.parent / alias
        if os.path.normcase(alias) not in referenced or _is_link(sibling):
            continue
        # Partials in read-only siblings do not belong to this download.
        files, _ = _scan_dir_files(sibling, direct=True)
        prefix = os.path.normcase(f"../{alias}/")
        disk_files.update((prefix + path, size) for path, size in files.items())


def _has_resume_metadata(part: Path) -> bool:
    meta = part.with_suffix(".part.meta")
    try:
        if _is_link(meta) or meta.stat().st_size > 4096:
            return False
        data = json.loads(meta.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("id") is not None and int(data.get("size") or 0) > 0
    except (OSError, ValueError, TypeError):
        return False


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

    valid_export = isinstance(data, list) and bool(data)
    if not isinstance(data, list):
        data = []

    posts = 0
    comments = 0
    attachment_refs: List[str] = []
    expected_sizes: Dict[str, int] = {}
    parent_refs: Dict[str, str] = {}
    media_missing_no_path = 0

    for item in data:
        if not isinstance(item, dict):
            valid_export = False
            continue
        if item.get("comment_of") is not None:
            comments += 1
        elif not item.get("cited_outside_window"):
            posts += 1

        att = item.get("attachment_path")
        if isinstance(att, str) and att.strip():
            rel = os.path.normcase(att.strip().replace("\\", "/"))
            attachment_refs.append(rel)
            if rel.startswith(".." + os.sep) and rel.count(os.sep) == 2:
                parent_refs[rel] = str(item.get("id", ""))
            media = item.get("media")
            if isinstance(media, dict):
                doc = media.get("document")
                size = doc.get("size") if isinstance(doc, dict) else None
                if isinstance(size, int) and size > 0:
                    expected_sizes[rel] = size
        elif _is_serialized_media_downloadable(item.get("media")):
            media_missing_no_path += 1

    summary = {
        "valid_export": valid_export,
        "posts": posts,
        "comments": comments,
        "attachment_refs": attachment_refs,
        "expected_sizes": expected_sizes,
        "parent_refs": parent_refs,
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


def _direct_exports(
    chat_dir: Path, output_file: str, manifest: Dict[str, Any], requested_split: str,
) -> Tuple[List[Tuple[Path, List[Path]]], int]:
    """Only verify files produced by this run, never other clients' exports."""
    expected = manifest.get("options", {}).get("export_paths", [])
    folders: Dict[Path, List[Path]] = {}
    missing = 0
    output = Path(output_file)
    stem = output.stem
    split = manifest.get("effective_split", requested_split)
    if not isinstance(expected, list) or not expected:
        # The process may have stopped after writing JSON but before the manifest.
        # Never infer completion from these files alone.
        expected = []
        if split == "topics":
            with os.scandir(chat_dir) as entries:
                for entry in entries:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    folder = Path(entry.path)
                    if not _is_link(folder) and (folder / output.name).is_file():
                        expected.append(f"{entry.name}/{output.name}")
        if not expected and (chat_dir / output.name).is_file():
            split = ""
            expected = [output.name]
    for value in expected:
        rel = Path(str(value))
        # The manifest is inside a user-selected folder. Keep reads inside it.
        dated = split in ("month", "year") and re.fullmatch(re.escape(stem) + r"_\d{4}(-\d{2})?", rel.stem)
        if (
            rel.anchor or ".." in rel.parts
            or len(rel.parts) != (2 if split == "topics" else 1)
            or rel.suffix.lower() != ".json" or (rel.stem != stem and not dated)
        ):
            missing += 1
            continue
        path = chat_dir / rel
        if (path.parent != chat_dir and _is_link(path.parent)) or _is_link(path) or not path.is_file():
            missing += 1
            continue
        folders.setdefault(path.parent, []).append(path)
    return list(folders.items()), missing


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
    direct = bool(options.get("no_attachments_dir") and output_file)
    missing_exports = 0
    if direct:
        export_folders, missing_exports = _direct_exports(
            chat_dir, output_file, manifest or {}, str(options.get("split") or "")
        )
    else:
        export_folders = _collect_export_folders(chat_dir, output_file=output_file)

    partial_jsonl_count = 0
    try:
        if direct:
            partial_jsonl_count = int(Path(output_file).with_suffix(".part.jsonl").is_file())
        else:
            partial_jsonl_count = sum(1 for _ in chat_dir.glob("*.part.jsonl"))
    except OSError:
        pass

    if manifest is None and not export_folders and partial_jsonl_count == 0:
        if direct:
            return {
                "state": "not_started",
                "headline": "尚无本软件的补下载记录，开始后将核对已有文件",
                "details": [],
                "chat_dir": str(chat_dir),
            }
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
    html_count = 0
    pdf_count = 0

    seen_att_dirs: Set[Path] = set()
    topic_dirs = None
    group_index = None
    for folder, jsons in export_folders:
        att_dir = folder if direct else folder / "attachments"
        if not att_dir.is_dir():
            att_dir = folder
        disk_files, part_cnt = _scan_dir_files(att_dir, direct=direct)
        if att_dir not in seen_att_dirs:
            part_files_total += part_cnt
            seen_att_dirs.add(att_dir)

        for jp in jsons:
            s = _summarize_json_file(jp)
            if direct and not s.get("valid_export"):
                missing_exports += 1
                continue
            json_files_count += 1
            if jp.with_suffix(".txt").is_file():
                has_txt = True
            if jp.with_suffix(".html").is_file():
                html_count += 1
            if jp.with_suffix(".pdf").is_file():
                pdf_count += 1

            total_posts += s["posts"]
            total_comments += s["comments"]
            media_missing += s["media_missing_no_path"]
            # Only topic-split direct exports live one level below chat_dir.
            if direct and folder != chat_dir and folder.parent == chat_dir:
                referenced = {
                    ref.split(os.sep, 2)[1] for ref in s["attachment_refs"]
                    if ref.startswith(".." + os.sep)
                }
                if referenced:
                    if topic_dirs is None:
                        topic_dirs = TopicDirectories(chat_dir, {})
                    _add_topic_alias_files(folder, topic_dirs, referenced, disk_files)
                for ref, mid in s["parent_refs"].items():
                    if ref in disk_files:
                        continue
                    if group_index is None:
                        from .media import GroupMediaIndex

                        group_index = GroupMediaIndex(chat_dir)
                    hit = group_index.by_ref.get(ref)
                    if hit and hit[0] == mid:
                        disk_files[ref] = hit[1]
            for rel_ref in s["attachment_refs"]:
                sz = disk_files.get(rel_ref)
                expected = s.get("expected_sizes", {}).get(rel_ref) if direct else None
                if sz is not None and sz > 0 and (expected is None or sz == expected):
                    media_ok += 1
                else:
                    media_missing += 1

    # Also check top-level attachments/.part if no json folders were saved yet
    root_att = chat_dir / "attachments"
    root_att_files: Dict[str, int] = {}
    if not direct and root_att not in seen_att_dirs:
        root_att_files, root_parts = _scan_dir_files(root_att)
        part_files_total += root_parts

    issues: List[str] = []
    done_parts: List[str] = []
    has_html = html_count > 0 and (not direct or html_count == json_files_count)
    has_pdf = pdf_count > 0 and (not direct or pdf_count == json_files_count)

    if manifest and manifest.get("stopped"):
        issues.append("上次手动停止，未运行到最终收尾")
    if direct and not (manifest or {}).get("options", {}).get("export_paths"):
        issues.append("本次补下载还没有完整的核验记录")
    if direct and manifest:
        saved_id = str(manifest.get("chat_id") or "")
        if (
            target.lstrip("-").isdigit() and saved_id.lstrip("-").isdigit()
            and not _id_variants(target) & _id_variants(saved_id)
        ):
            issues.append("该目录的下载记录属于另一个聊天")
    if missing_exports:
        issues.append(f"有 {missing_exports} 份消息记录缺失或无法读取")
    if partial_jsonl_count > 0:
        issues.append(f"残留 {partial_jsonl_count} 个未收尾消息缓存 (.part.jsonl)")
    if json_files_count == 0:
        if direct:
            issues.append("尚未完成当前群组和话题的补下载")
        elif root_att_files:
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

        # The CLI derives min_date from last_days. The desktop form retains
        # the user's explicit date, which is ignored while this preset is on.
        if (not cur_days and (options.get("min_date") or "") != (prev_opts.get("min_date") or "")) or (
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
