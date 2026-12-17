"""Result storage: hits, per-status lists, JSONL, CSV and resume state.

Layout under ``results/``::

    hits.txt            everything that came back VALID or HIT
    balance.txt         one file per module (module name)
    valid.txt           status == VALID
    invalid.txt         status == INVALID
    results.jsonl       every field of every result (machine readable)
    results.csv         flat CSV for Excel
    done.txt            combo hashes already checked (resume)

Every write goes through one lock, so 200 threads writing hits never corrupt a
file — the old builds lost hits by appending from worker threads without it.
"""
from __future__ import annotations

import csv
import hashlib
import json
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .models import GOOD_STATUSES, Result, Status


def key_of(module: str, combo: str) -> str:
    return hashlib.sha1(f"{module}|{combo}".encode("utf-8", "ignore")).hexdigest()


class Storage:
    def __init__(self, root: str | Path, *, save_json: bool = True,
                 hits_file: str = "hits.txt", resume: bool = True) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.save_json = save_json
        self.hits_path = self.root / (hits_file or "hits.txt")
        self.jsonl_path = self.root / "results.jsonl"
        self.csv_path = self.root / "results.csv"
        self.done_path = self.root / "done.txt"
        self._lock = threading.RLock()
        self._done: set[str] = set()
        self._csv_ready = self.csv_path.exists() and self.csv_path.stat().st_size > 0
        if resume:
            self._load_done()

    # -- resume ----------------------------------------------------------- #
    def _load_done(self) -> None:
        if not self.done_path.exists():
            return
        try:
            with self.done_path.open("r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    line = line.strip()
                    if line:
                        self._done.add(line)
        except Exception:
            pass

    def already_done(self, module: str, combo: str) -> bool:
        return key_of(module, combo) in self._done

    def mark_done(self, module: str, combo: str) -> None:
        key = key_of(module, combo)
        with self._lock:
            if key in self._done:
                return
            self._done.add(key)
            try:
                with self.done_path.open("a", encoding="utf-8") as handle:
                    handle.write(key + "\n")
            except Exception:
                pass

    @property
    def done_count(self) -> int:
        return len(self._done)

    # -- writes ----------------------------------------------------------- #
    def save(self, result: Result) -> None:
        if result.status == Status.SKIPPED:
            return
        line = result.line()
        with self._lock:
            if result.status in GOOD_STATUSES:
                self._append(self.hits_path, line)
            self._append(self.root / f"{result.module}.txt", line)
            if result.status == Status.VALID:
                self._append(self.root / "valid.txt", line)
            elif result.status == Status.INVALID:
                self._append(self.root / "invalid.txt", line)
            if self.save_json:
                try:
                    with self.jsonl_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")
                    self._append_csv(result)
                except Exception:
                    pass
        self.mark_done(result.module, result.combo or result.email)

    def _append(self, path: Path, line: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass

    def _append_csv(self, result: Result) -> None:
        fields = ["checked", "module", "email", "status", "detail", "duration", "proxy"]
        with self.csv_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            if not self._csv_ready:
                writer.writerow(fields + ["data"])
                self._csv_ready = True
            writer.writerow([
                result.checked, result.module, result.email, result.status,
                result.detail, result.duration, result.proxy,
                json.dumps(result.data, ensure_ascii=False),
            ])

    # -- reads ------------------------------------------------------------ #
    def read_hits(self, limit: int = 0) -> List[str]:
        if not self.hits_path.exists():
            return []
        lines = self.hits_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        return lines[-limit:] if limit else lines

    def summary(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        if not self.jsonl_path.exists():
            return counts
        for line in self.jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                payload = json.loads(line)
            except Exception:
                continue
            status = payload.get("status", "?")
            counts[status] = counts.get(status, 0) + 1
        return counts

    def clear(self) -> None:
        with self._lock:
            for path in self.root.glob("*"):
                if path.is_file():
                    try:
                        path.unlink()
                    except Exception:
                        pass
            self._done.clear()
            self._csv_ready = False

    def paths(self) -> Dict[str, str]:
        return {
            "dir": str(self.root),
            "hits": str(self.hits_path),
            "jsonl": str(self.jsonl_path),
            "csv": str(self.csv_path),
        }
