# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
# Modified from PHOENIX VUC 0.6.1 for local-only Community staging (2026-12-28).
"""Additive requirement traceability and checkpoint closure, compatible with /1."""
from pathlib import Path
import hashlib,json
def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")

def sha(raw):return hashlib.sha256(raw).hexdigest()

def validate_requirements(document,literal,criteria):
    if document.get('schema')!='phoenix.requirements/1':raise ValueError('REQUIREMENTS_SCHEMA')
    review=document.get('review',{})
    if review.get('all_user_requirements_mapped') is not True or not isinstance(review.get('rationale'),str) or not review['rationale'].strip():raise ValueError('REQUIREMENTS_REVIEW_REQUIRED')
    rows=document.get('requirements');seen=set();covered=set()
    if not isinstance(rows,list) or not rows or len(rows)>100:raise ValueError('REQUIREMENTS_ROWS')
    for row in rows:
        if not isinstance(row,dict):raise ValueError('REQUIREMENT_ROW')
        rid=row.get('id');quote=row.get('quote');cs=row.get('criteria')
        if not isinstance(rid,str) or not rid.strip() or rid in seen:raise ValueError('REQUIREMENT_ID')
        seen.add(rid)
        if not isinstance(quote,str) or not quote.strip() or quote not in literal:raise ValueError('REQUIREMENT_SOURCE_QUOTE')
        if not isinstance(cs,list) or not cs or any(not isinstance(c,str) for c in cs) or not set(cs)<=set(criteria):raise ValueError('REQUIREMENT_CRITERIA')
        if not isinstance(row.get('deliverable'),str) or not row['deliverable'].strip():raise ValueError('REQUIREMENT_DELIVERABLE')
        covered.update(cs)
    if covered!=set(criteria):raise ValueError('REQUIREMENT_COVERAGE')
    return {'status':'MAPPED_HOST_REVIEWED','requirements':len(rows),'semantic_completeness':'Host review; hashes cannot prove absence of omitted intentions.'}

def material_fingerprint(mission):
    files={}
    for root in [mission/'state.json',mission/'workspace',mission/'native',mission/'turn_receipts']:
        if not root.exists():continue
        for p in ([root] if root.is_file() else sorted(root.rglob('*'))):
            if p.is_symlink():raise ValueError('CLOSURE_SYMLINK')
            if p.is_dir():continue
            if not p.is_file():raise ValueError('CLOSURE_NONREGULAR')
            files[p.relative_to(mission).as_posix()]=sha(p.read_bytes())
    return sha(canonical(files))

def closure_status(mission):
    state=json.loads((mission/'state.json').read_text())['state']
    return {'status':'LOCAL_DONE' if state['phase']=='DONE' else 'WORK_IN_PROGRESS','local_phase':state['phase'], 'remote_persistence':False}

def close_command(args,mission):
    if args.command!='close-status':raise ValueError('COMMUNITY_REMOTE_CLOSURE_NOT_AVAILABLE')
    return closure_status(mission)
