"""Immutable releases: a copy of your app's folder per deploy, so every version can be
started again exactly as it was deployed.

Why: replicas used to run straight from your working folder. After a ``git pull`` of a
broken build that was rolled back, the OLD replicas kept serving, but the next time
one crashed, self-healing restarted it from the folder, which now held the broken
code, still labeled as the old version. Restore after a reboot had the same problem,
and there was no way to go back to an older version at all.

Now each deploy copies the folder to ``RELEASES_DIR/<timestamp>-<version>`` and starts
the replicas from that copy. The spec used (command, env, probes) is stored with the
deployment row. Self-healing, restore and rollback reuse both, the same idea as
Capistrano's ``releases/`` folders or Kamal's rollback to an image already on the host.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import time
from pathlib import Path

from . import bundle
from .spec import Spec

# Only folders we created are ever deleted, even if RELEASES_DIR points somewhere shared.
_OURS = re.compile(r"^(\.tmp-)?\d{13}-[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ReleaseError(ValueError):
    """A snapshot could not be made. The message is safe to show users."""


class _TooBig(Exception):
    pass


def _ignore(exclude: list[str], skip: Path | None):
    def ignore(folder: str, names: list[str]) -> set[str]:
        out = {n for n in names if any(fnmatch.fnmatch(n, pat) for pat in exclude)}
        if skip is not None:
            out |= {n for n in names if (Path(folder) / n).resolve() == skip}
        return out
    return ignore


def snapshot(spec: Spec, version: str, root: str | Path) -> dict:
    """Copy ``spec.cwd`` into a new release folder under ``root``.

    Returns the release record stored with the deployment:
    ``{"spec_json": ..., "path": folder, "bytes": size}``. The stored spec points at the
    copy, so starting it again never reads your working folder.
    """
    src = Path(spec.cwd or ".").resolve()
    if not src.is_dir():
        raise ReleaseError(f"cannot snapshot {src}: not a folder")
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    if root == src or src.is_relative_to(root):
        raise ReleaseError(f"the app folder {src} is inside RELEASES_DIR {root}")
    name = f"{int(time.time() * 1000)}-{version}"
    final = root / name
    tmp = root / f".tmp-{name}"
    limit = int(spec.release.max_mb * 1024 * 1024)
    total = {"bytes": 0}

    def copy(s, d, *, follow_symlinks=True):
        total["bytes"] += os.path.getsize(s)
        if total["bytes"] > limit:
            raise _TooBig
        return shutil.copy2(s, d, follow_symlinks=follow_symlinks)

    # If RELEASES_DIR sits inside the app folder, do not copy it into itself.
    skip = root if root.is_relative_to(src) else None
    try:
        shutil.copytree(src, tmp, symlinks=True, copy_function=copy,
                        ignore=_ignore(spec.release.exclude, skip))
    except _TooBig:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ReleaseError(
            f"{src} is over release.max_mb={spec.release.max_mb:g} MB; add big folders to "
            "release.exclude in deploy.yaml, raise max_mb, or set release.snapshot: false"
        ) from None
    except (OSError, shutil.Error) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ReleaseError(f"cannot snapshot {src}: {e}") from None
    os.rename(tmp, final)            # a half-copied release is never visible
    pinned = spec.model_copy(update={"cwd": str(final)})
    return {"spec_json": pinned.model_dump_json(), "path": str(final), "bytes": total["bytes"]}


def from_bundle(spec: Spec, version: str, root: str | Path, fileobj, digest: str = "") -> dict:
    """Like ``snapshot`` but the code comes from an uploaded bundle (app/bundle.py)
    instead of the folder on this machine. The bundle is the contents of ``spec.cwd``:
    the command, env and probes still come from the deploy.yaml on the server."""
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    name = f"{int(time.time() * 1000)}-{version}"
    final = root / name
    tmp = root / f".tmp-{name}"
    tmp.mkdir()
    try:
        info = bundle.unpack(fileobj, tmp, max_bytes=int(spec.release.max_mb * 1024 * 1024))
    except bundle.BundleError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ReleaseError(str(e)) from None
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ReleaseError(f"cannot unpack the bundle: {e.strerror or e}") from None
    os.rename(tmp, final)            # a half-unpacked release is never visible
    pinned = spec.model_copy(update={"cwd": str(final)})
    short = f", sha256 {digest[:12]}" if digest else ""
    return {"spec_json": pinned.model_dump_json(), "path": str(final), "bytes": info["bytes"],
            "files": info["files"],
            "source": f"code uploaded: {info['files']} files, "
                      f"{max(1, round(info['bytes'] / 1024))} KB{short}"}


def unpinned(spec: Spec) -> dict:
    """Release record for a spec whose code is not copied (``snapshot: false`` or the
    built-in sample): the spec is still stored, so env, command and probes are exact."""
    return {"spec_json": spec.model_dump_json(), "path": None, "bytes": None}


def load(record: dict) -> Spec | None:
    """The spec a deployment row was released with, or None for rows from before
    releases were recorded."""
    raw = record.get("spec_json")
    return Spec.model_validate_json(raw) if raw else None


def available(record: dict) -> bool:
    """Can this deployment be started again exactly? Needs its stored spec and, for a
    snapshot, its folder still on disk (not pruned)."""
    if not record.get("spec_json"):
        return False
    path = record.get("release_path")
    return path is None or Path(path).is_dir()


def prune(root: str | Path, keep_paths: set[str]) -> list[str]:
    """Delete release folders under ``root`` that are not in ``keep_paths`` (and any
    leftover half-copied ``.tmp-`` folders). Returns the deleted folder names."""
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        return []
    keep = {str(Path(p).resolve()) for p in keep_paths if p}
    gone = []
    for child in root.iterdir():
        if (_OURS.match(child.name) and child.is_dir() and not child.is_symlink()
                and str(child.resolve()) not in keep):
            shutil.rmtree(child, ignore_errors=True)
            gone.append(child.name)
    return sorted(gone)
