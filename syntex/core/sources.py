"""Input sources — files, folders, archives, pasted text.

One loader for every frontend: the GUI drops a folder, the CLI gets ``-f
folder/``, the bot gets a ``.zip`` — all three end up here so the parsing
rules (and the dedupe) can never drift apart again.

Supported
  * ``.txt`` / ``.lst`` / ``.csv`` / ``.log`` / ``.dat`` — plain lines
  * ``.json`` — cookie arrays, ``{"cookies": ...}``, ``["a:b", ...]``
  * ``.zip`` — every text member inside (recursive, one level of nesting)
  * folders — walked recursively, hidden/system folders skipped

Line classification (per line, ``kind`` is only a hint — checkers decide):
  * ``cookie``  Netscape row, ``k=v; k2=v2`` header, ``#HttpOnly_``
  * ``combo``   ``email:password``
  * ``code``    bare code (gift / nitro / redeem / xbox code)
  * ``unknown`` anything else — kept, never silently dropped
"""
from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..models import Combo
from .cookies import EMAIL_RE, MS_COOKIE_NAMES, email_from_cookies, parse_cookie_text

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
TEXT_SUFFIXES = {
    ".txt", ".lst", ".list", ".combo", ".combos", ".csv", ".log", ".dat",
    ".json", ".jsonl", ".ndjson", ".ini", ".conf", ".cfg", ".text", ".me",
}
ARCHIVE_SUFFIXES = {".zip", ".jar", ".war"}
SKIP_DIRS = {
    "__pycache__", "node_modules", ".git", ".svn", ".idea", ".vscode",
    "venv", ".venv", "env", "results", "data", "dist", "build", "output",
    "site-packages", ".mypy_cache", ".pytest_cache",
}
MAX_FILE_BYTES = 96 * 1024 * 1024      # 96 MB per file
MAX_FILES = 20000                       # hard stop, protects the UI
MAX_LINES = 5_000_000                   # hard stop on absurd inputs

RE_NETSCAPE_ROW = re.compile(r"^\S+\s+(TRUE|FALSE)\s+\S+\s+(TRUE|FALSE)\s+\d+\s+\S+\s+\S+$")
RE_HEX32 = re.compile(r"^[0-9a-f]{32}$", re.I)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class SourceItem:
    """One user-visible input (a file, a folder, an upload, a paste)."""

    id: str
    name: str
    path: str = ""
    kind: str = "file"            # file | folder | upload | paste | archive
    files: int = 0                # how many files were read
    count: int = 0                # how many usable lines
    cookies: int = 0
    codes: int = 0
    size: int = 0
    error: str = ""
    skipped: int = 0
    combos: List[Combo] = field(default_factory=list, repr=False)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "kind": self.kind,
            "files": self.files,
            "count": self.count,
            "cookies": self.cookies,
            "codes": self.codes,
            "size": self.size,
            "error": self.error,
            "skipped": self.skipped,
        }


@dataclass
class ScanResult:
    combos: List[Combo] = field(default_factory=list)
    items: List[SourceItem] = field(default_factory=list)
    duplicates: int = 0
    skipped: int = 0
    seen: set = field(default_factory=set)

    # -- bookkeeping ------------------------------------------------------ #
    def extend(self, other: "ScanResult") -> "ScanResult":
        for combo in other.combos:
            key = combo_key(combo)
            if key in self.seen:
                self.duplicates += 1
                continue
            self.seen.add(key)
            self.combos.append(combo)
        self.items.extend(other.items)
        self.skipped += other.skipped
        return self

    @property
    def count(self) -> int:
        return len(self.combos)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "count": len(self.combos),
            "items": [item.as_dict() for item in self.items],
            "duplicates": self.duplicates,
            "skipped": self.skipped,
        }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def combo_key(combo: Combo) -> str:
    """Stable identity for dedupe (cookies hash on the jar, not the order)."""
    if combo.cookies:
        from .cookies import fingerprint

        return "c:" + fingerprint(combo.cookies)
    raw = (combo.raw or f"{combo.email}:{combo.password}").strip().lower()
    return "l:" + raw


def human_size(num: int) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1256", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except Exception:
            continue
    return data.decode("utf-8", "ignore")


# --------------------------------------------------------------------------- #
# Line classification
# --------------------------------------------------------------------------- #
def classify(line: str) -> str:
    """Return ``cookie`` / ``combo`` / ``code`` / ``unknown`` for one line."""
    text = line.strip()
    if not text:
        return "unknown"
    if text.startswith("#HttpOnly_") or ("\t" in text and RE_NETSCAPE_ROW.match(text)):
        return "cookie"
    if text.startswith("#"):
        return "unknown"
    if EMAIL_RE.fullmatch(text.split(":", 1)[0].strip() or ""):
        return "combo"
    if "=" in text and any(name in text for name in MS_COOKIE_NAMES):
        return "cookie"
    if text.startswith("{") or text.startswith("["):
        return "cookie"
    low = text.lower()
    if "discord.gift/" in low or "discord.com/gifts/" in low:
        return "code"
    if "/" in text or any(ch.isspace() for ch in text):
        return "unknown"
    return "code"


def _cookie_combo(text: str, source: str = "") -> Optional[Combo]:
    jar, _ = parse_cookie_text(text)
    if not jar:
        return None
    return Combo(
        email=email_from_cookies(jar),
        password="",
        raw=text.strip(),
        cookies=jar,
        source=source,
    )


def _json_combos(text: str, source: str) -> Tuple[List[Combo], int]:
    """Parse ``.json`` dumps: cookie arrays, ``{cookies:[...]}``, ``["a:b"]``."""
    out: List[Combo] = []
    skipped = 0
    try:
        data = json.loads(text)
    except Exception:
        return out, skipped

    # {"cookies": [...]} / {"accounts": [...]} / {"combos": [...]}
    if isinstance(data, dict):
        for key in ("cookies", "accounts", "combos", "lines", "data", "items", "list"):
            if key in data:
                data = data[key]
                break
        else:
            # single cookie dict: {name: value, ...}
            jar = {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int, float))}
            if jar and any(name in jar for name in MS_COOKIE_NAMES):
                return [Combo(email=email_from_cookies(jar), raw=json.dumps(data),
                              cookies=jar, source=source)], 0
            return out, skipped

    if not isinstance(data, list):
        return out, skipped

    for entry in data:
        if isinstance(entry, str):
            combo = build_combo(entry, source)
            if combo is not None:
                out.append(combo)
            else:
                skipped += 1
        elif isinstance(entry, dict):
            # [{name, value, domain}, ...] -> cookie jar
            if "name" in entry and "value" in entry:
                jar = {}
                for item in data:
                    if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                        jar[str(item["name"])] = str(item["value"])
                if jar:
                    out.append(Combo(email=email_from_cookies(jar),
                                     raw=json.dumps(jar), cookies=jar, source=source))
                break
            # {email, password} / {combo: "a:b"} / {cookie: "..."}
            for key in ("combo", "line", "raw", "cookie", "text", "value"):
                if isinstance(entry.get(key), str):
                    combo = build_combo(entry[key], source)
                    if combo is not None:
                        out.append(combo)
                    break
            else:
                email = entry.get("email") or entry.get("user") or entry.get("login")
                password = entry.get("password") or entry.get("pass") or ""
                if email:
                    out.append(Combo(email=str(email), password=str(password),
                                     raw=f"{email}:{password}", source=source))
                else:
                    skipped += 1
        else:
            skipped += 1
    return out, skipped


def build_combo(line: str, source: str = "") -> Optional[Combo]:
    """Classify one raw line (or a whole cookie block) into a :class:`Combo`."""
    text = (line or "").strip()
    if not text:
        return None
    if "\n" in text:
        rows = [
            row.strip() for row in text.splitlines()
            if row.strip() and (row.strip().startswith("#HttpOnly_")
                                or not row.strip().startswith("#"))
        ]
        if not rows or not all(classify(row) == "cookie" for row in rows):
            return None
        return _cookie_combo("\n".join(rows), source)
    if text.startswith("#") and not text.startswith("#HttpOnly_"):
        return None
    kind = classify(text)
    if kind == "cookie":
        combo = _cookie_combo(text, source)
        if combo is not None:
            return combo
    if kind == "combo":
        return Combo.parse(text, source=source)
    if kind == "code":
        return Combo(email=text, password="", raw=text, source=source)
    return None


# --------------------------------------------------------------------------- #
# Payload parsing
# --------------------------------------------------------------------------- #
def parse_blob(name: str, data: bytes | str, *, source_name: str = "") -> ScanResult:
    """Parse one blob (bytes or text) and return a :class:`ScanResult`."""
    text = data if isinstance(data, str) else _decode(data)
    label = source_name or name or "input"
    result = ScanResult()
    suffix = Path(name or "").suffix.lower()

    if suffix in (".json", ".jsonl", ".ndjson") and text.lstrip()[:1] in "[{":
        combos, skipped = _json_combos(text, label)
        result.skipped += skipped
        for combo in combos:
            _push(result, combo)
        return result

    block: List[str] = []

    def flush() -> None:
        """Consecutive Netscape rows = one cookie jar = one account."""
        if not block:
            return
        combo = _cookie_combo("\n".join(block), label)
        if combo is not None:
            _push(result, combo)
        else:
            result.skipped += 1
        block.clear()

    for raw_line in text.splitlines():
        if len(result.combos) >= MAX_LINES:
            break
        line = raw_line.strip()
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        if line.startswith("#HttpOnly_") or ("\t" in line and RE_NETSCAPE_ROW.match(line)):
            block.append(line)
            continue
        flush()
        combo = build_combo(line, label)
        if combo is None:
            result.skipped += 1
            continue
        _push(result, combo)
    flush()
    return result


def _push(result: ScanResult, combo: Combo) -> None:
    key = combo_key(combo)
    if key in result.seen:
        result.duplicates += 1
        return
    result.seen.add(key)
    result.combos.append(combo)


def _count_kinds(combos: Sequence[Combo]) -> Tuple[int, int]:
    cookies = sum(1 for c in combos if c.cookies)
    codes = sum(1 for c in combos if not c.cookies and not c.password)
    return cookies, codes


# --------------------------------------------------------------------------- #
# Path scanning
# --------------------------------------------------------------------------- #
def collect_files(path: str | Path) -> List[Path]:
    """Expand a path into text files (recursive for folders)."""
    target = Path(path).expanduser()
    if not target.exists():
        return []
    if target.is_file():
        return [target] if _is_text(target) else []
    files: List[Path] = []
    for entry in sorted(target.rglob("*")):
        if len(files) >= MAX_FILES:
            break
        if not entry.is_file():
            continue
        if any(part in SKIP_DIRS or part.startswith(".") for part in entry.relative_to(target).parts[:-1]):
            continue
        if _is_text(entry):
            files.append(entry)
    return files


def _is_text(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES or suffix in ARCHIVE_SUFFIXES:
        return True
    if suffix == "":
        return True
    return False


def scan_path(path: str | Path, *, source_id: str = "") -> ScanResult:
    """Scan a file **or** a folder (recursively) into combos."""
    target = Path(path).expanduser()
    label = target.name or str(target)
    item = SourceItem(
        id=source_id or f"src-{abs(hash(str(target))) & 0xFFFFFFFF:x}",
        name=label,
        path=str(target.resolve()) if target.exists() else str(target),
        kind="folder" if target.is_dir() else "file",
    )
    result = ScanResult()

    if not target.exists():
        item.error = "not found"
        result.items.append(item)
        return result

    files = collect_files(target)
    item.files = 0
    for file in files:
        try:
            size = file.stat().st_size
        except OSError:
            continue
        if size > MAX_FILE_BYTES:
            item.skipped += 1
            continue
        try:
            data = file.read_bytes()
        except OSError:
            item.skipped += 1
            continue
        rel = str(file.relative_to(target)) if target.is_dir() else file.name
        if file.suffix.lower() in ARCHIVE_SUFFIXES:
            part = scan_archive(data, name=rel, source_id=item.id, source_name=f"{label}/{rel}")
        else:
            part = parse_blob(file.name, data, source_name=rel)
        part.combos and result.extend(part)
        result.duplicates += part.duplicates
        result.skipped += part.skipped
        item.files += 1
        item.size += size

    item.count = len(result.combos)
    item.combos = list(result.combos)
    item.cookies, item.codes = _count_kinds(result.combos)
    if not result.combos and not item.error:
        item.error = "no combos found"
    # an archive already registered itself (with member count) inside scan_archive
    is_archive = target.is_file() and target.suffix.lower() in ARCHIVE_SUFFIXES
    if not is_archive:
        result.items.append(item)
    elif result.items:
        result.items[0].size = item.size
        result.items[0].path = item.path
    return result


def scan_archive(data: bytes, *, name: str = "archive.zip", source_id: str = "",
                 source_name: str = "") -> ScanResult:
    """Read every text member of a zip (nested zips: one level deep)."""
    result = ScanResult()
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        result.items.append(SourceItem(id=source_id or "zip", name=name, kind="archive",
                                       error=f"bad archive: {type(exc).__name__}"))
        return result
    files = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir() or info.file_size > MAX_FILE_BYTES:
                continue
            member = Path(info.filename)
            if any(part in SKIP_DIRS or part.startswith(".") for part in member.parts[:-1]):
                continue
            if not _is_text(member):
                continue
            try:
                payload = archive.read(info)
            except Exception:
                result.skipped += 1
                continue
            if member.suffix.lower() in ARCHIVE_SUFFIXES:
                nested = scan_archive(payload, name=member.name, source_id=source_id,
                                      source_name=f"{source_name or name}/{member.name}")
                result.extend(nested)
                continue
            part = parse_blob(member.name, payload, source_name=f"{source_name or name}/{member.name}")
            result.extend(part)
            files += 1
    result.items.append(SourceItem(
        id=source_id or f"zip-{abs(hash(name)) & 0xFFFFFFFF:x}",
        name=name, kind="archive", files=files, count=len(result.combos),
        cookies=_count_kinds(result.combos)[0], codes=_count_kinds(result.combos)[1],
        combos=list(result.combos),
    ))
    return result


def scan_paths(paths: Iterable[str | Path]) -> ScanResult:
    """Scan several files/folders at once, deduped across all of them."""
    total = ScanResult()
    for path in paths:
        part = scan_path(path)
        total.extend(part)
        total.skipped += part.skipped
    return total


def scan_uploads(files: Sequence[Dict[str, Any]]) -> ScanResult:
    """Scan browser uploads: ``[{"name": "...", "b64": "..."} | {"name","text"}]``."""
    total = ScanResult()
    for entry in files:
        name = str(entry.get("name") or entry.get("path") or "upload.txt")
        if "b64" in entry:
            try:
                data = base64.b64decode(str(entry["b64"]))
            except Exception:
                total.items.append(SourceItem(id=f"up-{abs(hash(name)) & 0xFFFFFFFF:x}",
                                              name=name, kind="upload", error="decode failed"))
                continue
        else:
            data = str(entry.get("text") or "").encode("utf-8")
        suffix = Path(name).suffix.lower()
        if suffix in ARCHIVE_SUFFIXES:
            part = scan_archive(data, name=name)
        else:
            part = parse_blob(name, data)
        part.items = [SourceItem(
            id=f"up-{abs(hash(name + str(len(data)))) & 0xFFFFFFFF:x}",
            name=name, kind="upload", files=1, count=len(part.combos),
            cookies=_count_kinds(part.combos)[0], codes=_count_kinds(part.combos)[1],
            size=len(data), combos=list(part.combos),
        )] + [i for i in part.items if i.kind != "upload"]
        total.extend(part)
        total.skipped += part.skipped
    return total


def describe(combos: Sequence[Combo]) -> Dict[str, int]:
    """Quick breakdown used by every frontend's status line."""
    cookies = sum(1 for c in combos if c.cookies)
    codes = sum(1 for c in combos if not c.cookies and not c.password)
    combos_only = len(combos) - cookies - codes
    return {"total": len(combos), "cookies": cookies, "codes": codes, "combos": combos_only}


__all__ = [
    "SourceItem", "ScanResult", "scan_path", "scan_paths", "scan_archive",
    "scan_uploads", "parse_blob", "build_combo", "classify", "combo_key",
    "collect_files", "describe", "human_size", "TEXT_SUFFIXES", "ARCHIVE_SUFFIXES",
]
