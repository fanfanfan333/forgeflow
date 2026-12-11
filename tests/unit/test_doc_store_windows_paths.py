"""Windows document and evidence lifecycle using long configured paths."""

import os

import pytest

from forgeflow.documents import store as store_mod
from forgeflow.documents.store import DocArtifactStore, DocStorePathError


@pytest.mark.skipif(os.name != "nt", reason="requires Windows filesystem semantics")
def test_long_windows_path_keeps_full_artifact_lifecycle(tmp_path):
    # Keep each component beneath NTFS's own component limit. Deep configured
    # roots plus the evidence scope and artifact digests exceed legacy MAX_PATH.
    base = tmp_path / ("s" * 74) / ("e" * 74)
    store = DocArtifactStore(base)
    payload = b"synthetic Windows evidence"
    ref = store.ref_for(payload, ".json")
    assert len(str(base / "documents" / ref)) > 260

    assert store.put(payload, ".json") == ref
    assert store.put(payload, ".json") == ref
    assert store.exists(ref)
    assert store.get(ref) == payload
    resolved = store.resolve(ref)
    assert resolved.read_bytes() == payload
    assert str(resolved).startswith("\\\\?\\")
    assert str(store.root).startswith("\\\\?\\")
    assert store.delete(ref)
    assert not store.exists(ref)
    assert not store.delete(ref)


@pytest.mark.skipif(os.name != "nt", reason="requires Windows filesystem semantics")
def test_windows_path_canonicalization_preserves_project_and_scope_guards(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(store_mod, "_PROJECT_ROOT", project)
    with pytest.raises(DocStorePathError):
        DocArtifactStore(project / "assets" / ".." / "evidence")

    store = DocArtifactStore(tmp_path / "outside")
    for ref in ("../read.txt", r"\\?\C:\read.txt"):
        with pytest.raises(ValueError):
            store.resolve(ref)
