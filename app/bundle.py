"""Code bundles: a gzipped tar of your app folder, uploaded to the control plane.

This is how a CI job on a machine that is NOT your server (for example a GitHub-hosted
runner) ships code: it packs the checked-out folder, POSTs it to ``/api/deploy/bundle``,
and the control plane unpacks it straight into a new release folder (see
app/releases.py), then rolls it out with the usual readiness -> smoke -> switch safety.
No SSH key, no git remote on the server, no image registry.

Standard library only, so the GitHub Action can import it without installing anything.

Unpacking treats the upload as untrusted even though it needs the API token:
  * Python's ``data`` extraction filter refuses absolute paths, ``..`` escapes, links
    pointing outside the folder, and device files or pipes;
  * the uncompressed size and the number of files are checked against limits BEFORE
    anything is written, so a small "tar bomb" cannot fill the disk.
"""
from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import os
import tarfile
from pathlib import Path

# Also the default of release.exclude in deploy.yaml (app/spec.py imports it).
DEFAULT_EXCLUDE = [".git", ".data", "__pycache__", "*.pyc", ".venv", "venv", ".pytest_cache",
                   ".mypy_cache", ".ruff_cache", ".DS_Store"]
MAX_FILES = 50_000


class BundleError(ValueError):
    """The bundle is invalid or too big. The message is safe to show users."""


def _excluded(name: str, exclude: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in exclude)


def pack(folder: str | Path, exclude: list[str] | None = None) -> bytes:
    """Gzipped tar of ``folder``'s contents (paths relative to it), skipping names that
    match ``exclude`` at any depth. Owners and timestamps are normalized, so packing
    the same files twice gives the same bytes."""
    root = Path(folder).resolve()
    if not root.is_dir():
        raise BundleError(f"{folder} is not a folder")
    exclude = DEFAULT_EXCLUDE if exclude is None else exclude
    buf = io.BytesIO()

    def clean(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0
        return info

    # mtime=0 in the gzip header too, so the bytes (and the sha256) are reproducible.
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=6) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not _excluded(d, exclude))
            for name in sorted(filenames):
                if _excluded(name, exclude):
                    continue
                full = Path(dirpath) / name
                tar.add(full, arcname=str(full.relative_to(root)), recursive=False,
                        filter=clean)
            for d in dirnames:
                full = Path(dirpath) / d
                if full.is_symlink():          # os.walk does not descend into it; keep link
                    tar.add(full, arcname=str(full.relative_to(root)), recursive=False,
                            filter=clean)
    return buf.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def unpack(fileobj, dest: str | Path, *, max_bytes: int, max_files: int = MAX_FILES) -> dict:
    """Extract a gzipped tar from ``fileobj`` into the empty folder ``dest``.

    Returns ``{"files": n, "bytes": uncompressed size}``. Raises BundleError for
    anything unsafe or over the limits; ``dest`` may then hold partial files and
    should be deleted by the caller.
    """
    dest = Path(dest)
    try:
        with tarfile.open(fileobj=fileobj, mode="r:gz") as tar:
            members = []
            total = 0
            for m in tar:                                   # streams; nothing written yet
                if len(members) >= max_files:
                    raise BundleError(f"bundle has more than {max_files} files")
                if m.isfile():
                    total += m.size
                    if total > max_bytes:
                        raise BundleError(
                            f"bundle unpacks to more than {max_bytes / 1024 / 1024:g} MB "
                            "(release.max_mb in deploy.yaml)")
                members.append(m)
            if not members:
                raise BundleError("bundle is empty")
            try:
                tar.extractall(dest, members=members, filter="data")
            except tarfile.FilterError as e:
                bad = getattr(getattr(e, "tarinfo", None), "name", "?")
                raise BundleError(f"refused unsafe entry {bad!r} "
                                  f"({e.__class__.__name__})") from None
    except BundleError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as e:
        raise BundleError(f"not a valid .tar.gz bundle ({e.__class__.__name__})") from None
    return {"files": sum(1 for m in members if m.isfile()), "bytes": total}
