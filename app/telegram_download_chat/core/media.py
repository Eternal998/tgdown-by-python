"""Media download functionality for Telegram messages."""

import asyncio
from collections import deque
import errno
from functools import lru_cache
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from telethon.errors import FileReferenceExpiredError, FloodWaitError
from telethon.tl.types import (
    Document,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    GeoPoint,
    MessageMediaContact,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaGame,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaVenue,
    MessageMediaWebPage,
    Photo,
    WebPage,
)

from .fast_download import FastDownloadStalled, ParallelTransferrer
from .fast_download import download_file as fast_download_file
from .progress import emit_progress

# ---------------------------------------------------------------------------
# Category constants — these become the subdirectory names under attachments/
# ---------------------------------------------------------------------------
_CAT_IMAGES = "images"
_CAT_VIDEOS = "videos"
_CAT_AUDIO = "audio"
_CAT_STICKERS = "stickers"
_CAT_DOCUMENTS = "documents"
_CAT_ARCHIVES = "archives"
_CAT_CONTACTS = "contacts"
_CAT_LOCATIONS = "locations"
_CAT_POLLS = "polls"
_CAT_OTHER = "other"

# Reuse other exporters' directory names, preserving spelling in attachment_path.
MEDIA_CATEGORY_ALIASES: Dict[str, Tuple[str, ...]] = {
    _CAT_IMAGES: ("images", "photos", "pictures", "image", "photo", "图片", "照片", "图像"),
    _CAT_VIDEOS: ("videos", "video", "视频"),
    _CAT_AUDIO: ("audio", "audios", "music", "音频", "音乐"),
    _CAT_STICKERS: ("stickers", "sticker", "贴纸", "表情包"),
    _CAT_DOCUMENTS: ("documents", "files", "document", "文档", "文件"),
    _CAT_ARCHIVES: ("archives", "archive", "压缩包"),
    _CAT_CONTACTS: ("contacts", "联系人"),
    _CAT_LOCATIONS: ("locations", "位置"),
    _CAT_POLLS: ("polls", "投票"),
    _CAT_OTHER: ("other", "others", "其他", "其它"),
}

_ARCHIVE_MIMES = {
    "application/zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/x-rar",
    "application/x-7z-compressed",
    "application/x-bzip2",
    "application/gzip",
    "application/x-tar",
}

_DOCUMENT_MIMES = {
    "application/pdf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/epub+zip",
    "application/x-mobipocket-ebook",
    "application/json",
    "application/xml",
}

_MIME_TO_EXT = {
    # Images
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/tiff": ".tiff",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/avif": ".avif",
    "image/jxl": ".jxl",
    "image/x-icon": ".ico",
    # Video
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/x-flv": ".flv",
    "video/x-ms-wmv": ".wmv",
    "video/3gpp": ".3gp",
    "video/3gpp2": ".3g2",
    "video/ogg": ".ogv",
    "video/mpeg": ".mpg",
    # Audio
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/x-aac": ".aac",
    "audio/x-wav": ".wav",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/opus": ".opus",
    "audio/webm": ".weba",
    "audio/amr": ".amr",
    # Documents / text
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/html": ".html",
    "text/css": ".css",
    "text/javascript": ".js",
    "application/javascript": ".js",
    "application/json": ".json",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "text/markdown": ".md",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
    "application/rtf": ".rtf",
    # Microsoft Office
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    # OpenDocument
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.oasis.opendocument.presentation": ".odp",
    # E-books
    "application/epub+zip": ".epub",
    "application/x-mobipocket-ebook": ".mobi",
    # Archives
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/x-rar-compressed": ".rar",
    "application/x-rar": ".rar",
    "application/x-7z-compressed": ".7z",
    "application/x-bzip2": ".bz2",
    "application/gzip": ".gz",
    "application/x-tar": ".tar",
    # Executables / packages
    "application/vnd.android.package-archive": ".apk",
    "application/x-apple-diskimage": ".dmg",
    "application/x-ms-dos-executable": ".exe",
    "application/x-sh": ".sh",
    # Telegram-specific
    "application/x-tgsticker": ".tgs",
    # Database
    "application/x-sqlite3": ".db",
}


_BYTES_PER_MB = 1024 * 1024


# CLI exit code: every chat was saved, but some --media files were not downloaded.
EXIT_MEDIA_FAILED = 3


@dataclass
class MediaStats:
    """Counters accumulated over a single ``--media`` download run.

    Surfaced after a run so the CLI and GUI can show a summary: how many files
    were downloaded vs. reused from a previous run (cached), how fast, and how
    many needed a retry (expired file-reference refetch or fast-download
    fallback) or failed outright.
    """

    downloaded_files: int = 0
    downloaded_bytes: int = 0
    cached_files: int = 0
    cached_bytes: int = 0
    failed_files: int = 0
    # Files that needed a retry, broken down by cause.
    expired_reference_retries: int = 0
    fast_download_fallbacks: int = 0
    # Wall-clock seconds spanning the actual downloads (first start to last
    # finish); excludes cached-file checks and text-only messages.
    elapsed_seconds: float = 0.0

    @property
    def total_files(self) -> int:
        """All media files present after the run (downloaded + cached)."""
        return self.downloaded_files + self.cached_files

    @property
    def total_bytes(self) -> int:
        """Total bytes across downloaded and cached files."""
        return self.downloaded_bytes + self.cached_bytes

    @property
    def speed_mbps(self) -> float:
        """Average download speed in MB/s.

        Counts only actually-downloaded bytes over the actual-download elapsed
        window; cached files contribute to neither the numerator nor the basis.
        """
        if self.elapsed_seconds <= 0 or self.downloaded_bytes <= 0:
            return 0.0
        return (self.downloaded_bytes / _BYTES_PER_MB) / self.elapsed_seconds

    def to_event(self) -> Dict[str, Any]:
        """A JSON-serializable summary event for structured progress."""
        return {
            "type": "media_summary",
            "total_files": self.total_files,
            "downloaded_files": self.downloaded_files,
            "downloaded_bytes": self.downloaded_bytes,
            "cached_files": self.cached_files,
            "cached_bytes": self.cached_bytes,
            "total_bytes": self.total_bytes,
            "failed_files": self.failed_files,
            "expired_reference_retries": self.expired_reference_retries,
            "fast_download_fallbacks": self.fast_download_fallbacks,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "speed_mbps": round(self.speed_mbps, 3),
        }

    def summary_line(self) -> str:
        """A concise human-readable one-to-three line summary."""
        total_mb = self.total_bytes / _BYTES_PER_MB
        lines = [
            f"Media summary: {self.total_files} files, {total_mb:.1f} MB "
            f"({self.downloaded_files} downloaded, {self.cached_files} cached)"
        ]
        if self.downloaded_bytes > 0 and self.elapsed_seconds > 0:
            lines.append(f"Average speed: {self.speed_mbps:.2f} MB/s")
        if (
            self.expired_reference_retries
            or self.fast_download_fallbacks
            or self.failed_files
        ):
            lines.append(
                "Retries: "
                f"{self.expired_reference_retries} expired-reference, "
                f"{self.fast_download_fallbacks} fast-download fallback; "
                f"{self.failed_files} failed"
            )
        return "\n".join(lines)


def relative_attachment_path(path: Path, attachments_dir: Path) -> str:
    """Return ``path`` relative to ``attachments_dir``, with forward slashes.

    Both sides are resolved first, so an absolute ``path`` and a relative
    ``attachments_dir`` still relativize. Returns ``path`` unchanged when it
    lies outside ``attachments_dir``.
    """
    try:
        relative = Path(path).resolve().relative_to(Path(attachments_dir).resolve())
    except (OSError, ValueError):
        return str(path).replace("\\", "/")
    return str(relative).replace("\\", "/")


# Normalized extension aliases so files saved as .jpeg/.jpe/.m4v by other tools match.
_EXT_ALIASES: Dict[str, str] = {
    ".jpeg": ".jpg",
    ".jpe": ".jpg",
    ".m4v": ".mp4",
}
_EXT_VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".wmv", ".ts", ".m4v"}
_EXT_IMAGE = {".jpg", ".jpeg", ".jpe", ".png", ".webp", ".gif", ".bmp", ".heic", ".avif"}
_EXT_AUDIO = {".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav", ".aac", ".wma"}
_SKIP_IGNORED_SUFFIXES = (
    ".part", ".part.meta", ".part.jsonl", ".tmp", ".temp", ".partial", ".crdownload",
    ".download", ".aria2", ".td", ".!qb", ".session", ".session-journal",
)
_SKIP_IGNORED_NAMES = {
    "desktop.ini",
    "thumbs.db",
    ".ds_store",
    ".download_status.json",
}
_LEADING_MSG_ID_RE = re.compile(r"^(\d{1,12})(?:[_\-\s.]|$)")
# Third-party exports use <original>_<message id>_<32 hex digits>.<extension>.
# The original name may itself start with digits. The trailing ID wins.
_EXPORT_MSG_ID_RE = re.compile(r"_([0-9]{1,12})_[a-f0-9]{32}\.[^.]+$")
_MARKED_MSG_ID_RE = re.compile(r"(?:^|[\s_-])(?:\[(\d{1,12})\]|msg[_-](\d{1,12}))(?:[\s_.-]|$)")
_MEDIA_ID_RE = re.compile(r"(?<!\d)\d{13,20}(?!\d)")
_EXPORT_NAME_RE = re.compile(
    r"(?:tgdown_)?messages(?:_subchat_\d+|_unread)?(?:_keywords)?\.(?:json|txt|html|pdf)"
)
_is_junction = getattr(os.path, "isjunction", lambda path: False)
# Minimum exact byte size for extension+size fallback matching (avoids tiny icon collisions).
_SIZE_EXT_MATCH_MIN_BYTES = 64 * 1024


def _norm_ext(name_or_path: str) -> str:
    ext = Path(name_or_path).suffix.lower()
    return _EXT_ALIASES.get(ext, ext)


def _should_ignore_scan_file(name: str) -> bool:
    low = name.lower()
    if low in _SKIP_IGNORED_NAMES or _EXPORT_NAME_RE.fullmatch(low):
        return True
    return low.endswith(_SKIP_IGNORED_SUFFIXES)


def _iter_dir_files(
    roots: List[Path],
    *,
    max_depth: int = 10,
) -> Any:
    """Recursively yield ``(Path, size_bytes)`` for non-empty regular files under ``roots``."""
    visited_dirs: Set[Tuple[int, int]] = set()
    for root in roots:
        if not root or not root.is_dir():
            continue
        stack: List[Tuple[Path, int]] = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            try:
                st_dir = cur.stat()
                key = (st_dir.st_dev, st_dir.st_ino)
                # Some Windows network drives report a zero inode for every folder.
                if st_dir.st_ino:
                    if key in visited_dirs:
                        continue
                    visited_dirs.add(key)
            except OSError:
                continue
            try:
                # aria2 may preallocate the entire final file while a .aria2
                # control file still exists. Collect names in one pass even on SMB.
                unfinished = set()
                candidates = []
                with os.scandir(cur) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if depth < max_depth and not _is_junction(entry.path):
                                    stack.append((Path(entry.path), depth + 1))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if entry.name.lower().endswith(".aria2"):
                                unfinished.add(os.path.normcase(entry.name[:-6]))
                                continue
                            if _should_ignore_scan_file(entry.name):
                                continue
                            sz = entry.stat(follow_symlinks=False).st_size
                            if sz > 0:
                                candidates.append((Path(entry.path), sz))
                        except OSError:
                            continue
                for fp, size in candidates:
                    if not unfinished or os.path.normcase(fp.name) not in unfinished:
                        yield fp, size
            except OSError:
                continue


def scan_folder_summary(root: Path, *, max_depth: int = 10) -> Dict[str, Any]:
    """Summarize all existing non-empty media/document files under ``root``."""
    total_files = 0
    total_bytes = 0
    videos = 0
    images = 0
    audios = 0
    others = 0
    for fp, sz in _iter_dir_files([root], max_depth=max_depth):
        total_files += 1
        total_bytes += sz
        ext = _norm_ext(fp.name)
        if ext in _EXT_VIDEO:
            videos += 1
        elif ext in _EXT_IMAGE:
            images += 1
        elif ext in _EXT_AUDIO:
            audios += 1
        else:
            others += 1
    return {
        "path": str(root),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "videos": videos,
        "images": images,
        "audios": audios,
        "others": others,
    }


def _category_folders(root: Path) -> Dict[str, str]:
    """Find existing type folders without following links into other topics or drives."""
    names = {name for aliases in MEDIA_CATEGORY_ALIASES.values() for name in aliases}
    found = {}
    if root.is_dir():
        with os.scandir(root) as entries:
            for entry in entries:
                key = entry.name.casefold()
                if (
                    key in names
                    and entry.is_dir(follow_symlinks=False)
                    and not _is_junction(entry.path)
                ):
                    found[key] = entry.name
    return found


def _library_filename(filename: str) -> str:
    """Avoid Windows alternate streams and invalid or aliased path components."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).rstrip(" .") or "media"


class GroupMediaIndex:
    """Index flat, tagged files once for forums with mixed export layouts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.by_key: Dict[Tuple[str, int, str], Path] = {}
        self.by_ref: Dict[str, Tuple[str, int]] = {}
        self.document_exts: Set[str] = set()
        categories = _category_folders(root)
        folders = [root / name for name in categories.values()]
        for file, size in _iter_dir_files(folders, max_depth=0):
            match = _EXPORT_MSG_ID_RE.search(file.name.lower())
            if not match:
                continue
            ext = _norm_ext(file.name)
            self.by_key.setdefault((match[1], size, ext), file)
            ref = "../" + file.relative_to(root).as_posix()
            self.by_ref[os.path.normcase(ref)] = (match[1], size)
            if file.parent.name.casefold() in MEDIA_CATEGORY_ALIASES[_CAT_DOCUMENTS]:
                self.document_exts.add(ext)


class ExternalMediaIndex:
    """In-memory index of files downloaded by other tools or stored in custom folders.

    Matches Telegram messages safely across naming conventions:
    1. ``<msg_id>_<filename>`` (case-insensitive)
    2. Exact original filename + exact byte size
    3. Marked, leading or tagged message ID with matching size and extension in place
    4. Exact byte size + normalized extension (for files >= 64 KiB renamed by other tools)
    5. Unique exact filename match when Telegram does not supply a file size
    """

    def __init__(
        self, roots: List[Path], *, max_depth: int = 10, in_place: bool = False,
        topic_aliases: Tuple[Path, ...] = (),
        group_index: Optional[GroupMediaIndex] = None,
    ) -> None:
        self.roots = [Path(r) for r in roots if r]
        self.in_place = in_place
        self.topic_aliases = topic_aliases
        self.group_index = group_index
        self.matched_aliases: Dict[str, Path] = {}
        self.category_dirs: Dict[str, str] = {}
        scan_roots = self.roots
        if in_place:
            # The only write destination is the primary topic. Other names
            # for the same ID come from TopicDirectories, never from JSON.
            root, = self.roots
            if group_index and group_index.root != root.parent:
                raise ValueError("群组索引与当前话题目录不匹配")
            found = _category_folders(root)
            scan_roots = [root, *(root / name for name in found.values())]
            for alias in topic_aliases:
                if alias.parent != root.parent or alias.is_symlink() or _is_junction(alias):
                    continue
                alias_dirs = _category_folders(alias)
                scan_roots.extend([alias, *(alias / name for name in alias_dirs.values())])
            self.category_dirs = {
                cat: next((found[n] for n in aliases if n in found), cat)
                for cat, aliases in MEDIA_CATEGORY_ALIASES.items()
            }
            self.has_archive_dir = any(n in found for n in MEDIA_CATEGORY_ALIASES[_CAT_ARCHIVES])
            max_depth = 0
        self.total_files = 0
        self.total_bytes = 0
        self._by_name_size: Dict[Tuple[str, int], Path] = {}
        self._by_name: Dict[str, List[Tuple[int, Path]]] = {}
        self._by_size_ext: Dict[Tuple[int, str], Path] = {}
        self._by_msg_id: Dict[str, List[Tuple[str, int, Path]]] = {}
        self._by_media_id: Dict[Tuple[str, int, str], Path] = {}

        for fp, sz in _iter_dir_files(scan_roots, max_depth=max_depth):
            self.total_files += 1
            self.total_bytes += sz
            low = fp.name.lower()
            ext = _norm_ext(low)
            self._by_name_size.setdefault((low, sz), fp)
            self._by_name.setdefault(low, []).append((sz, fp))
            if not in_place and sz >= _SIZE_EXT_MATCH_MIN_BYTES and ext:
                self._by_size_ext.setdefault((sz, ext), fp)
            m = _EXPORT_MSG_ID_RE.search(low) if in_place else None
            m = m or _LEADING_MSG_ID_RE.match(low)
            if m:
                self._by_msg_id.setdefault(m.group(1), []).append((low, sz, fp))
            elif in_place and (marked := _MARKED_MSG_ID_RE.search(low)):
                self._by_msg_id.setdefault(marked[1] or marked[2], []).append((low, sz, fp))
            if in_place:
                for media_id in _MEDIA_ID_RE.findall(low):
                    self._by_media_id.setdefault((media_id, sz, ext), fp)

    def attachment_ref(self, path: Path) -> str:
        """Record only actual alias hits for the current HTML/PDF export."""
        root, = self.roots
        if path.is_relative_to(root):
            return path.relative_to(root).as_posix()
        ref = "../" + path.relative_to(root.parent).as_posix()
        in_group = self.group_index and os.path.normcase(ref) in self.group_index.by_ref
        if not in_group and not any(path.is_relative_to(alias) for alias in self.topic_aliases):
            raise ValueError(f"文件不在当前话题目录内：{path}")
        self.matched_aliases[ref] = path
        return ref

    def match(
        self, msg_id: str, filename: str, est_size: int, *, media_id: Optional[int] = None
    ) -> Optional[Tuple[Path, int, str]]:
        """Return ``(path, size, reason)`` if a local file matches, else ``None``."""
        fname_low = (filename or "").lower()
        if self.in_place and fname_low:
            fname_low = _library_filename(fname_low)
        ext = _norm_ext(fname_low)
        mid = str(msg_id or "").strip()

        # 1. Exact <msg_id>_<filename> (from this tool or compatible exports)
        if mid and fname_low:
            key = f"{mid}_{fname_low}"
            for sz, fp in self._by_name.get(key, ()):
                if sz > 0 and (est_size <= 0 or sz == est_size):
                    return fp, sz, "id_name"

        # 2. Exact original filename + exact byte size (works across most tools)
        if fname_low and est_size > 0:
            fp = self._by_name_size.get((fname_low, est_size))
            if fp is not None:
                return fp, est_size, "name_size"

        # 3. Recognized <msg_id> with matching byte size or filename suffix
        if mid:
            entries = self._by_msg_id.get(mid, ())
            if est_size > 0:
                for _low, sz, fp in entries:
                    if sz == est_size:
                        f_ext = _norm_ext(_low)
                        if f_ext == ext or (not self.in_place and (not ext or not f_ext)):
                            return fp, sz, "id_size"
            if fname_low and est_size <= 0:
                for low, sz, fp in entries:
                    if (
                        low == fname_low
                        or low.endswith(f"_{fname_low}")
                        or low.endswith(f" - {fname_low}")
                        or low.endswith(f" {fname_low}")
                    ):
                        if sz > 0:
                            return fp, sz, "id_suffix"

        # In a shared output folder, neither size + extension alone nor an
        # unverified original name are sufficient to call a download complete.
        if self.in_place:
            if media_id and est_size > 0 and ext:
                # Another client may export as photo_<telegram_id>.jpeg or
                # append the document ID to a human-readable file name.
                fp = self._by_media_id.get((str(media_id), est_size, ext))
                if fp is not None:
                    return fp, est_size, "media_id_size"
            if self.group_index and mid and est_size > 0 and ext:
                # The group root may contain messages filed before the other
                # client knew their topic. Never reuse by filename alone here.
                fp = self.group_index.by_key.get((mid, est_size, ext))
                if fp is not None:
                    return fp, est_size, "group_id_size"
            return None

        # 4. Exact byte size + normalized extension (>= 64 KiB) for renamed media
        if est_size >= _SIZE_EXT_MATCH_MIN_BYTES and ext:
            fp = self._by_size_ext.get((est_size, ext))
            if fp is not None:
                return fp, est_size, "size_ext"

        # 5. Unique exact filename fallback when Telegram reports no size
        if fname_low and est_size <= 0:
            matches = self._by_name.get(fname_low, ())
            if len(matches) == 1 and matches[0][0] > 0:
                return matches[0][1], matches[0][0], "name_only"

        return None


def _shared_download_target(path: Path, media_id: Optional[int], size: Optional[int]) -> Path:
    """Keep conflicting files and foreign partials intact in an imported library."""
    if path.parent.is_symlink() or _is_junction(path.parent):
        raise OSError(f"拒绝写入链接指向的分类目录: {path.parent}")
    for counter in range(1000):
        candidate = path if not counter else path.with_name(
            f"{path.stem} (补下载 {counter}){path.suffix}"
        )
        if os.path.lexists(str(candidate) + ".aria2"):
            continue
        if os.path.lexists(candidate):
            # A file may have appeared since the scan or in a previous pass.
            if not candidate.is_symlink() and candidate.is_file():
                actual = candidate.stat().st_size
                if actual > 0 and (not size or actual == size):
                    return candidate
            continue
        part = candidate.with_name(candidate.name + ".part")
        meta = candidate.with_name(candidate.name + ".part.meta")
        if not os.path.lexists(part) and not os.path.lexists(meta):
            return candidate
        # Never send an unrecognized partial into the legacy cleanup path.
        if not media_id or not size or meta.is_symlink() or part.is_symlink():
            continue
        try:
            if not part.is_file() or part.stat().st_size > size or meta.stat().st_size > 4096:
                continue
            data = json.loads(meta.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id") == media_id and data.get("size") == size:
                return candidate
        except (OSError, ValueError):
            continue
    raise FileExistsError(f"无法为文件找到空闲名称: {path}")


class _PublishError(OSError):
    """A transfer retry would discard the part on a local publish failure."""


@lru_cache(maxsize=1)
def _linux_renameat2():
    """Look up the libc wrapper lazily so other platforms need no native API."""
    if sys.platform != "linux":
        return None
    try:
        import ctypes

        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except (ImportError, AttributeError, OSError):
        return None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    return rename


def _publish_posix(source: Path, target: Path) -> None:
    """Atomically claim the final name without replacing another client's file."""
    rename = _linux_renameat2()
    if rename is not None:
        import ctypes

        # Linux AT_FDCWD and RENAME_NOREPLACE. No hard-link support needed.
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM):
            raise OSError(error, os.strerror(error), target)
    # link() is exclusive too. Never fall back to a replacing POSIX rename.
    os.link(source, target)
    source.unlink()


class MediaMixin:
    """Mixin class for downloading media from Telegram messages."""

    _media_failures: Dict[Tuple[str, bool], Dict[str, Any]]

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def get_filename(self, media: Any) -> Optional[str]:
        """Return a filename for the given media object, or None if not downloadable."""
        if isinstance(media, MessageMediaPhoto):
            photo = media.photo
            if isinstance(photo, Photo):
                return f"{photo.id}.jpg"

        elif isinstance(media, MessageMediaDocument):
            doc = media.document
            if isinstance(doc, Document):
                for attr in doc.attributes:
                    if isinstance(attr, DocumentAttributeFilename):
                        # Sanitize: strip path components to prevent traversal
                        return Path(attr.file_name).name or f"{doc.id}.bin"
                return f"{doc.id}{self._get_extension_from_mime(doc.mime_type)}"

        elif isinstance(media, MessageMediaWebPage):
            webpage = media.webpage
            if isinstance(webpage, WebPage):
                if webpage.document and isinstance(webpage.document, Document):
                    doc = webpage.document
                    for attr in doc.attributes:
                        if isinstance(attr, DocumentAttributeFilename):
                            return Path(attr.file_name).name or f"{doc.id}.bin"
                    return f"{doc.id}{self._get_extension_from_mime(doc.mime_type)}"
                elif webpage.photo and isinstance(webpage.photo, Photo):
                    return f"{webpage.photo.id}.jpg"
            return None

        elif isinstance(media, MessageMediaContact):
            identifier = media.user_id or media.phone_number or "unknown"
            return f"contact_{identifier}.vcf"

        elif isinstance(media, MessageMediaGeo):
            geo = media.geo
            if isinstance(geo, GeoPoint):
                return f"location_{geo.lat:.6f}_{geo.long:.6f}.json"
            return None

        elif isinstance(media, MessageMediaGeoLive):
            geo = media.geo
            if isinstance(geo, GeoPoint):
                return f"live_location_{geo.lat:.6f}_{geo.long:.6f}.json"
            return None

        elif isinstance(media, MessageMediaVenue):
            vid = getattr(media, "venue_id", None) or "unknown"
            return f"venue_{vid}.json"

        elif isinstance(media, MessageMediaPoll):
            poll_id = getattr(media.poll, "id", "unknown")
            return f"poll_{poll_id}.json"

        elif isinstance(media, MessageMediaDice):
            char = media.emoticon[0] if media.emoticon else "unknown"
            return (
                f"dice_{ord(char):x}_{media.value}.json"
                if char != "unknown"
                else f"dice_unknown_{media.value}.json"
            )

        elif isinstance(media, MessageMediaGame):
            game_id = getattr(media.game, "id", "unknown")
            return f"game_{game_id}.json"

        return None

    def get_predicted_attachment_path(
        self,
        media: Any,
        message_id: str,
        attachments_dir: Path,
    ) -> Optional[str]:
        """Return the relative path (from attachments_dir) where media will be saved.

        Structure: <category>/<message_id>_<filename>
        """
        filename = self.get_filename(media)
        if not filename:
            return None
        category = self._get_media_category(media)
        return f"{category}/{message_id}_{filename}"

    # ------------------------------------------------------------------
    # Download methods
    # ------------------------------------------------------------------

    async def download_message_media(
        self,
        message: Any,
        attachments_dir: Path,
    ) -> Optional[Path]:
        """Download media from a single message into a category subdirectory.

        Directory structure: attachments_dir/<category>/<message_id>_<filename>

        Returns the path to the saved file, or None on failure/skip.
        """
        media = getattr(message, "media", None) or (
            message.get("media") if isinstance(message, dict) else None
        )
        if not media:
            return None

        filename = self.get_filename(media)
        if not filename:
            return None

        message_id = str(
            getattr(message, "id", None)
            or (message.get("id") if isinstance(message, dict) else None)
            or ""
        )
        if not message_id:
            return None

        category = self._get_media_category(media)
        index = getattr(self, "_external_media_index", None)
        shared = (
            isinstance(index, ExternalMediaIndex)
            and index.in_place and index.roots == [attachments_dir]
        )
        if shared:
            # Some clients store archives under documents even in a new topic.
            if (
                category in (_CAT_ARCHIVES, _CAT_OTHER) and index.group_index
                and not index.has_archive_dir and _norm_ext(filename) in index.group_index.document_exts
            ):
                category = _CAT_DOCUMENTS
            category = index.category_dirs.get(category, category)
            filename = _library_filename(filename)
        download_to = attachments_dir / category / f"{message_id}_{filename}"
        if shared:
            obj, size = self._extract_binary_object(media)
            target = _shared_download_target(download_to, getattr(obj, "id", None), size)
            if target != download_to:
                self.logger.info("保留同名文件或临时文件，改用 %s", target.name)
            download_to = target

        # Skip if already downloaded from a previous run (ignore empty 0-byte files)
        if download_to.exists() and download_to.stat().st_size > 0:
            self.logger.debug(f"Skipping already-downloaded: {download_to}")
            self._record_cached(download_to)
            return download_to

        download_to.parent.mkdir(parents=True, exist_ok=True)

        # Time only actual transfers: the cached early-return above never reaches
        # here, so cached-file checks and text-only messages stay out of the
        # MB/s elapsed-time basis (see MediaStats.speed_mbps).
        dl_start = time.monotonic()
        try:
            # Synthetic types: write directly without a network call
            if self._serialize_synthetic_media(media, download_to, exclusive=shared):
                self._record_downloaded(download_to)
                self._note_download_window(dl_start, time.monotonic())
                return download_to

            downloaded_path = await self._download_binary_media(
                message, media, download_to, message_id
            )
            if downloaded_path:
                self.logger.debug(
                    f"Downloaded media for message {message_id}: {downloaded_path}"
                )
                self._record_downloaded(downloaded_path)
                self._note_download_window(dl_start, time.monotonic())
                return Path(downloaded_path)
            self.logger.warning(f"Failed to download media for message {message_id}")
            self._record_failed(message_id, "no file was downloaded")
            return None
        except Exception as e:
            self.logger.warning(
                f"Failed to download media for message {message_id}: {e}"
            )
            self._record_failed(message_id, str(e) or type(e).__name__)
            return None

    # ------------------------------------------------------------------
    # Stat recording helpers (no-ops when no run is active)
    # ------------------------------------------------------------------

    def _record_cached(self, path: Path) -> None:
        stats = getattr(self, "_media_stats", None)
        if stats is None:
            return
        stats.cached_files += 1
        try:
            stats.cached_bytes += Path(path).stat().st_size
        except OSError:
            pass

    def _record_downloaded(self, path: Any) -> None:
        stats = getattr(self, "_media_stats", None)
        if stats is None:
            return
        stats.downloaded_files += 1
        try:
            stats.downloaded_bytes += Path(path).stat().st_size
        except OSError:
            pass

    def _record_failed(
        self, message_id: Optional[str] = None, reason: str = "download failed"
    ) -> None:
        stats = getattr(self, "_media_stats", None)
        if stats is not None:
            stats.failed_files += 1
        # ``_media_failures`` is per chat: process_chat_download resets it, because
        # download_all_media runs several times per chat (split periods, topics,
        # comments) and resets ``_media_stats`` each time.
        # A stop cancels downloads in flight; that is not a failed file.
        if message_id and not getattr(self, "_stop_requested", False):
            comment = bool(getattr(self, "_media_comment_pass", False))
            entry: Dict[str, Any] = {
                "id": int(message_id) if str(message_id).isdigit() else message_id,
                "reason": reason,
            }
            if comment:
                entry["comment"] = True
            # Keyed by (id, comment): a comment's discussion id can equal a post id.
            self.__dict__.setdefault("_media_failures", {})[
                (str(message_id), comment)
            ] = entry

    def _note_download_window(self, start: float, end: float) -> None:
        """Widen the actual-download wall-clock window to span [start, end].

        Tracked as (min start, max end) across all real downloads so the MB/s
        basis is the time during which downloading happened, not the whole
        media phase (which also covers cached-file checks and text-only
        messages). Concurrent cached checks overlap this window, so they don't
        inflate it. Runs on the asyncio event loop thread, so no lock needed.
        """
        window = getattr(self, "_download_window", None)
        if window is None:
            self._download_window = [start, end]
        else:
            window[0] = min(window[0], start)
            window[1] = max(window[1], end)

    def _reset_live_speed(self) -> None:
        """Reset live download speed and byte-progress counters."""
        self._speed_window_bytes = 0
        self._speed_window_start = time.monotonic()
        self._last_speed_emit = self._speed_window_start
        self._total_media_bytes = 0
        self._completed_media_bytes = 0
        self._inflight_bytes = {}
        self._inflight_meta = {}

    def _current_bytes_progress(self) -> Tuple[int, int]:
        """Return (downloaded_bytes_including_inflight, total_bytes)."""
        done = getattr(self, "_completed_media_bytes", 0) + sum(
            getattr(self, "_inflight_bytes", {}).values()
        )
        total = max(getattr(self, "_total_media_bytes", 0), done)
        return done, total

    def _record_live_bytes(
        self,
        delta: int,
        msg_id: Optional[str] = None,
        current_total: Optional[int] = None,
    ) -> None:
        """Accumulate transferred bytes and periodically emit live speed + byte progress."""
        if msg_id and current_total is not None and current_total >= 0:
            inflight = getattr(self, "_inflight_bytes", None)
            if isinstance(inflight, dict):
                inflight[msg_id] = current_total
            meta_map = getattr(self, "_inflight_meta", None)
            if isinstance(meta_map, dict) and msg_id in meta_map:
                meta_map[msg_id]["current"] = current_total
        if delta <= 0:
            return
        now = time.monotonic()
        if not hasattr(self, "_speed_window_start"):
            self._reset_live_speed()
        self._speed_window_bytes = getattr(self, "_speed_window_bytes", 0) + delta
        last_emit = getattr(self, "_last_speed_emit", now)
        elapsed = now - getattr(self, "_speed_window_start", now)
        if now - last_emit >= 0.5 and elapsed > 0:
            mbps = (self._speed_window_bytes / _BYTES_PER_MB) / elapsed
            done_bytes, total_bytes = self._current_bytes_progress()
            active_files = list(getattr(self, "_inflight_meta", {}).values())[:16]
            emit_progress(
                {
                    "type": "speed",
                    "speed_mbps": round(mbps, 2),
                    "downloaded_bytes": done_bytes,
                    "total_bytes": total_bytes,
                    "active_files": active_files,
                },
                sink=getattr(self, "_progress_sink", None),
            )
            self._speed_window_bytes = 0
            self._speed_window_start = now
            self._last_speed_emit = now

    async def _download_binary_media(
        self,
        message: Any,
        media: Any,
        download_to: Path,
        message_id: str,
    ) -> Optional[Path]:
        """Download binary media atomically via a .part temporary file with byte-level resume."""
        enabled, connections, threshold_bytes = self._resolve_fast_download_settings()
        binary_obj, file_size = self._extract_binary_object(media)
        part_path = download_to.with_name(f"{download_to.name}.part")
        meta_path = download_to.with_name(f"{download_to.name}.part.meta")

        def _publish(source: Path, expected_size: Optional[int]) -> None:
            if getattr(getattr(self, "_external_media_index", None), "in_place", False):
                if expected_size and source.stat().st_size != expected_size:
                    raise OSError("文件大小与预期不符，未保存为已完成文件")
                if os.name == "nt":
                    # Unlike replace(), Windows rename fails if another downloader
                    # published a file at this path while the transfer was running.
                    source.rename(download_to)
                    return
                try:
                    _publish_posix(source, download_to)
                except OSError as exc:
                    raise _PublishError(
                        f"无法安全保存 {download_to.name}，已保留断点 {source.name}：{exc}"
                    ) from exc
                return
            os.replace(source, download_to)

        def _cleanup_part_and_meta() -> None:
            for p in (part_path, meta_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

        def _cleanup_meta_only() -> None:
            try:
                if meta_path.exists():
                    meta_path.unlink()
            except OSError:
                pass

        def _read_valid_resume_offset(target_obj: Any, target_size: Optional[int]) -> int:
            """Return aligned resume byte offset if .part & .part.meta match target media."""
            if target_obj is None or target_size is None or target_size <= 0:
                return 0
            if not part_path.exists():
                return 0
            if not meta_path.exists():
                # Unknown origin legacy .part without metadata: discard safely once
                _cleanup_part_and_meta()
                return 0
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expected_id = getattr(target_obj, "id", None)
                if meta.get("id") != expected_id or int(meta.get("size") or 0) != int(target_size):
                    _cleanup_part_and_meta()
                    return 0
                existing_sz = part_path.stat().st_size
                if existing_sz <= 0:
                    return 0
                if existing_sz >= target_size:
                    return int(target_size)
                part_size = ParallelTransferrer.get_part_size(target_size)
                return (existing_sz // part_size) * part_size
            except Exception:
                _cleanup_part_and_meta()
                return 0

        def _write_part_meta(target_obj: Any, target_size: int) -> None:
            try:
                meta_path.write_text(
                    json.dumps(
                        {
                            "id": getattr(target_obj, "id", None),
                            "size": int(target_size),
                        }
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass

        initial_resume = _read_valid_resume_offset(binary_obj, file_size)
        if initial_resume > 0:
            self.logger.info(
                "Resuming message %s (%s) from %d / %d bytes",
                message_id,
                download_to.name,
                initial_resume,
                file_size or 0,
            )

        meta_map = getattr(self, "_inflight_meta", None)
        if isinstance(meta_map, dict) and message_id:
            meta_map[message_id] = {
                "id": message_id,
                "name": download_to.name,
                "current": initial_resume,
                "total": int(file_size) if isinstance(file_size, int) and file_size > 0 else 0,
                "mode": "准备中",
            }
        if initial_resume > 0 and isinstance(getattr(self, "_inflight_bytes", None), dict) and message_id:
            self._inflight_bytes[message_id] = initial_resume

        def _make_progress_cb(start_pos: int = 0):
            last_seen = max(0, int(start_pos))

            def _cb(current: int, _total: int) -> None:
                nonlocal last_seen
                if current > last_seen:
                    self._record_live_bytes(
                        current - last_seen,
                        msg_id=message_id,
                        current_total=current,
                    )
                    last_seen = current

            return _cb

        async def _try_fast_download(
            target_obj: Any,
            target_size: Optional[int],
            conn_count: int,
            *,
            ignore_threshold: bool = False,
        ) -> bool:
            """Run fast_download_file into part_path from aligned resume offset."""
            if target_obj is None or target_size is None or target_size <= 0 or conn_count < 1:
                return False
            if not ignore_threshold and (not enabled or target_size < threshold_bytes):
                return False

            resume_offset = _read_valid_resume_offset(target_obj, target_size)
            if resume_offset >= target_size and part_path.exists():
                _publish(part_path, target_size)
                _cleanup_meta_only()
                return True

            self.logger.debug(
                "Fast download for message %s: size=%d offset=%d connections=%d",
                message_id,
                target_size,
                resume_offset,
                conn_count,
            )
            if isinstance(meta_map, dict) and message_id in meta_map:
                meta_map[message_id]["mode"] = (
                    f"多线程({conn_count})" if conn_count > 1 else "单线程(续传)"
                )
                meta_map[message_id]["total"] = int(target_size)
                meta_map[message_id]["current"] = resume_offset
            if isinstance(getattr(self, "_inflight_bytes", None), dict) and message_id:
                self._inflight_bytes[message_id] = resume_offset

            _write_part_meta(target_obj, target_size)
            if resume_offset > 0 and part_path.exists():
                fh_ctx = part_path.open("r+b")
            else:
                resume_offset = 0
                fh_ctx = part_path.open("wb")

            with fh_ctx as fh:
                fh.seek(resume_offset)
                fh.truncate(resume_offset)
                await fast_download_file(
                    self.client,
                    target_obj,
                    fh,
                    file_size=target_size,
                    connection_count=conn_count,
                    start_offset=resume_offset,
                    progress_callback=_make_progress_cb(resume_offset),
                )
            if part_path.exists() and part_path.stat().st_size > 0:
                _publish(part_path, target_size)
                _cleanup_meta_only()
                return True
            return False

        def _is_expired_ref_error(exc: Exception) -> bool:
            if isinstance(exc, FileReferenceExpiredError):
                return True
            return "file reference has expired" in str(exc).lower()

        active_msg = message
        active_obj, active_size = binary_obj, file_size
        refetched = False

        if enabled and active_obj is not None and active_size is not None and active_size >= threshold_bytes:
            used = getattr(self, "_current_connections", None) or connections
            for attempt in range(2):
                try:
                    if await _try_fast_download(active_obj, active_size, used):
                        await self._maybe_restore_threads()
                        return download_to
                    break
                except (FileExistsError, _PublishError):
                    raise
                except Exception as e:
                    # Keep .part and .part.meta intact so retries / thread switches resume!
                    if _is_expired_ref_error(e) and not refetched:
                        fresh = await self._refetch_message(active_msg, message_id)
                        if fresh is not None and getattr(fresh, "media", None):
                            stats = getattr(self, "_media_stats", None)
                            if stats is not None:
                                stats.expired_reference_retries += 1
                            refetched = True
                            active_msg = fresh
                            active_obj, active_size = self._extract_binary_object(fresh.media)
                            if active_obj is not None and active_size is not None:
                                self.logger.info(
                                    "Refreshed file reference for message %s; retrying parallel download (%d threads)",
                                    message_id,
                                    used,
                                )
                                continue
                    if isinstance(e, (FloodWaitError, FastDownloadStalled)) and attempt == 0:
                        await self._reduce_threads_on_throttle(used)
                        next_conn = getattr(self, "_current_connections", 1)
                        if next_conn >= 2 and next_conn < used:
                            used = next_conn
                            self.logger.info(
                                "Retrying parallel download for message %s with %d threads (keeping progress)",
                                message_id,
                                used,
                            )
                            continue
                    if isinstance(e, (FloodWaitError, FastDownloadStalled)):
                        await self._reduce_threads_on_throttle(used)
                    stats = getattr(self, "_media_stats", None)
                    if stats is not None:
                        stats.fast_download_fallbacks += 1
                    self.logger.warning(
                        "Fast download failed for message %s (%s); "
                        "switching to single-connection resume downloader",
                        message_id,
                        e,
                    )
                    break

        # Single-connection chunked resume path first (preserves .part progress!)
        if active_obj is not None and active_size is not None and active_size > 0:
            try:
                if await _try_fast_download(
                    active_obj, active_size, 1, ignore_threshold=True
                ):
                    return download_to
            except (FileExistsError, _PublishError):
                raise
            except Exception as e:
                if _is_expired_ref_error(e) and not refetched:
                    fresh = await self._refetch_message(active_msg, message_id)
                    if fresh is not None and getattr(fresh, "media", None):
                        stats = getattr(self, "_media_stats", None)
                        if stats is not None:
                            stats.expired_reference_retries += 1
                        refetched = True
                        active_msg = fresh
                        active_obj, active_size = self._extract_binary_object(fresh.media)
                        if active_obj is not None and active_size is not None:
                            if await _try_fast_download(
                                active_obj, active_size, 1, ignore_threshold=True
                            ):
                                return download_to
                self.logger.warning(
                    "Single-connection chunked download failed for message %s (%s); "
                    "falling back to Telethon download_media",
                    message_id,
                    e,
                )

        # Final fallback: Telethon standard download_media (does not support mid-file resume)
        _cleanup_part_and_meta()
        self.logger.debug("Standard download for message %s", message_id)
        if isinstance(meta_map, dict) and message_id in meta_map:
            meta_map[message_id]["mode"] = "单线程"
            meta_map[message_id]["current"] = 0
        try:
            downloaded = await self.client.download_media(
                active_msg, file=part_path, progress_callback=_make_progress_cb(0)
            )
        except FileReferenceExpiredError:
            _cleanup_part_and_meta()
            fresh = await self._refetch_message(active_msg, message_id)
            if fresh is None:
                raise
            stats = getattr(self, "_media_stats", None)
            if stats is not None:
                stats.expired_reference_retries += 1
            downloaded = await self.client.download_media(
                fresh, file=part_path, progress_callback=_make_progress_cb(0)
            )
        except Exception:
            _cleanup_part_and_meta()
            raise

        actual_path = Path(downloaded) if downloaded else part_path
        if actual_path.exists() and actual_path.stat().st_size > 0:
            if actual_path != download_to:
                _publish(actual_path, active_size)
            _cleanup_meta_only()
            return download_to
        _cleanup_part_and_meta()
        return None

    async def _refetch_message(self, message: Any, message_id: Any) -> Optional[Any]:
        """Refetch a message by id to obtain a fresh file reference.

        Telegram file references embedded in ``Message`` objects are short-lived;
        on a throttled run they may expire before the download starts. Resolve the
        target entity (the stored ``_current_entity`` from the active download, or
        the message's ``peer_id`` as a fallback), then refetch the message to get a
        non-stale reference.

        Returns the refetched ``Message`` only if it still carries media whose
        identity matches the original (so an edited/replaced message does not
        silently attach the wrong file under the old name), otherwise ``None``
        (and on any failure).
        """
        entity = getattr(self, "_current_entity", None)
        if entity is None:
            entity = getattr(message, "peer_id", None)
        if entity is None:
            return None

        self.logger.warning(
            "File reference expired for message %s; refetching…", message_id
        )
        try:
            fresh = await self.client.get_messages(entity, ids=int(message_id))
        except Exception as e:
            self.logger.warning(
                "Failed to refetch message %s for fresh file reference: %s",
                message_id,
                e,
            )
            return None

        if fresh is None or not getattr(fresh, "media", None):
            return None

        # Guard against the message being edited/replaced between the original
        # fetch and the refetch: only the file reference may legitimately change,
        # not the underlying document/photo. If the identity differs, refuse to
        # download it under the original file's name/category.
        original_id = self._media_identity(getattr(message, "media", None))
        fresh_id = self._media_identity(fresh.media)
        if original_id is not None and fresh_id != original_id:
            self.logger.warning(
                "Refetched message %s has different media (was %s, now %s); "
                "skipping to avoid attaching the wrong file.",
                message_id,
                original_id,
                fresh_id,
            )
            return None
        return fresh

    def _media_identity(self, media: Any) -> Optional[int]:
        """Return the stable id of a media's underlying document/photo, or None.

        File references rotate, but the document/photo ``id`` is stable, so it is
        what distinguishes the original media from a replacement after an edit.
        """
        binary_obj, _ = self._extract_binary_object(media)
        return getattr(binary_obj, "id", None)

    def _resolve_fast_download_settings(self) -> Tuple[bool, int, int]:
        """Return (enabled, connection_count, threshold_bytes), cached per run."""
        cached = getattr(self, "_fast_dl_settings", None)
        if cached is not None:
            return cached

        settings = (self.config or {}).get("settings", {}) or {}
        cli_disabled = bool(getattr(self, "_no_fast_download", False))
        config_enabled = bool(settings.get("fast_download", True))
        enabled = (not cli_disabled) and config_enabled

        configured = settings.get("media_parallel_connections")
        if configured is not None:
            try:
                connections = max(1, min(16, int(configured)))
            except (TypeError, ValueError):
                connections = 4
        else:
            # 4 connections for standard accounts, 6 for Premium by default;
            # _reduce_threads_on_throttle automatically scales down on FloodWait.
            connections = 6 if getattr(self, "_is_premium", False) else 4

        threshold_mb = settings.get("media_parallel_threshold_mb", 0.5)
        try:
            threshold_bytes = max(0, int(float(threshold_mb) * 1024 * 1024))
        except (TypeError, ValueError):
            threshold_bytes = 1024 * 1024

        result = (enabled, connections, threshold_bytes)
        self._fast_dl_settings = result
        return result

    async def _reduce_threads_on_throttle(self, used: int) -> None:
        """Halve the live per-file connection count after a rate-limit signal.

        Keeps a floor of 2 (when configured >= 2) so transient proxy hiccups do
        not trap the rest of the run at single-stream speeds.
        """
        lock = getattr(self, "_threads_lock", None)
        if lock is None:
            return
        async with lock:
            if used != self._current_connections or self._current_connections <= 1:
                return
            floor = 2 if getattr(self, "_configured_connections", 4) >= 2 else 1
            new_conn = max(floor, self._current_connections // 2)
            self._last_throttle_time = time.monotonic()
            if new_conn < self._current_connections:
                self._current_connections = new_conn
                self.logger.warning("Decrease threads to %d", self._current_connections)

    async def _maybe_restore_threads(self) -> None:
        """Gradually restore connection count after sustained healthy downloads."""
        lock = getattr(self, "_threads_lock", None)
        if lock is None:
            return
        target = getattr(self, "_configured_connections", None)
        if target is None or self._current_connections >= target:
            return
        last_throttle = getattr(self, "_last_throttle_time", 0.0)
        if time.monotonic() - last_throttle < 45.0:
            return
        async with lock:
            target = getattr(self, "_configured_connections", target)
            if self._current_connections < target and (
                time.monotonic() - getattr(self, "_last_throttle_time", 0.0) >= 45.0
            ):
                self._current_connections += 1
                self._last_throttle_time = time.monotonic() - 25.0
                self.logger.info(
                    "Connection stable; restored parallel threads to %d",
                    self._current_connections,
                )

    def _reload_hot_settings(self, force: bool = False) -> None:
        """Hot-reload concurrency, connection count, threshold, and order from config.yml."""
        now = time.monotonic()
        if not force and now - getattr(self, "_last_hot_check", 0.0) < 0.8:
            return
        self._last_hot_check = now

        try:
            from ..paths import get_default_config_path

            cfg_path = get_default_config_path()
            if not cfg_path.exists():
                return
            mtime = cfg_path.stat().st_mtime
            if not force and mtime == getattr(self, "_last_cfg_mtime", None):
                return
            self._last_cfg_mtime = mtime

            import yaml

            with cfg_path.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            settings = (data.get("settings") or {}) if isinstance(data, dict) else {}
        except Exception:
            return

        if not isinstance(self.config, dict):
            self.config = {}
        self.config.setdefault("settings", {}).update(settings)

        # 1. File-level concurrency
        try:
            new_conc = max(1, min(16, int(settings.get("media_concurrency", 8))))
        except (TypeError, ValueError):
            new_conc = 8
        old_conc = getattr(self, "_target_concurrency", None)
        self._target_concurrency = new_conc
        if old_conc is not None and old_conc != new_conc:
            self.logger.info("热更新并发文件数: %d -> %d", old_conc, new_conc)
            try:
                from .fast_download import _get_client_pool

                if getattr(self, "client", None) is not None:
                    _get_client_pool(self.client).set_expected_concurrency(new_conc)
            except Exception:
                pass
            cond = getattr(self, "_concurrency_cond", None)
            if cond is not None:
                async def _notify():
                    async with cond:
                        cond.notify_all()
                try:
                    asyncio.get_running_loop().create_task(_notify())
                except RuntimeError:
                    pass

        # 2. Per-file connections and parallel threshold
        configured = settings.get("media_parallel_connections")
        if configured is not None:
            try:
                new_conn = max(1, min(16, int(configured)))
            except (TypeError, ValueError):
                new_conn = 4
        else:
            new_conn = 6 if getattr(self, "_is_premium", False) else 4

        old_cfg_conn = getattr(self, "_configured_connections", None)
        self._configured_connections = new_conn
        if old_cfg_conn is not None and old_cfg_conn != new_conn:
            self._current_connections = new_conn
            self.logger.info("热更新单文件连接数: %d -> %d", old_cfg_conn, new_conn)

        self._fast_dl_settings = None  # force re-resolve threshold & connections

        # 3. Download order preference
        new_order = str(settings.get("media_download_order", "images_first") or "images_first")
        old_order = getattr(self, "_download_order", None)
        self._download_order = new_order
        if old_order is not None and old_order != new_order:
            self._order_dirty = True
            self.logger.info("热更新下载顺序: %s -> %s", old_order, new_order)

    def _extract_binary_object(
        self, media: Any
    ) -> Tuple[Optional[Union[Document, Photo]], Optional[int]]:
        """Return (Document|Photo, file_size) for fast-downloadable media, or (None, None)."""
        if isinstance(media, MessageMediaDocument) and isinstance(
            media.document, Document
        ):
            return media.document, getattr(media.document, "size", None)

        if isinstance(media, MessageMediaPhoto) and isinstance(media.photo, Photo):
            return media.photo, self._largest_photo_size(media.photo)

        if isinstance(media, MessageMediaWebPage):
            webpage = media.webpage
            if isinstance(webpage, WebPage):
                if webpage.document and isinstance(webpage.document, Document):
                    return webpage.document, getattr(webpage.document, "size", None)
                if webpage.photo and isinstance(webpage.photo, Photo):
                    return webpage.photo, self._largest_photo_size(webpage.photo)

        return None, None

    async def _detect_premium_once(self) -> None:
        """Cache `self._is_premium` from the authenticated user, once per run.

        Premium accounts get a higher per-account download bandwidth ceiling,
        so we open more parallel chunk connections for them by default.
        """
        if getattr(self, "_premium_checked", False):
            return
        self._premium_checked = True
        try:
            me = await self.client.get_me()
            self._is_premium = bool(getattr(me, "premium", False))
        except Exception as e:
            self.logger.debug("Premium detection failed: %s", e)
            self._is_premium = False
        # Invalidate cached settings so the connection count picks up Premium status.
        self._fast_dl_settings = None

    @staticmethod
    def _largest_photo_size(photo: Photo) -> Optional[int]:
        """Largest known byte size across a Photo's available sizes."""
        sizes: List[int] = []
        for s in getattr(photo, "sizes", None) or []:
            sz = getattr(s, "size", None)
            if isinstance(sz, int):
                sizes.append(sz)
                continue
            prog = getattr(s, "sizes", None)
            if isinstance(prog, (list, tuple)):
                int_prog = [p for p in prog if isinstance(p, int)]
                if int_prog:
                    sizes.append(max(int_prog))
        return max(sizes) if sizes else None

    async def download_all_media(
        self,
        messages: List[Any],
        attachments_dir: Path,
        comments: bool = False,
    ) -> Dict[str, str]:
        """Download media from all messages concurrently (up to 5 at a time).

        Returns dict mapping str(message_id) -> relative path (from attachments_dir)
        for each successfully downloaded file. Failed files are listed by
        ``_media_failures``; ``comments`` marks them as channel comments.
        """
        await self._detect_premium_once()
        self._media_comment_pass = comments

        # Keep valid .part + .part.meta files intact so interrupted downloads resume byte-for-byte!
        self._reset_live_speed()
        # Fresh per-run counters for the post-download summary.
        self._media_stats = MediaStats()
        # [min start, max end] across actual downloads; populated by
        # _note_download_window. Stays None when nothing is downloaded.
        self._download_window = None

        enabled, connections, _ = self._resolve_fast_download_settings()
        self._configured_connections = connections
        self._current_connections = connections
        self._last_throttle_time = 0.0
        self._threads_lock = asyncio.Lock()
        self._target_concurrency = 8
        self._download_order = "images_first"
        self._order_dirty = False
        self._last_cfg_mtime = None
        self._last_hot_check = 0.0
        self._concurrency_cond = asyncio.Condition()
        self._reload_hot_settings(force=True)
        try:
            from .fast_download import _get_client_pool

            if self.client is not None:
                _get_client_pool(self.client).set_expected_concurrency(
                    self._target_concurrency
                )
        except Exception:
            pass
        connections = self._current_connections
        if enabled and connections > 1:
            from .crypto_accel import active_aes_backend

            self.logger.info(
                "Downloading media attachments (concurrency=%d, threads=%d, order=%s, crypto=%s)...",
                self._target_concurrency,
                connections,
                self._download_order,
                active_aes_backend(),
            )
        else:
            self.logger.info("Downloading media attachments...")

        def _msg_media(msg: Any) -> Any:
            return getattr(msg, "media", None) or (
                msg.get("media") if isinstance(msg, dict) else None
            )

        def _msg_id_str(msg: Any) -> str:
            return str(
                getattr(msg, "id", None)
                or (msg.get("id") if isinstance(msg, dict) else None)
                or ""
            )

        def _scan_existing_attachments(root: Path) -> Dict[str, Dict[str, int]]:
            """Scan existing attachments/<category>/<file> sizes via os.scandir in one fast pass."""
            existing: Dict[str, Dict[str, int]] = {}
            if not root.is_dir():
                return existing
            try:
                with os.scandir(root) as cat_entries:
                    for cat_entry in cat_entries:
                        if not cat_entry.is_dir(follow_symlinks=False):
                            continue
                        cat_key = os.path.normcase(cat_entry.name)
                        file_map: Dict[str, int] = {}
                        try:
                            with os.scandir(cat_entry.path) as file_entries:
                                for fe in file_entries:
                                    if not fe.is_file(follow_symlinks=False):
                                        continue
                                    name = fe.name
                                    if name.endswith(".part") or name.endswith(".part.meta"):
                                        continue
                                    try:
                                        sz = fe.stat(follow_symlinks=False).st_size
                                    except OSError:
                                        continue
                                    if sz > 0:
                                        file_map[os.path.normcase(name)] = sz
                        except OSError:
                            continue
                        if file_map:
                            existing[cat_key] = file_map
            except OSError:
                pass
            return existing

        skip_dirs = [
            Path(p) for p in (getattr(self, "_skip_existing_dirs", None) or []) if str(p).strip()
        ]
        in_place = False
        topic_aliases = ()
        group_index = None
        if len(skip_dirs) == 1 and getattr(self, "_no_attachments_dir", False):
            in_place = attachments_dir.resolve().is_relative_to(skip_dirs[0].resolve())
            if in_place:
                skip_dirs = [attachments_dir]
                topic_aliases = getattr(self, "_topic_media_aliases", {}).get(attachments_dir, ())
                group_index = getattr(self, "_group_media_index", None)

        # Only one media scan per topic. The shared-folder index below covers
        # our own files too and verifies their sizes before counting them.
        existing_on_disk = {} if in_place else _scan_existing_attachments(attachments_dir)
        ext_index: Optional[ExternalMediaIndex] = None
        if skip_dirs:
            cached_idx = getattr(self, "_external_media_index", None)
            if (
                isinstance(cached_idx, ExternalMediaIndex)
                and cached_idx.roots == skip_dirs
                and cached_idx.in_place == in_place
                and cached_idx.topic_aliases == topic_aliases
                and cached_idx.group_index is group_index
            ):
                ext_index = cached_idx
            else:
                ext_index = ExternalMediaIndex(
                    skip_dirs, in_place=in_place, topic_aliases=topic_aliases, group_index=group_index,
                )
                self._external_media_index = ext_index
                self.logger.info(
                    "参考目录已扫描: %s（共 %d 个文件 / %.1f MB）",
                    ", ".join(str(p) for p in (*skip_dirs, *topic_aliases)),
                    ext_index.total_files,
                    ext_index.total_bytes / _BYTES_PER_MB,
                )

        results: Dict[str, str] = {}
        raw_pending: List[Tuple[int, str, int, Any]] = []
        known_sizes: Dict[str, int] = {}
        cached_count = 0
        cached_bytes = 0
        ext_skipped_count = 0
        ext_skipped_bytes = 0
        ext_reason_counts: Dict[str, int] = {}
        pending_est_bytes = 0
        downloadable_count = 0

        for idx, msg in enumerate(messages):
            media = _msg_media(msg)
            if not media:
                continue
            filename = self.get_filename(media)
            if filename is None:
                continue
            downloadable_count += 1
            msg_id = _msg_id_str(msg)
            cat = self._get_media_category(media)
            binary, fsize = self._extract_binary_object(media)
            est_size = int(fsize) if isinstance(fsize, int) and fsize > 0 else 0

            disk_size = None
            if msg_id:
                fname_key = os.path.normcase(f"{msg_id}_{filename}")
                disk_size = existing_on_disk.get(os.path.normcase(cat), {}).get(fname_key)

            if msg_id and disk_size is not None and disk_size > 0:
                results[msg_id] = f"{cat}/{msg_id}_{filename}"
                self._media_stats.cached_files += 1
                self._media_stats.cached_bytes += disk_size
                cached_count += 1
                cached_bytes += disk_size
                continue

            if ext_index is not None and msg_id:
                ext_hit = ext_index.match(msg_id, filename, est_size, media_id=getattr(binary, "id", None))
                if ext_hit is not None:
                    matched_path, matched_size, reason = ext_hit
                    results[msg_id] = (
                        ext_index.attachment_ref(matched_path)
                        if in_place else relative_attachment_path(matched_path, attachments_dir)
                    )
                    self._media_stats.cached_files += 1
                    self._media_stats.cached_bytes += matched_size
                    cached_count += 1
                    cached_bytes += matched_size
                    ext_skipped_count += 1
                    ext_skipped_bytes += matched_size
                    ext_reason_counts[reason] = ext_reason_counts.get(reason, 0) + 1
                    continue

            if est_size > 0:
                size_val = est_size
                pending_est_bytes += est_size
                if msg_id:
                    known_sizes[msg_id] = est_size
            else:
                size_val = 10**12
            raw_pending.append((idx, cat, size_val, msg))

        def _sort_key(item: Tuple[int, str, int, Any], order: str) -> Tuple[Any, ...]:
            orig_idx, cat, size_val, _m = item
            if order == "images_first":
                tier = (
                    0
                    if cat in (_CAT_IMAGES, _CAT_STICKERS)
                    else (2 if cat == _CAT_VIDEOS else 1)
                )
                return (tier, size_val, orig_idx)
            if order == "small_first":
                return (size_val, orig_idx)
            if order == "videos_first":
                tier = 0 if cat == _CAT_VIDEOS else 1
                return (tier, orig_idx)
            return (orig_idx,)

        def _build_pending_queue(
            items: Union[List[Tuple[int, str, int, Any]], deque],
            order: str,
        ) -> deque:
            if order == "default":
                return deque(sorted(items, key=lambda it: it[0]))
            return deque(sorted(items, key=lambda it: _sort_key(it, order)))

        pending: deque = _build_pending_queue(
            raw_pending, getattr(self, "_download_order", "images_first")
        )
        self._order_dirty = False

        total_media_bytes = cached_bytes + pending_est_bytes
        self._total_media_bytes = total_media_bytes
        self._completed_media_bytes = cached_bytes
        self._inflight_bytes = {}
        self._inflight_meta = {}

        total = downloadable_count
        completed = cached_count
        remaining_initial = len(pending)
        active_downloads = 0
        log_interval = max(1, min(50, remaining_initial // 10)) if remaining_initial else 1

        if cached_count > 0:
            self.logger.info(
                "快速预检完成: 本地已存在 %d 个文件 (%.1f MB) 已跳过，待下载 %d 个文件 (约 %.1f MB)",
                cached_count,
                cached_bytes / _BYTES_PER_MB,
                remaining_initial,
                pending_est_bytes / _BYTES_PER_MB,
            )
        if ext_skipped_count > 0:
            reason_summary = ", ".join(
                f"{k}={v}" for k, v in sorted(ext_reason_counts.items())
            )
            self.logger.info(
                "参考目录命中跳过: %d 个文件 (%.1f MB) [%s]（原文件保持不动）",
                ext_skipped_count,
                ext_skipped_bytes / _BYTES_PER_MB,
                reason_summary,
            )

        if total > 0:
            emit_progress(
                {
                    "type": "media",
                    "current": completed,
                    "total": total,
                    "file": "",
                    "downloaded_bytes": cached_bytes,
                    "total_bytes": total_media_bytes,
                },
                sink=getattr(self, "_progress_sink", None),
            )

        if not pending:
            window = self._download_window
            self._media_stats.elapsed_seconds = window[1] - window[0] if window else 0.0
            if self._media_stats.total_files or self._media_stats.failed_files:
                self.logger.info(self._media_stats.summary_line())
            emit_progress(
                self._media_stats.to_event(),
                sink=getattr(self, "_progress_sink", None),
            )
            self._media_comment_pass = False
            return results

        async def _worker() -> None:
            nonlocal completed, active_downloads, pending
            while not self._stop_requested:
                self._reload_hot_settings()
                async with self._concurrency_cond:
                    while (
                        not self._stop_requested
                        and pending
                        and active_downloads >= self._target_concurrency
                    ):
                        try:
                            await asyncio.wait_for(
                                self._concurrency_cond.wait(), timeout=0.8
                            )
                        except asyncio.TimeoutError:
                            pass
                        self._reload_hot_settings()

                    if self._stop_requested or not pending:
                        return

                    if self._order_dirty:
                        pending = _build_pending_queue(
                            pending, getattr(self, "_download_order", "images_first")
                        )
                        self._order_dirty = False

                    _orig_idx, _cat, _sz, msg = pending.popleft()
                    active_downloads += 1

                msg_id = str(
                    getattr(msg, "id", None)
                    or (msg.get("id") if isinstance(msg, dict) else None)
                    or ""
                )
                try:
                    path = await self.download_message_media(msg, attachments_dir)
                    self._inflight_bytes.pop(msg_id, None)
                    finished_meta = self._inflight_meta.pop(msg_id, None)
                    actual_sz = 0
                    if path:
                        try:
                            actual_sz = Path(path).stat().st_size
                        except OSError:
                            actual_sz = 0
                        est_sz = known_sizes.get(msg_id, 0)
                        if actual_sz > 0:
                            self._completed_media_bytes += actual_sz
                            if est_sz > 0 and actual_sz != est_sz:
                                self._total_media_bytes = max(
                                    0, self._total_media_bytes + (actual_sz - est_sz)
                                )
                            elif est_sz == 0:
                                self._total_media_bytes += actual_sz
                    if path and msg_id:
                        results[msg_id] = relative_attachment_path(
                            path, attachments_dir
                        )
                    completed += 1
                    done_bytes, cur_total_bytes = self._current_bytes_progress()
                    payload = {
                        "type": "media",
                        "current": completed,
                        "total": total,
                        "file": results.get(msg_id),
                        "downloaded_bytes": done_bytes,
                        "total_bytes": cur_total_bytes,
                    }
                    if finished_meta is not None:
                        payload["finished_file"] = {
                            "id": msg_id,
                            "name": finished_meta.get("name", ""),
                            "total": actual_sz or finished_meta.get("total", 0),
                            "ok": bool(path),
                        }
                        payload["active_files"] = list(self._inflight_meta.values())[:16]
                    emit_progress(
                        payload,
                        sink=getattr(self, "_progress_sink", None),
                    )
                    if completed % log_interval == 0 or completed == total:
                        pct = int(completed / total * 100)
                        self.logger.info(
                            f"Media download progress: {completed}/{total} ({pct}%)"
                        )
                except asyncio.CancelledError:
                    self._inflight_bytes.pop(msg_id, None)
                    self._inflight_meta.pop(msg_id, None)
                    return
                except Exception as e:
                    self._inflight_bytes.pop(msg_id, None)
                    self._inflight_meta.pop(msg_id, None)
                    self.logger.warning(
                        f"Media download task failed for message {msg_id}: {e}"
                    )
                    self._record_failed(msg_id, str(e) or type(e).__name__)
                finally:
                    async with self._concurrency_cond:
                        active_downloads = max(0, active_downloads - 1)
                        self._concurrency_cond.notify_all()

        max_workers = min(16, max(1, remaining_initial))
        tasks = [asyncio.create_task(_worker()) for _ in range(max_workers)]

        async def _cancel_watchdog() -> None:
            # Polls _stop_requested and cancels every still-pending task once
            # the user (or a signal handler) asks to stop. This is what makes
            # Ctrl+C actually terminate during a --media run, even if some
            # task is stuck inside Telethon's parallel-download path.
            while True:
                if self._stop_requested:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    return
                if all(t.done() for t in tasks):
                    return
                await asyncio.sleep(0.5)

        watchdog = asyncio.create_task(_cancel_watchdog())
        try:
            gather_results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            watchdog.cancel()
            try:
                await watchdog
            except (asyncio.CancelledError, Exception):
                pass

        for r in gather_results:
            if isinstance(r, asyncio.CancelledError):
                continue
            if isinstance(r, Exception):
                self.logger.warning(f"Media download task failed: {r}")
        self.logger.info(f"Downloaded {len(results)} media files to {attachments_dir}")

        # Finalize timing and surface the run summary (size/speed/cached/retries)
        # for both the CLI log and the GUI's structured-progress consumer.
        # Elapsed is the actual-download wall-clock window, so cached-file checks
        # and text-only messages stay out of the MB/s basis (0 when nothing was
        # downloaded — speed_mbps already guards on downloaded_bytes too).
        window = self._download_window
        self._media_stats.elapsed_seconds = window[1] - window[0] if window else 0.0
        if self._media_stats.total_files or self._media_stats.failed_files:
            self.logger.info(self._media_stats.summary_line())
        emit_progress(
            self._media_stats.to_event(),
            sink=getattr(self, "_progress_sink", None),
        )
        self._media_comment_pass = False
        return results

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_media_category(self, media: Any) -> str:
        """Return the category subdirectory name for a media object."""
        if isinstance(media, MessageMediaPhoto):
            return _CAT_IMAGES

        elif isinstance(media, MessageMediaDocument):
            doc = media.document
            if isinstance(doc, Document):
                for attr in doc.attributes:
                    if isinstance(attr, DocumentAttributeSticker):
                        return _CAT_STICKERS
                return self._category_from_mime(doc.mime_type)

        elif isinstance(media, MessageMediaWebPage):
            webpage = media.webpage
            if isinstance(webpage, WebPage):
                if webpage.document and isinstance(webpage.document, Document):
                    for attr in webpage.document.attributes:
                        if isinstance(attr, DocumentAttributeSticker):
                            return _CAT_STICKERS
                    return self._category_from_mime(webpage.document.mime_type)
                elif webpage.photo:
                    return _CAT_IMAGES
            return _CAT_OTHER

        elif isinstance(media, MessageMediaContact):
            return _CAT_CONTACTS

        elif isinstance(
            media, (MessageMediaGeo, MessageMediaGeoLive, MessageMediaVenue)
        ):
            return _CAT_LOCATIONS

        elif isinstance(media, MessageMediaPoll):
            return _CAT_POLLS

        return _CAT_OTHER

    def _category_from_mime(self, mime_type: Optional[str]) -> str:
        """Map a MIME type string to a category name."""
        if not mime_type:
            return _CAT_OTHER
        if mime_type == "application/x-tgsticker":
            return _CAT_STICKERS
        if mime_type.startswith("image/"):
            return _CAT_IMAGES
        if mime_type.startswith("video/"):
            return _CAT_VIDEOS
        if mime_type.startswith("audio/"):
            return _CAT_AUDIO
        if mime_type.startswith("text/"):
            return _CAT_DOCUMENTS
        if mime_type in _ARCHIVE_MIMES:
            return _CAT_ARCHIVES
        if mime_type in _DOCUMENT_MIMES:
            return _CAT_DOCUMENTS
        return _CAT_OTHER

    def _get_extension_from_mime(self, mime_type: Optional[str]) -> str:
        """Derive a file extension from a MIME type string."""
        if not mime_type:
            return ".bin"
        return _MIME_TO_EXT.get(mime_type, ".bin")

    def _serialize_synthetic_media(self, media: Any, target_path: Path, *, exclusive: bool = False) -> bool:
        """Write vCard/JSON for non-binary media types directly to disk.

        Returns True if handled here (no Telethon download call needed).
        """
        target_path.parent.mkdir(parents=True, exist_ok=True)

        def write(content: str) -> None:
            with target_path.open("x" if exclusive else "w", encoding="utf-8") as out:
                out.write(content)

        if isinstance(media, MessageMediaContact):
            if media.vcard:
                content = media.vcard
            else:
                content = (
                    "BEGIN:VCARD\nVERSION:3.0\n"
                    f"FN:{media.first_name} {media.last_name}\n"
                    f"TEL:{media.phone_number}\n"
                    "END:VCARD\n"
                )
            write(content)
            return True

        elif isinstance(media, (MessageMediaGeo, MessageMediaGeoLive)):
            geo = media.geo
            if not isinstance(geo, GeoPoint):
                return False
            data: dict = {"lat": geo.lat, "long": geo.long}
            if isinstance(media, MessageMediaGeoLive):
                data["heading"] = getattr(media, "heading", None)
                data["period"] = media.period
            write(json.dumps(data, ensure_ascii=False, indent=2))
            return True

        elif isinstance(media, MessageMediaVenue):
            geo = media.geo
            data = {
                "title": media.title,
                "address": media.address,
                "provider": media.provider,
                "venue_id": media.venue_id,
                "venue_type": media.venue_type,
                "lat": geo.lat if isinstance(geo, GeoPoint) else None,
                "long": geo.long if isinstance(geo, GeoPoint) else None,
            }
            write(json.dumps(data, ensure_ascii=False, indent=2))
            return True

        elif isinstance(media, MessageMediaPoll):
            poll = media.poll
            results = media.results
            answers = []
            for ans in poll.answers or []:
                text_val = ans.text
                if hasattr(text_val, "text"):
                    text_val = text_val.text
                answers.append({"text": text_val, "option": ans.option.hex()})
            result_map = {}
            if results and results.results:
                for r in results.results:
                    result_map[r.option.hex()] = r.voters
            for ans in answers:
                ans["voters"] = result_map.get(ans["option"], None)
            question = poll.question
            if hasattr(question, "text"):
                question = question.text
            data = {
                "question": question,
                "answers": answers,
                "total_voters": getattr(results, "total_voters", None),
                "closed": poll.closed,
                "quiz": poll.quiz,
            }
            write(json.dumps(data, ensure_ascii=False, indent=2))
            return True

        elif isinstance(media, MessageMediaDice):
            data = {"emoticon": media.emoticon, "value": media.value}
            write(json.dumps(data, ensure_ascii=False, indent=2))
            return True

        elif isinstance(media, MessageMediaGame):
            game = media.game
            data = {
                "id": game.id,
                "short_name": game.short_name,
                "title": game.title,
                "description": game.description,
            }
            write(json.dumps(data, ensure_ascii=False, indent=2))
            return True

        return False
