# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
"""Optional evidence dependency tracking. Existing receipts remain conservative."""
from pathlib import Path, PurePosixPath
import hashlib


def capture_scope(root, paths):
    root = Path(root)
    if not isinstance(paths, list) or not paths or len(paths) > 100 or any(not isinstance(p,str) for p in paths):
        raise ValueError('EVIDENCE_DEPENDENCIES_REQUIRED')
    selected = sorted(set(['inputs', *paths]))
    files = {}
    for rel in selected:
        q = PurePosixPath(rel)
        if q.is_absolute() or '..' in q.parts or '\\' in rel or not q.parts or q.parts[0] not in {'inputs','outputs'} or str(q) != rel:
            raise ValueError('EVIDENCE_DEPENDENCY_SCOPE')
        p = root / rel
        if not p.exists(): raise ValueError('EVIDENCE_DEPENDENCY_MISSING')
        for parent in [p, *p.parents]:
            if parent == root: break
            if parent.is_symlink(): raise ValueError('EVIDENCE_DEPENDENCY_SYMLINK')
        rows = [p] if p.is_file() else sorted(p.rglob('*'))
        for item in rows:
            if item.is_symlink(): raise ValueError('EVIDENCE_DEPENDENCY_SYMLINK')
            if item.is_dir(): continue
            if not item.is_file(): raise ValueError('EVIDENCE_DEPENDENCY_NONREGULAR')
            raw = item.read_bytes()
            files[item.relative_to(root).as_posix()] = {'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)}
    return {'paths':selected,'files':files}


def receipt_current(root, receipt, workspace_digest):
    scope = receipt.get('dependency_scope')
    if scope is None: return receipt.get('workspace_sha256') == workspace_digest
    try: return capture_scope(root, scope['paths']) == scope
    except (OSError,ValueError,KeyError,TypeError): return False
