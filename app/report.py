"""Deploy report: everything about one deploy on one page.

Answers the questions people ask after a deploy, especially a failed one: what changed
compared with the release it was meant to replace (config and code files), how long each
step took, and what the controller saw (readiness, smoke checks, canary numbers, traffic).

Config changes come from the spec stored with every deploy (``spec_json``). Code changes
compare the two release folders file by file. Values that may be secret (``env``, check
``headers`` and ``body``) are never shown: only that they were added, removed or changed.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path

# Spec fields whose values may hold secrets: reported as changed, never shown.
_SECRET_PARTS = ("env", "headers", "body")
# Fields that differ on every release by design and say nothing about what changed.
_IGNORED = ("cwd",)
MAX_FILES = 100


def _flatten(value, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    if isinstance(value, dict):
        if not value and prefix:
            out[prefix] = {}
        for k, v in value.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, list) and not all(isinstance(v, (str, int, float)) for v in value):
        if not value and prefix:
            out[prefix] = []
        for i, v in enumerate(value):
            out.update(_flatten(v, f"{prefix}.{i}"))
    else:
        out[prefix] = value
    return out


def _secret(key: str) -> bool:
    parts = key.split(".")
    return any(p in _SECRET_PARTS for p in parts[:-1]) or parts[-1] in _SECRET_PARTS


def _show(v) -> str:
    return json.dumps(v) if not isinstance(v, str) else v


def spec_changes(old_json: str | None, new_json: str | None) -> list[dict]:
    """Field-level changes between two stored specs, e.g.
    ``{"field": "replicas", "change": "changed", "from": "2", "to": "3"}``. Secret-looking
    fields carry no ``from``/``to``."""
    if not old_json or not new_json:
        return []
    old = _flatten(json.loads(old_json))
    new = _flatten(json.loads(new_json))
    out = []
    for key in sorted(set(old) | set(new)):
        if key.split(".")[0] in _IGNORED:
            continue
        a, b = old.get(key, _MISSING), new.get(key, _MISSING)
        if a == b:
            continue
        kind = "added" if a is _MISSING else "removed" if b is _MISSING else "changed"
        row = {"field": key, "change": kind}
        if _secret(key):
            row["hidden"] = True
        else:
            if a is not _MISSING:
                row["from"] = _show(a)
            if b is not _MISSING:
                row["to"] = _show(b)
        out.append(row)
    return out


class _Missing:
    pass


_MISSING = _Missing()


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _files(root: Path) -> dict[str, Path]:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(root).as_posix()] = p
    return out


@lru_cache(maxsize=64)
def _file_changes_cached(old: str, new: str, _old_mtime: float, _new_mtime: float) -> dict:
    a, b = _files(Path(old)), _files(Path(new))
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = sorted(k for k in set(a) & set(b)
                     if a[k].stat().st_size != b[k].stat().st_size
                     or _digest(a[k]) != _digest(b[k]))
    return {"available": True, "added": added[:MAX_FILES], "removed": removed[:MAX_FILES],
            "changed": changed[:MAX_FILES], "counts": {"added": len(added),
                                                       "removed": len(removed),
                                                       "changed": len(changed)},
            "unchanged": len(set(a) & set(b)) - len(changed)}


def file_changes(old_path: str | None, new_path: str | None) -> dict:
    """Files added, removed and changed between two release folders. Release folders are
    immutable, so the result is cached per pair."""
    if not old_path or not new_path:
        return {"available": False, "reason": "code is not copied per release "
                                              "(release.snapshot: false or the built-in sample)"}
    old, new = Path(old_path), Path(new_path)
    if not old.is_dir() or not new.is_dir():
        return {"available": False, "reason": "one of the release folders was pruned "
                                              "(only release.keep successful releases stay on disk)"}
    try:
        return _file_changes_cached(str(old), str(new), old.stat().st_mtime, new.stat().st_mtime)
    except OSError as e:
        return {"available": False, "reason": f"cannot read a release folder: {e.strerror or e}"}


def _ts(v) -> datetime | None:
    if isinstance(v, datetime):
        return v
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def build(row: dict, events: list[dict], previous: dict | None) -> dict:
    """The full report for one deployment row (see GET /api/deploys/{id})."""
    start, end = _ts(row.get("started_at")), _ts(row.get("finished_at"))
    timeline = []
    for e in events:
        t = _ts(e.get("ts"))
        timeline.append({**e, "at_s": round((t - start).total_seconds(), 2)
                         if t and start else None})
    prev = None
    changes = None
    if previous:
        prev = {"id": previous["id"], "version": previous["version"]}
        changes = {"spec": spec_changes(previous.get("spec_json"), row.get("spec_json")),
                   "files": file_changes(previous.get("release_path"), row.get("release_path"))}
    return {
        "deploy": {k: v for k, v in row.items() if k != "spec_json"},
        "duration_s": round((end - start).total_seconds(), 2) if start and end else None,
        "previous": prev,
        "changes": changes,
        "events": events,
        "timeline": timeline,
    }


def render_text(rep: dict) -> str:
    """Plain-text version of the report, for the CLI."""
    d = rep["deploy"]
    lines = [f"deploy #{d['id']}  {d['version']}  {d['status']}  ({d['strategy']})"]
    if rep.get("duration_s") is not None:
        lines.append(f"took {rep['duration_s']:.1f} s")
    if d.get("note"):
        lines.append(f"result: {d['note']}")
    prev, ch = rep.get("previous"), rep.get("changes")
    if not prev:
        lines.append("\nfirst release: nothing to compare with")
    else:
        lines.append(f"\nchanges since #{prev['id']} ({prev['version']}):")
        spec = ch["spec"]
        if not spec:
            lines.append("  config: no changes")
        for c in spec:
            if c.get("hidden"):
                lines.append(f"  config {c['field']}: {c['change']} (value hidden)")
            elif c["change"] == "changed":
                lines.append(f"  config {c['field']}: {c['from']} -> {c['to']}")
            else:
                lines.append(f"  config {c['field']}: {c['change']} "
                             f"{c.get('to', c.get('from', ''))}")
        files = ch["files"]
        if not files.get("available"):
            lines.append(f"  code: not compared, {files.get('reason')}")
        elif not any(files["counts"].values()):
            lines.append(f"  code: no changes ({files['unchanged']} files)")
        else:
            for kind in ("changed", "added", "removed"):
                for name in files[kind]:
                    lines.append(f"  code {kind}: {name}")
                extra = files["counts"][kind] - len(files[kind])
                if extra > 0:
                    lines.append(f"  ...and {extra} more {kind}")
    lines.append("\ntimeline:")
    for e in rep["timeline"]:
        at = "" if e.get("at_s") is None else f"+{e['at_s']:6.2f}s"
        lines.append(f"  {at:>9}  {e['message']}")
    return "\n".join(lines)
