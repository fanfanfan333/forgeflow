"""INC43 S4 — the DOCX artifact blob store (design §4 ruling: bytes ≠ payload).

Why this module exists
----------------------
A real DOCX is tens of kilobytes. The runtime bounds every stored tool
``payload`` at ``tool_executor.MAX_PAYLOAD_CHARS`` (4000) — a base64 DOCX would
therefore be replaced by a ``{"truncated": True, "preview": ...}`` envelope and
the ``content`` key would vanish, so the deliverable could **never** be
projected (a permanent false empty state). So the bytes live here, on disk,
outside the project tree, and the run payload carries only a small
``artifact_ref`` (``"<sha256[:2]>/<sha256>.docx"``).

The store is content-addressed and idempotent (same bytes ⇒ same ref), and the
root is refused when it resolves inside the ForgeFlow checkout — the same
guard-rail idea as ``resources/storage.py::_is_within_project`` (AC-11: a task
may never write the platform tree).
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from forgeflow.config import get_settings

__all__ = ["DocArtifactStore", "DocStorePathError"]

#: The ForgeFlow checkout root — a blob root must never live under it.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DocStorePathError(ValueError):
    """Raised when the document store root resolves inside the project tree."""


def _fsync_dir(path: Path) -> None:
    """Fsync a directory so an entry change inside it (rename, creation)
    is durable across a crash — fsyncing the *file* alone does not make
    the directory entry that names it durable.

    Skips ONLY where the platform cannot open directories at all
    (Windows: there is no directory-fsync primitive, so there is
    nothing honest to do beyond the rename itself).  Everywhere else
    a failure is real and propagates: an ``os.open`` failure
    (permissions, fd exhaustion, …) raises just like an fsync failure
    on an opened directory — silently treating either as "platform
    unsupported" would let a caller believe a write is durable when
    nothing confirmed it.  The caller asked for durability and must
    not be told the write is durable when the filesystem says it is
    not.
    """
    if os.name == "nt":  # pragma: no cover — Windows has no dir fsync
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_parents(path: Path) -> list[Path]:
    """``mkdir -p`` for ``path``; return the directories that did not
    exist beforehand (deepest first), so the caller can fsync each new
    directory's parent and make the new entries durable."""
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:  # reached the filesystem root
            break
        cursor = cursor.parent
    if missing:
        path.mkdir(parents=True, exist_ok=True)
    return missing


def _resolve_storage_path(path: Path) -> Path:
    """Resolve a filesystem path even beyond the legacy Windows path limit."""
    if os.name != "nt":
        return path.resolve()
    # The extended namespace requires absolute, normalized paths. Apply it
    # before realpath so existing symlinks/junctions are still resolved for
    # containment, and keep it on paths returned for IO, including downloads.
    normal = os.path.abspath(path)
    extended = "\\\\?\\"
    if not normal.startswith(extended):
        if normal.startswith("\\\\"):
            normal = extended + "UNC\\" + normal[2:]
        else:
            normal = extended + normal
    return Path(normal).resolve()


def _is_within_project(path: Path) -> bool:
    """True when ``path`` resolves inside the ForgeFlow checkout."""
    try:
        resolved = _resolve_storage_path(path)
    except OSError:  # pragma: no cover — an unresolvable path is treated as unsafe
        return True
    root = _resolve_storage_path(_PROJECT_ROOT)
    return resolved == root or root in resolved.parents


class DocArtifactStore:
    """Content-addressed, filesystem-backed store for DOCX deliverable bytes."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        base = Path(root) if root is not None else get_settings().resource_store_path()
        self._root = Path(base) / "documents"
        if _is_within_project(self._root):
            raise DocStorePathError(
                f"文档产物存储根目录必须位于 ForgeFlow 工程树之外：{self._root}"
            )

    @property
    def root(self) -> Path:
        # Maintenance callers walk the tree too, not just put/get.
        return _resolve_storage_path(self._root) if os.name == "nt" else self._root

    def resolve(self, ref: str) -> Path:
        """Resolve a stored artifact reference without allowing a directory escape."""
        path = self._path_for(ref)
        if not path.is_file():
            raise ValueError("Artifact content unavailable")
        return path

    def _path_for(self, ref: str) -> Path:
        rel = str(ref).replace("\\", "/")
        if not rel or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
            raise ValueError("产物引用必须来自已保存的结果，不能使用 URL 或绝对文件路径")
        path = _resolve_storage_path(self._root / rel)
        if _resolve_storage_path(self._root) not in path.parents:
            raise ValueError("产物引用超出当前存储范围")
        return path

    @staticmethod
    def ref_for(data: bytes | bytearray, suffix: str = ".docx") -> str:
        """The ``artifact_ref`` :meth:`put` would return for these bytes.

        Pure (no I/O): lets a caller learn the reference — and whether
        the blob already exists — *before* deciding to write, e.g. a
        fenced store commit that must only write its blob after its
        fencing check has passed, and must remove exactly the blob it
        created when the commit is then refused.
        """
        ext = str(suffix or "").strip()
        if not ext.startswith(".") or "/" in ext or "\\" in ext or ".." in ext:
            raise ValueError(f"非法产物后缀：{suffix!r}")
        digest = hashlib.sha256(bytes(data)).hexdigest()
        return f"{digest[:2]}/{digest}{ext}"

    def put(self, data: bytes, suffix: str = ".docx") -> str:
        """Persist ``data`` and return its content-addressed ``artifact_ref``.

        Returns ``"<sha256[:2]>/<sha256><suffix>"`` — stable and idempotent, so
        re-saving identical bytes yields the same reference. ``suffix`` is
        **additive** (INC44 §2.2): the default ``".docx"`` reproduces the
        historical behaviour byte-for-byte (every existing call / assertion is
        unchanged), while a PPTX uses ``".pptx"`` and a text deliverable
        ``".txt"``. The suffix is sanitised to a bare ``.<ext>`` token so it can
        never smuggle a directory into the path.
        """
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError("文档字节为空")
        payload = bytes(data)
        ref = self.ref_for(payload, suffix=suffix)
        target = self._path_for(ref)
        # Durability of the directory entries: a directory created here
        # (the shard dir, the store root, …) is only crash-durable once
        # its PARENT has been fsynced, so fsync the parent of every
        # directory this call actually created.
        for created_dir in _mkdir_parents(target.parent):
            _fsync_dir(created_dir.parent)
        if target.exists() and target.stat().st_size == len(payload):
            # The bytes are already stored, but this put re-references
            # them *now*: refresh the mtime so the blob does not look
            # ancient to the orphan-blob report's grace rule (or a
            # future GC) while it is in fact live again.  A utime
            # failure propagates — put must not claim it maintained
            # the blob when the filesystem refused.
            os.utime(target)
            return ref
        # Atomic write: a reader never observes a half-written blob.
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
            # The rename is only durable once the containing directory
            # is fsynced — without this, a crash can roll back the
            # entry even though the file bytes were fsynced.
            _fsync_dir(target.parent)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:  # pragma: no cover
                    pass
        return ref

    def get(self, ref: str) -> bytes:
        """Read back the stored bytes for a reference."""
        return self._path_for(ref).read_bytes()

    def exists(self, ref: str) -> bool:
        return self._path_for(ref).exists()

    def delete(self, ref: str) -> bool:
        """Remove a blob; True when a file was actually removed.

        Exists for orphan cleanup: a fenced store commit that wrote
        its blob and was then refused must be able to take the blob
        back out, so a refused write leaves nothing behind.  Callers
        are responsible for only deleting references they created and
        that nothing else points at (content addressing means the
        same bytes elsewhere share the reference).
        """
        path = self._path_for(ref)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True
