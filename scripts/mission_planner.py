#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
# Modified from PHOENIX VUC 0.6.1 for local-only Community staging (2026-12-28).
"""PHOENIX Deep Agent 1.1 planner and delegation supervisor for VUC.

This community candidate wraps the original deep_agent.py runtime directly. It adds a persisted task DAG,
adaptive plan updates, evidence-gated task completion, typed delegation and
checkpoint-preserved planner state. The active ChatGPT model remains the reasoning
provider; host tools perform delegated actions under their existing permissions.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

VERSION = "1.2.0"
SCHEMA = "phoenix.deep-agent.plan/1"
OWNER = "vuc-community-local"
MAX_TASKS = 40
MAX_TEXT = 12000
TERMINAL = {"DONE", "FAILED", "BLOCKED"}


def runtime_scripts():
    here = Path(__file__).resolve().parent
    return here

sys.path.insert(0, str(runtime_scripts()))
from operational_contract import validate_requirements, closure_status, close_command
from evidence_scope import receipt_current


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("PLANNER_SYMLINK_DESTINATION")
    data = canonical(value)
    fd, temp = tempfile.mkstemp(prefix=".planner-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_json(path: Path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("PLANNER_INVALID_JSON_FILE")
    return json.loads(path.read_text(encoding="utf-8"))


def text(value, field, limit=MAX_TEXT):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError("INVALID_" + field.upper())
    return value.strip()


def slug(value, field="ID"):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise ValueError("INVALID_" + field.upper())
    return value


def script_dir():
    return Path(__file__).resolve().parent


def mission_dir(base, mission):
    path = Path(base).expanduser().resolve() / "missions" / slug(mission, "MISSION_ID")
    if path.is_symlink() or not path.is_dir():
        raise ValueError("MISSION_DIRECTORY_INVALID")
    return path


def planner_dir(mission):
    return mission / "native" / "phoenix-planner"


def plan_path(mission):
    return planner_dir(mission) / "plan.json"


def journal_path(mission):
    return planner_dir(mission) / "events.jsonl"


@contextlib.contextmanager
def planner_lock(mission):
    if mission.is_symlink() or (mission / "native").is_symlink():
        raise ValueError("PLANNER_PARENT_SYMLINK")
    root = planner_dir(mission)
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("PLANNER_DIRECTORY_SYMLINK")
    lock_path = root / ".lock"
    if lock_path.is_symlink():
        raise ValueError("PLANNER_LOCK_SYMLINK")
    with lock_path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def append_event(mission, event):
    path = journal_path(mission)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("PLANNER_JOURNAL_SYMLINK")
    row = {"timestamp": time.time(), **event}
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def state_read(mission):
    envelope = read_json(mission / "state.json")
    state = envelope.get("state")
    if not isinstance(state, dict) or sha(canonical(state)) != envelope.get("sha256"):
        raise ValueError("MISSION_STATE_DIGEST_MISMATCH")
    if state.get("mission_id") != mission.name:
        raise ValueError("MISSION_STATE_ID_MISMATCH")
    return state


def load_plan(mission):
    path = plan_path(mission)
    if not path.exists():
        return None
    env = read_json(path)
    plan = env.get("plan")
    if not isinstance(plan, dict) or sha(canonical(plan)) != env.get("sha256"):
        raise ValueError("PLANNER_STATE_DIGEST_MISMATCH")
    if plan.get("schema") != SCHEMA or plan.get("mission_id") != mission.name:
        raise ValueError("PLANNER_STATE_IDENTITY_MISMATCH")
    return plan


def save_plan(mission, plan):
    plan["updated_at"] = time.time()
    atomic_json(plan_path(mission), {"plan": plan, "sha256": sha(canonical(plan))})


def run_orchestrator(command, args):
    script = script_dir() / "deep_agent.py"
    if not script.is_file():
        raise ValueError("ORCHESTRATOR_SCRIPT_MISSING")
    proc = subprocess.run([sys.executable, str(script), command, *args], capture_output=True, text=True, timeout=3600)
    try:
        result = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("ORCHESTRATOR_INVALID_JSON:" + (proc.stderr or str(exc))[:500]) from exc
    if proc.returncode != 0 or result.get("status") == "ERROR":
        raise ValueError(result.get("error") or proc.stderr or "ORCHESTRATOR_FAILED")
    return result


def validate_task_rows(rows, criteria, existing_ids=None):
    if not isinstance(rows, list) or not rows or len(rows) > MAX_TASKS:
        raise ValueError("PLAN_TASK_COUNT")
    existing_ids = set(existing_ids or [])
    seen = set(existing_ids)
    normalized = []
    required = {"id", "title", "objective", "depends_on", "acceptance", "role", "capability_hints", "max_attempts"}
    for row in rows:
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("PLAN_TASK_FIELDS")
        tid = slug(row["id"], "TASK_ID")
        if tid in seen:
            raise ValueError("PLAN_DUPLICATE_TASK_ID:" + tid)
        seen.add(tid)
        deps = row["depends_on"]
        accepts = row["acceptance"]
        hints = row["capability_hints"]
        if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps) or len(deps) != len(set(deps)):
            raise ValueError("PLAN_DEPENDENCIES_INVALID")
        if not isinstance(accepts, list) or not accepts or len(accepts) != len(set(accepts)) or not set(accepts) <= set(criteria):
            raise ValueError("PLAN_ACCEPTANCE_INVALID")
        if not isinstance(hints, list) or len(hints) > 12:
            raise ValueError("PLAN_CAPABILITY_HINTS_INVALID")
        attempts = row["max_attempts"]
        if type(attempts) is not int or not 1 <= attempts <= 5:
            raise ValueError("PLAN_MAX_ATTEMPTS_INVALID")
        normalized.append({
            "id": tid,
            "title": text(row["title"], "TASK_TITLE", 160),
            "objective": text(row["objective"], "TASK_OBJECTIVE", 4000),
            "depends_on": [slug(x, "DEPENDENCY_ID") for x in deps],
            "acceptance": accepts,
            "role": text(row["role"], "TASK_ROLE", 100),
            "capability_hints": [text(x, "CAPABILITY_HINT", 200) for x in hints],
            "max_attempts": attempts,
            "attempts": 0,
            "status": "PENDING",
            "evidence": [],
        })
    all_ids = existing_ids | {x["id"] for x in normalized}
    for row in normalized:
        if any(dep not in all_ids or dep == row["id"] for dep in row["depends_on"]):
            raise ValueError("PLAN_UNKNOWN_OR_SELF_DEPENDENCY")
    return normalized


def assert_acyclic(tasks):
    by_id = {x["id"]: x for x in tasks}
    visiting, visited = set(), set()
    def visit(tid):
        if tid in visiting:
            raise ValueError("PLAN_DEPENDENCY_CYCLE")
        if tid in visited:
            return
        visiting.add(tid)
        for dep in by_id[tid]["depends_on"]:
            if dep not in by_id:
                raise ValueError("PLAN_DEPENDENCY_NOT_FOUND")
            visit(dep)
        visiting.remove(tid)
        visited.add(tid)
    for tid in by_id:
        visit(tid)


def ready_tasks(plan):
    done = {x["id"] for x in plan["tasks"] if x["status"] == "DONE"}
    return [x["id"] for x in plan["tasks"] if x["status"] in {"PENDING", "ACTIVE"} and set(x["depends_on"]) <= done]


def workspace_manifest(root):
    result = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("PLANNER_WORKSPACE_SYMLINK")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("PLANNER_WORKSPACE_NONREGULAR")
        raw = path.read_bytes()
        result[path.relative_to(root).as_posix()] = {"sha256": sha(raw), "bytes": len(raw)}
    return result


def verified_criteria(mission, state):
    current = sha(canonical(workspace_manifest(mission / "workspace")))
    valid = {}
    for receipt in state.get("receipts", []):
        if receipt.get("kind") == "verify" and receipt_current(mission / "workspace", receipt, current):
            for criterion in receipt.get("criteria", []):
                if receipt.get("status") == "PASS":
                    valid[criterion] = receipt.get("action_id")
                else:
                    valid.pop(criterion, None)
    return valid


def validate_evidence(mission, state, task, evidence):
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("TASK_COMPLETION_REQUIRES_EVIDENCE")
    verified = verified_criteria(mission, state)
    receipts = {x.get("action_id"): x for x in state.get("receipts", []) if x.get("status") == "PASS"}
    seen = set()
    evidenced_criteria = set()
    normalized = []
    for item in evidence:
        if not isinstance(item, dict) or item.get("kind") not in {"criterion", "action", "file"}:
            raise ValueError("TASK_EVIDENCE_KIND")
        if item["kind"] == "criterion":
            cid = slug(item.get("id"), "CRITERION_ID")
            if cid not in task["acceptance"] or cid not in verified:
                raise ValueError("TASK_CRITERION_NOT_VERIFIED")
            key = ("criterion", cid)
            evidenced_criteria.add(cid)
            normalized.append({"kind": "criterion", "id": cid, "action_id": verified[cid]})
        elif item["kind"] == "action":
            aid = item.get("action_id")
            if aid not in receipts:
                raise ValueError("TASK_ACTION_NOT_VERIFIED")
            key = ("action", aid)
            normalized.append({"kind": "action", "action_id": aid, "receipt_sha256": receipts[aid].get("submission_sha256")})
        else:
            rel = item.get("path")
            if not isinstance(rel, str) or not rel.startswith("outputs/") or ".." in Path(rel).parts:
                raise ValueError("TASK_FILE_EVIDENCE_SCOPE")
            path = mission / "workspace" / rel
            if path.is_symlink() or not path.is_file():
                raise ValueError("TASK_FILE_EVIDENCE_MISSING")
            digest = sha(path.read_bytes())
            if item.get("sha256") != digest:
                raise ValueError("TASK_FILE_EVIDENCE_HASH")
            key = ("file", rel, digest)
            normalized.append({"kind": "file", "path": rel, "sha256": digest})
        if key in seen:
            raise ValueError("TASK_EVIDENCE_DUPLICATE")
        seen.add(key)
    if not set(task["acceptance"]) <= set(verified):
        raise ValueError("TASK_ACCEPTANCE_NOT_VERIFIED")
    if not set(task["acceptance"]) <= evidenced_criteria:
        raise ValueError("TASK_EVIDENCE_MUST_COVER_EACH_ACCEPTANCE")
    return normalized


def new_plan(state, preflight=None):
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "mission_id": state["mission_id"],
        "project": state["spec"]["project"],
        "objective": state["spec"]["objective"],
        "criteria": state["spec"]["criteria"],
        "preflight": preflight,
        "status": "AWAITING_PLAN",
        "revision": 0,
        "strategy": None,
        "risk_notes": [],
        "tasks": [],
        "active_task_id": None,
        "delegations": [],
        "pending_control": None,
        "processed_requests": {},
        "created_at": time.time(),
        "updated_at": time.time(),
    }


def validate_preflight(preflight, project, policy="not-applicable"):
    if policy != "not-applicable" or preflight is not None:
        raise ValueError("COMMUNITY_PRIVATE_MATRIX_NOT_AVAILABLE")
    return None


def initial_plan(plan, state, control):
    required = {"kind", "summary", "next", "strategy", "risks", "tasks"}
    if set(control) != required or control.get("kind") != "plan":
        raise ValueError("INITIAL_PLAN_CONTROL_SCHEMA")
    tasks = validate_task_rows(control["tasks"], state["spec"]["criteria"])
    assert_acyclic(tasks)
    covered = {c for task in tasks for c in task["acceptance"]}
    if covered != set(state["spec"]["criteria"]):
        raise ValueError("PLAN_DOES_NOT_COVER_ALL_ACCEPTANCE_CRITERIA")
    risks = control["risks"]
    if not isinstance(risks, list) or len(risks) > 20:
        raise ValueError("PLAN_RISKS_INVALID")
    plan.update({
        "status": "ACTIVE",
        "revision": 1,
        "strategy": text(control["strategy"], "PLAN_STRATEGY", 4000),
        "risk_notes": [text(x, "PLAN_RISK", 1000) for x in risks],
        "tasks": tasks,
    })
    ready = ready_tasks(plan)
    if not ready:
        raise ValueError("PLAN_HAS_NO_READY_TASK")
    plan["active_task_id"] = ready[0]
    next(x for x in plan["tasks"] if x["id"] == ready[0])["status"] = "ACTIVE"
    return {"kind": "continue", "summary": text(control["summary"], "PLAN_SUMMARY", 4000),
            "next": text(control["next"], "PLAN_NEXT", 4000),
            "decision": "Planner initialized revision 1; task DAG and acceptance coverage persisted."}


def apply_plan_update(mission, plan, state, control):
    required = {"kind", "summary", "next", "rationale", "completed_tasks", "activate_task", "add_tasks"}
    if set(control) != required or control.get("kind") != "plan_update":
        raise ValueError("PLAN_UPDATE_SCHEMA")
    if plan["status"] != "ACTIVE":
        raise ValueError("PLAN_NOT_ACTIVE")
    by_id = {x["id"]: x for x in plan["tasks"]}
    completed = control["completed_tasks"]
    if not isinstance(completed, list) or len(completed) > MAX_TASKS:
        raise ValueError("PLAN_COMPLETION_LIST_INVALID")
    for item in completed:
        if not isinstance(item, dict) or set(item) != {"id", "evidence"}:
            raise ValueError("PLAN_COMPLETION_ITEM_SCHEMA")
        tid = slug(item["id"], "TASK_ID")
        task = by_id.get(tid)
        if task is None:
            raise ValueError("PLAN_TASK_NOT_FOUND")
        if task["status"] == "DONE":
            continue
        if not set(task["depends_on"]) <= {x["id"] for x in plan["tasks"] if x["status"] == "DONE"}:
            raise ValueError("PLAN_DEPENDENCY_NOT_DONE")
        task["evidence"] = validate_evidence(mission, state, task, item["evidence"])
        task["status"] = "DONE"
        task["completed_at"] = time.time()
    additions = control["add_tasks"]
    if not isinstance(additions, list) or len(additions) > MAX_TASKS:
        raise ValueError("PLAN_ADDITIONS_INVALID")
    if additions:
        new_rows = validate_task_rows(additions, state["spec"]["criteria"], existing_ids=by_id)
        plan["tasks"].extend(new_rows)
    by_id = {x["id"]: x for x in plan["tasks"]}
    assert_acyclic(plan["tasks"])
    covered = {c for task in plan["tasks"] for c in task["acceptance"]}
    if covered != set(state["spec"]["criteria"]):
        raise ValueError("PLAN_ACCEPTANCE_COVERAGE_LOST")
    activate = control["activate_task"]
    if activate is not None:
        activate = slug(activate, "ACTIVE_TASK_ID")
        task = next((x for x in plan["tasks"] if x["id"] == activate), None)
        if task is None or task["status"] == "DONE":
            raise ValueError("PLAN_ACTIVE_TASK_INVALID")
        done = {x["id"] for x in plan["tasks"] if x["status"] == "DONE"}
        if not set(task["depends_on"]) <= done:
            raise ValueError("PLAN_ACTIVE_TASK_DEPENDENCIES")
    else:
        ready = ready_tasks(plan)
        activate = ready[0] if ready else None
    for task in plan["tasks"]:
        if task["status"] == "ACTIVE" and task["id"] != activate:
            task["status"] = "PENDING"
    if activate:
        by_id[activate]["status"] = "ACTIVE"
    plan["active_task_id"] = activate
    plan["revision"] += 1
    if all(x["status"] == "DONE" for x in plan["tasks"]):
        plan["status"] = "READY_TO_COMPLETE"
    return {"kind": "continue", "summary": text(control["summary"], "PLAN_SUMMARY", 4000),
            "next": text(control["next"], "PLAN_NEXT", 4000),
            "decision": "Planner revision " + str(plan["revision"]) + ": " + text(control["rationale"], "PLAN_RATIONALE", 4000)}


def build_delegation(plan, state, control):
    allowed = {"kind", "task_id", "role", "capability", "purpose", "effect", "expected_outputs", "acceptance", "language", "max_steps", "authorization_reference"}
    if not isinstance(control, dict) or set(control) - allowed or control.get("kind") != "delegate":
        raise ValueError("DELEGATION_SCHEMA")
    task_id = slug(control.get("task_id"), "TASK_ID")
    task = next((x for x in plan["tasks"] if x["id"] == task_id), None)
    if task is None or task_id != plan.get("active_task_id") or task["status"] != "ACTIVE":
        raise ValueError("DELEGATION_TASK_NOT_ACTIVE")
    role = text(control.get("role"), "DELEGATE_ROLE", 100)
    capability = text(control.get("capability"), "DELEGATE_CAPABILITY", 200)
    purpose = text(control.get("purpose"), "DELEGATE_PURPOSE", 4000)
    effect = control.get("effect")
    if effect not in {"read", "compute", "local_write", "external_change"}:
        raise ValueError("DELEGATION_EFFECT_INVALID")
    expected_outputs = control.get("expected_outputs")
    if not isinstance(expected_outputs, list) or not expected_outputs or len(expected_outputs) > 20:
        raise ValueError("DELEGATION_OUTPUTS_INVALID")
    expected_outputs = [text(x, "EXPECTED_OUTPUT", 1000) for x in expected_outputs]
    acceptance = control.get("acceptance")
    if not isinstance(acceptance, list) or not acceptance or not set(acceptance) <= set(task["acceptance"]):
        raise ValueError("DELEGATION_ACCEPTANCE_INVALID")
    auth = control.get("authorization_reference")
    if effect == "external_change" and not (isinstance(auth, str) and auth.strip()):
        raise ValueError("EXTERNAL_CHANGE_REQUIRES_AUTHORIZATION_REFERENCE")
    if capability == "phoenix.codepori":
        raise ValueError("COMMUNITY_PRIVATE_CODEPORI_NOT_AVAILABLE")
    else:
        expected = json.dumps({"task_id": task_id, "role": role, "expected_outputs": expected_outputs,
                               "acceptance": acceptance, "authorization_reference": auth}, ensure_ascii=False, sort_keys=True)
    action = {"kind": "host_action", "capability": capability, "purpose": purpose, "effect": effect, "expected": expected}
    action_id = sha(canonical([state["mission_id"], state["turn"], action]))
    delegation = {"action_id": action_id, "task_id": task_id, "role": role, "capability": capability,
                  "purpose": purpose, "effect": effect, "expected_outputs": expected_outputs,
                  "acceptance": acceptance, "status": "REQUESTED", "authorization_reference": auth}
    return action, delegation


def sync_delegations(mission, plan=None):
    state = state_read(mission)
    receipts = {x.get("action_id"): x for x in state.get("receipts", [])}
    with planner_lock(mission):
        current = load_plan(mission) or plan
        changed = False
        for delegation in current.get("delegations", []):
            receipt = receipts.get(delegation["action_id"])
            if receipt and delegation["status"] not in {"COMPLETED", "FAILED", "UNCERTAIN"}:
                delegation["status"] = {"PASS": "COMPLETED", "FAIL": "FAILED", "UNCERTAIN": "UNCERTAIN"}.get(receipt.get("status"), "RECEIPTED")
                delegation["receipt_status"] = receipt.get("status")
                delegation["receipt_sha256"] = receipt.get("submission_sha256")
                delegation["observations"] = receipt.get("observations")
                changed = True
        if changed:
            save_plan(mission, current)
        return current


def planner_context(mission, plan, state):
    if plan is None or plan["status"] == "AWAITING_PLAN":
        return {"mode": "INITIAL_PLAN_REQUIRED", "criteria": state["spec"]["criteria"],
                "objective": state["spec"]["objective"], "required_response": "kind=plan",
                "rule": "Create a dependency DAG that covers every acceptance criterion exactly or with deliberate overlap."}
    tasks = {x["id"]: x for x in plan["tasks"]}
    return {"mode": "PLAN_ACTIVE", "revision": plan["revision"], "strategy": plan["strategy"],
            "tasks": plan["tasks"], "active_task": tasks.get(plan.get("active_task_id")),
            "ready_tasks": ready_tasks(plan), "delegations": plan["delegations"],
            "verified_criteria": verified_criteria(mission, state),
            "required_response": "kind=plan_update, kind=delegate, or a valid Deep Agent control object",
            "completion_rule": "Do not mark a task DONE without evidence; do not complete the mission until every task and acceptance criterion is verified."}


def write_response_file(mission, message):
    root = planner_dir(mission)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (".response-" + uuid.uuid4().hex + ".json")
    atomic_json(path, message)
    return path


def process_control(mission, plan, state, request_id, message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ValueError("PLANNER_ASSISTANT_MESSAGE_REQUIRED")
    content = message.get("content")
    if not isinstance(content, str):
        return message, None
    try:
        control = json.loads(content)
    except json.JSONDecodeError:
        return message, None
    kind = control.get("kind") if isinstance(control, dict) else None
    if kind == "plan":
        if plan["status"] != "AWAITING_PLAN":
            raise ValueError("PLAN_ALREADY_INITIALIZED")
        translated = initial_plan(plan, state, control)
        plan["pending_control"] = {"request_id": request_id, "input_sha256": sha(canonical(message)), "translated": translated}
        save_plan(mission, plan)
        return {"role": "assistant", "content": json.dumps(translated, ensure_ascii=False)}, plan
    if kind == "plan_update":
        translated = apply_plan_update(mission, plan, state, control)
        plan["pending_control"] = {"request_id": request_id, "input_sha256": sha(canonical(message)), "translated": translated}
        save_plan(mission, plan)
        return {"role": "assistant", "content": json.dumps(translated, ensure_ascii=False)}, plan
    if kind == "delegate":
        action, delegation = build_delegation(plan, state, control)
        plan["delegations"].append(delegation)
        plan["pending_control"] = {"request_id": request_id, "input_sha256": sha(canonical(message)), "translated": action}
        save_plan(mission, plan)
        return {"role": "assistant", "content": json.dumps(action, ensure_ascii=False)}, plan
    if kind == "complete":
        if plan["status"] != "READY_TO_COMPLETE" or any(x["status"] != "DONE" for x in plan["tasks"]):
            raise ValueError("PLAN_TASKS_INCOMPLETE")
    return message, None


def start(args):
    spec = read_json(Path(args.spec))
    preflight = read_json(Path(args.preflight)) if args.preflight else None
    normalized_preflight = validate_preflight(preflight, spec.get("project", ""), getattr(args,"matrix_policy","legacy-auto"))
    result = run_orchestrator("start", ["--base", args.base, "--spec", args.spec, *sum((["--input", x] for x in args.input), [])])
    mission = mission_dir(args.base, result["mission_id"])
    state = state_read(mission)
    plan = new_plan(state, normalized_preflight)
    plan["matrix_policy"] = getattr(args,"matrix_policy","legacy-auto")
    with planner_lock(mission):
        save_plan(mission, plan)
    append_event(mission, {"event": "MISSION_STARTED", "planner_version": VERSION, "preflight": normalized_preflight})
    return {**result, "planner": {"version": VERSION, "status": plan["status"], "path": str(plan_path(mission))}}


def public_planner_prompt(context):
    return ("VUC PUBLIC PLANNER PROTOCOL. The lower-level harness instructions above describe the legacy engine. "
            "For this public mission use the planner protocol instead: never send kind=host_action directly. "
            "The first response is {kind:plan,summary,next,strategy,risks:[],tasks:[{id,title,objective,depends_on:[],acceptance:[criterion_id],role,capability_hints:[],max_attempts:2}]}. "
            "Subsequent external actions use {kind:delegate,task_id,role,capability,purpose,effect,expected_outputs:[],acceptance:[],authorization_reference}. "
            "Plan updates use {kind:plan_update,summary,next,rationale,completed_tasks:[{id,evidence:[{kind:criterion,id:criterion_id}]}],activate_task:id_or_null,add_tasks:[]}. "
            "Verify/continue/complete/blocked retain their engine schemas; completion requires all tasks and criteria verified. "
            "Respond with an assistant message whose content is strict JSON. This protocol adds no tool authorization. "
            "CURRENT PLANNER CONTEXT: " + json.dumps(context, ensure_ascii=False))


def next_action(args):
    result = run_orchestrator("next", ["--base", args.base, "--mission", args.mission, "--wait", str(args.wait)])
    mission = mission_dir(args.base, args.mission)
    plan = load_plan(mission)
    state = state_read(mission)
    if plan:
        plan = sync_delegations(mission, plan)
    if result.get("status") == "MODEL_REQUEST":
        result["planner_context"] = planner_context(mission, plan, state)
        if result.get("engine") != "codepori" and isinstance(result.get("request"), dict):
            result["request"].setdefault("messages", []).append({"role":"user", "content": public_planner_prompt(result["planner_context"])})
    elif result.get("status") == "WAIT_HOST":
        result["planner_context"] = planner_context(mission, plan, state)
    elif result.get("status") == "DONE":
        if not plan or plan.get("status") not in {"READY_TO_COMPLETE", "COMPLETED"}:
            raise ValueError("MISSION_DONE_WITHOUT_COMPLETED_PLAN")
        plan["status"] = "COMPLETED"
        save_plan(mission, plan)
        result["planner_context"] = planner_context(mission, plan, state)
    else:
        result["planner_context"] = planner_context(mission, plan, state) if plan else None
    return result


def respond(args):
    mission = mission_dir(args.base, args.mission)
    state = state_read(mission)
    plan = load_plan(mission)
    if plan is None:
        raise ValueError("PLANNER_STATE_MISSING")
    if state.get("phase") == "WAIT_HOST" and state.get("pending", {}).get("capability") == "phoenix.codepori":
        result = run_orchestrator("respond", ["--base", args.base, "--mission", args.mission,
                                               "--request-id", args.request_id, "--file", args.file])
        sync_delegations(mission, load_plan(mission))
        return result
    message = read_json(Path(args.file))
    input_digest = sha(canonical(message))
    with planner_lock(mission):
        plan = load_plan(mission)
        processed = plan.get("processed_requests", {})
        if args.request_id in processed:
            if processed[args.request_id] != input_digest:
                raise ValueError("PLANNER_RESPONSE_REPLAY_CONFLICT")
            return {"status": "ACCEPTED", "idempotent": True, "request_id": args.request_id, "planner_revision": plan["revision"]}
        pending = plan.get("pending_control")
        if pending:
            if pending["request_id"] != args.request_id or pending["input_sha256"] != input_digest:
                raise ValueError("PLANNER_PENDING_CONTROL_CONFLICT")
            translated = pending["translated"]
        else:
            translated_message, changed_plan = process_control(mission, plan, state, args.request_id, message)
            translated = translated_message if translated_message != message else None
            plan = changed_plan or plan
            if translated is not None:
                append_event(mission, {"event": "PLANNER_CONTROL_PREPARED", "request_id": args.request_id,
                                       "input_sha256": input_digest, "control_kind": json.loads(message["content"])["kind"]})
    if translated is None:
        return run_orchestrator("respond", ["--base", args.base, "--mission", args.mission,
                                             "--request-id", args.request_id, "--file", args.file])
    response_path = write_response_file(mission, translated)
    try:
        result = run_orchestrator("respond", ["--base", args.base, "--mission", args.mission,
                                               "--request-id", args.request_id, "--file", str(response_path)])
    finally:
        response_path.unlink(missing_ok=True)
    with planner_lock(mission):
        latest = load_plan(mission)
        if latest and latest.get("pending_control", {}).get("request_id") == args.request_id:
            latest["pending_control"] = None
            latest.setdefault("processed_requests", {})[args.request_id] = input_digest
            if len(latest["processed_requests"]) > 100:
                latest["processed_requests"] = dict(list(latest["processed_requests"].items())[-100:])
            if result.get("status") == "ACCEPTED":
                latest["revision"] = max(1, latest["revision"])
            save_plan(mission, latest)
    append_event(mission, {"event": "PLANNER_CONTROL_ACCEPTED", "request_id": args.request_id,
                           "input_sha256": input_digest, "result": result.get("status")})
    return {**result, "planner_revision": load_plan(mission)["revision"]}


def host_result(args):
    result = run_orchestrator("host-result", ["--base", args.base, "--mission", args.mission, "--file", args.file])
    mission = mission_dir(args.base, args.mission)
    plan = load_plan(mission)
    if plan:
        plan = sync_delegations(mission, plan)
    return {**result, "planner": {"revision": plan["revision"], "active_task_id": plan["active_task_id"],
                                  "delegations": plan["delegations"]} if plan else None}


def status(args):
    result = run_orchestrator("status", ["--base", args.base, "--mission", args.mission])
    mission = mission_dir(args.base, args.mission)
    plan = load_plan(mission)
    if plan:
        plan = sync_delegations(mission, plan)
    result["planner"] = plan
    return result


def checkpoint_destination(result):
    out = dict(result)
    out.pop("library_path", None)
    out["persistence"] = {"status": "LOCAL_CHECKPOINT_CREATED", "destination": "USER_SELECTED_LOCAL_STORAGE", "checkpoint_sha256": out.get("sha256")}
    return out


def checkpoint(args):
    mission = mission_dir(args.base, args.mission)
    with planner_lock(mission):
        plan = load_plan(mission)
        if plan is None:
            raise ValueError("PLANNER_STATE_MISSING")
        if plan.get("pending_control"):
            raise ValueError("PLANNER_CONTROL_PENDING")
        result = run_orchestrator("checkpoint", ["--base", args.base, "--mission", args.mission, "--out-dir", args.out_dir])
        result = checkpoint_destination(result)
        raw = plan_path(mission).read_bytes()
        return {**result, "planner": {"version": VERSION, "revision": plan["revision"], "sha256": sha(raw),
                                      "checkpoint_includes_planner": True}}



def restore(args):
    result = run_orchestrator("restore", ["--base", args.base, "--archive", args.archive, "--sha256", args.sha256])
    mission = mission_dir(args.base, result["mission_id"])
    plan = load_plan(mission)
    if plan is None or plan.get("project") != result.get("project"):
        raise ValueError("RESTORED_PLANNER_STATE_MISSING_OR_MISMATCH")
    state = state_read(mission)
    return {**result, "planner": planner_context(mission, plan, state)}


def replan(args):
    mission = mission_dir(args.base, args.mission)
    with planner_lock(mission):
        plan = load_plan(mission)
        if plan is None:
            raise ValueError("PLANNER_STATE_MISSING")
        result = run_orchestrator("replan", ["--base", args.base, "--mission", args.mission, "--note", args.note])
        plan["risk_notes"].append(text(args.note, "REPLAN_NOTE", 4000))
        plan["revision"] += 1
        plan["status"] = "ACTIVE" if plan["tasks"] else "AWAITING_PLAN"
        save_plan(mission, plan)
        append_event(mission, {"event": "EXPLICIT_REPLAN", "revision": plan["revision"], "note": args.note})
        return {**result, "planner_revision": plan["revision"]}



# The host supplies the literal user request as data. This gate adds no authority
# to tool calls and cannot control calls that bypass the public VUC CLI.
ACTIVATION_SCHEMA = "phoenix.vuc.activation/1"
REQUEST_INPUT = "vuc-literal-request.txt"


def activation_path(mission):
    return planner_dir(mission) / "activation.json"


def literal_request(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 96 * 1024:
        raise ValueError("VUC_LITERAL_REQUEST_REQUIRED")
    raw = path.read_bytes()
    literal = raw.decode("utf-8")
    if not literal.strip() or len(literal.strip()) > 24000:
        raise ValueError("VUC_LITERAL_REQUEST_REQUIRED")
    return raw, literal


def assert_literal(spec, literal):
    if not isinstance(spec.get("objective"), str) or spec["objective"].strip() != literal.strip():
        raise ValueError("VUC_OBJECTIVE_DRIFT")
    if not isinstance(spec.get("criteria"), dict) or not spec["criteria"]:
        raise ValueError("VUC_CRITERIA_REQUIRED")


def seal_activation(mission, source, requested_spec=None, legacy=False):
    raw, literal = literal_request(source)
    state = state_read(mission)
    plan = load_plan(mission)
    if plan is None:
        raise ValueError("PLANNER_STATE_MISSING")
    if plan.get("activation_sha256") or activation_path(mission).exists():
        raise ValueError("VUC_ACTIVATION_ALREADY_SEALED")
    assert_literal(state["spec"], literal)
    if requested_spec is not None:
        assert_literal(requested_spec, literal)
        if (state["spec"]["project"] != requested_spec["project"] or
            state["spec"]["criteria"] != {k: v.strip() for k,v in requested_spec["criteria"].items()}):
            raise ValueError("VUC_CONTRACT_NORMALIZATION_DRIFT")
    if legacy:
        # Never invent provenance. An earlier input with the exact source digest
        # must exist and still have the same bytes. Historical terminal results
        # remain historical, not retroactively certified.
        if state.get("phase") in {"DONE", "FAILED", "BLOCKED", "SAFE_NOOP"}:
            raise ValueError("VUC_LEGACY_TERMINAL_READ_ONLY")
        matches = [rel for rel,d in state.get("input_hashes",{}).items()
                   if d == sha(raw) and rel.startswith("inputs/")]
        if not matches:
            raise ValueError("VUC_LEGACY_LITERAL_NOT_PINNED")
        rel = sorted(matches)[0]
    else:
        rel = "inputs/" + REQUEST_INPUT
    pinned_input = mission / "workspace" / rel
    if pinned_input.is_symlink() or not pinned_input.is_file() or pinned_input.read_bytes() != raw:
        raise ValueError("VUC_LITERAL_INPUT_MISMATCH")
    if state.get("input_hashes",{}).get(rel) != sha(raw):
        raise ValueError("VUC_LITERAL_INPUT_NOT_PINNED")
    contract = {"schema": ACTIVATION_SCHEMA, "mission_id": mission.name,
                "project": state["spec"]["project"], "request_sha256": sha(raw),
                "request_input": rel, "spec_sha256": sha(canonical(state["spec"])),
                "objective": state["spec"]["objective"], "criteria": state["spec"]["criteria"],
                "engine_sha256": state["engine_sha256"], "legacy_binding": legacy,
                "requirements_sha256":state.get("input_hashes",{}).get("inputs/vuc-requirements.json"),
                "matrix_policy":plan.get("matrix_policy","legacy-auto")}
    digest = sha(canonical(contract))
    atomic_json(activation_path(mission), {"contract": contract, "sha256": digest})
    plan["activation_sha256"] = digest
    save_plan(mission, plan)
    append_event(mission,{"event":"VUC_CONTRACT_SEALED","activation_sha256":digest,"legacy_binding":legacy})
    return activation_receipt(mission)


def activation_receipt(mission, *, allow_legacy=False):
    state, plan = state_read(mission), load_plan(mission)
    if not plan:
        raise ValueError("PLANNER_STATE_MISSING")
    pin = plan.get("activation_sha256")
    path = activation_path(mission)
    if not pin and not path.exists():
        if allow_legacy:
            return {"status":"LEGACY_UNSEALED", "mission_id":mission.name,
                    "activation_observed":False,"execution_allowed":False}
        raise ValueError("VUC_ACTIVATION_REQUIRED")
    if not pin or not path.is_file() or path.is_symlink():
        raise ValueError("VUC_ACTIVATION_MISSING_OR_UNBOUND")
    env = read_json(path)
    c = env.get("contract")
    if not isinstance(c, dict) or env.get("sha256") != pin or sha(canonical(c)) != pin:
        raise ValueError("VUC_CONTRACT_DIGEST_MISMATCH")
    if (c.get("schema") != ACTIVATION_SCHEMA or c.get("mission_id") != mission.name or
        c.get("spec_sha256") != sha(canonical(state["spec"])) or c.get("engine_sha256") != state.get("engine_sha256") or
        c.get("project") != state["spec"]["project"] or c.get("objective") != state["spec"]["objective"] or
        c.get("criteria") != state["spec"]["criteria"] or plan.get("project") != c["project"] or
        plan.get("objective") != c["objective"] or plan.get("criteria") != c["criteria"]):
        raise ValueError("VUC_CONTRACT_DRIFT")
    rel = c.get("request_input")
    if not isinstance(rel,str) or not rel.startswith("inputs/") or ".." in Path(rel).parts or "\\" in rel:
        raise ValueError("VUC_LITERAL_INPUT_SCOPE")
    source = mission / "workspace" / rel
    for part in [mission / "workspace", *source.parents]:
        if part == mission: break
        if part.is_symlink(): raise ValueError("VUC_LITERAL_INPUT_SYMLINK")
    raw, literal = literal_request(source)
    if sha(raw) != c["request_sha256"] or state.get("input_hashes",{}).get(rel) != c["request_sha256"]:
        raise ValueError("VUC_LITERAL_INPUT_MISMATCH")
    assert_literal(state["spec"],literal)
    tasks = plan.get("tasks",[])
    if plan["status"] != "AWAITING_PLAN":
        if not tasks or {k for task in tasks for k in task["acceptance"]} != set(c["criteria"]):
            raise ValueError("VUC_PLAN_COVERAGE_DRIFT")
        assert_acyclic(tasks)
    if state.get("phase") == "DONE":
        if (plan.get("status") not in {"READY_TO_COMPLETE","COMPLETED"} or
            any(t.get("status") != "DONE" for t in tasks) or
            set(verified_criteria(mission,state)) != set(c["criteria"])):
            raise ValueError("VUC_TERMINAL_CONTRACT_INCOMPLETE")
    requirements_path = mission / "workspace/inputs/vuc-requirements.json"
    requirements_digest = state.get("input_hashes", {}).get("inputs/vuc-requirements.json")
    if c.get("requirements_sha256") != requirements_digest:
        raise ValueError("REQUIREMENTS_CONTRACT_DRIFT")
    if c.get("matrix_policy", "legacy-auto") != plan.get("matrix_policy", "legacy-auto"):
        raise ValueError("MATRIX_POLICY_DRIFT")
    if requirements_digest:
        if not requirements_path.is_file() or requirements_path.is_symlink() or sha(requirements_path.read_bytes()) != requirements_digest:
            raise ValueError("REQUIREMENTS_INPUT_CHANGED")
        validate_requirements(read_json(requirements_path), literal, c["criteria"])
    observed = bool(state.get("native_turns")) and plan.get("revision",0) >= 1
    return {"status":"ACTIVE_OBSERVED" if observed else "STARTED_PLAN_PENDING" if not tasks else "PLAN_ACCEPTED_OBSERVATION_PENDING",
            "mission_id": mission.name,"activation_observed":observed,"execution_allowed":True,
            "activation_sha256":pin,"request_sha256":c["request_sha256"],
            "requirements_coverage":"MAPPED_HOST_REVIEWED" if requirements_digest else "LEGACY_NOT_MAPPED",
            "plan_revision":plan["revision"],"engine_sha256":c["engine_sha256"]}


def gate_response(mission, message, request_id):
    state, plan = state_read(mission), load_plan(mission)
    # Idempotent replay still goes through the original response digest check.
    if request_id in plan.get("processed_requests",{}): return
    if state.get("phase") == "WAIT_HOST" and (state.get("pending") or {}).get("capability") == "phoenix.codepori":
        if plan.get("status") == "AWAITING_PLAN": raise ValueError("VUC_PLAN_FIRST_REQUIRED")
        return
    content = message.get("content")
    try: control = json.loads(content) if isinstance(content,str) else {}
    except json.JSONDecodeError: control = {}
    kind = control.get("kind") if isinstance(control,dict) else None
    if plan["status"] == "AWAITING_PLAN":
        if kind != "plan" or message.get("tool_calls"):
            raise ValueError("VUC_PLAN_FIRST_REQUIRED")
    # Typed delegation is the public route for host actions. The original host
    # authorization remains separate and can deny any proposed action.
    if kind == "host_action":
        raise ValueError("VUC_TYPED_DELEGATION_REQUIRED")
    if kind == "complete" and (plan.get("status") != "READY_TO_COMPLETE" or
        any(t.get("status") != "DONE" for t in plan.get("tasks",[])) or
        set(verified_criteria(mission,state)) != set(plan["criteria"])):
        raise ValueError("VUC_TERMINAL_CONTRACT_INCOMPLETE")


def guarded_dispatch(args):
    command = args.command
    if command == "bootstrap":
        archive = args.archive or str(runtime_scripts().parent / "assets" / "agent-harness-go-v0.0.2-linux-amd64.zip")
        return run_orchestrator("activate", ["--base", args.base, "--archive", archive])
    if command == "start":
        spec = read_json(Path(args.spec))
        raw, literal = literal_request(args.request)
        assert_literal(spec,literal)
        if any(x.partition("=")[0] == REQUEST_INPUT for x in args.input):
            raise ValueError("VUC_RESERVED_REQUEST_INPUT")
        requirements = getattr(args, "requirements", None)
        if requirements:
            if any(x.partition("=")[0] == "vuc-requirements.json" for x in args.input):
                raise ValueError("VUC_RESERVED_REQUIREMENTS_INPUT")
            validate_requirements(read_json(Path(requirements)), literal, spec["criteria"])
            args.input = [*args.input, "vuc-requirements.json=" + requirements]
        args.input = [*args.input, REQUEST_INPUT + "=" + args.request]
        result = start(args)
        mission = mission_dir(args.base,result["mission_id"])
        result["activation"] = seal_activation(mission,args.request,spec)
        return result
    if command == "restore":
        result = restore(args)
        result["activation"] = activation_receipt(mission_dir(args.base,result["mission_id"]),allow_legacy=True)
        return result
    mission = mission_dir(args.base,args.mission)
    if command == "bind-legacy":
        return {"status":"BOUND", "activation":seal_activation(mission,args.request,legacy=True)}
    if command == "close-status":
        activation_receipt(mission)
        return close_command(args, mission)
    # Legacy inspection and checkpoints are still available, but unsealed
    # historical missions cannot advance through the new public entrypoint.
    activation_receipt(mission,allow_legacy=command in {"status","checkpoint"})
    if command == "respond":
        gate_response(mission,read_json(Path(args.file)),args.request_id)
    if command == "host-result" and load_plan(mission)["status"] == "AWAITING_PLAN":
        raise ValueError("VUC_PLAN_FIRST_REQUIRED")
    if command == "replan" and load_plan(mission)["status"] == "AWAITING_PLAN" and state_read(mission)["phase"] not in {"FAILED","BLOCKED"}:
        raise ValueError("VUC_PLAN_FIRST_REQUIRED")
    result = {"next": next_action, "respond": respond, "host-result": host_result,
              "status": status, "checkpoint": checkpoint, "replan":replan}[command](args)
    result["activation"] = activation_receipt(mission,allow_legacy=command in {"status","checkpoint"})
    result["closure"] = closure_status(mission)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("bootstrap"); p.add_argument("--base", required=True); p.add_argument("--archive")
    p = sub.add_parser("close-status"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True)
    p = sub.add_parser("start"); p.add_argument("--base", required=True); p.add_argument("--spec", required=True)
    p.add_argument("--input", action="append", default=[]); p.add_argument("--preflight"); p.add_argument("--request", required=True)
    p.add_argument("--requirements"); p.add_argument("--matrix-policy", choices=["not-applicable"], default="not-applicable")
    p = sub.add_parser("bind-legacy"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--request", required=True)
    p = sub.add_parser("next"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--wait", type=float, default=5)
    p = sub.add_parser("respond"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--request-id", required=True); p.add_argument("--file", required=True)
    p = sub.add_parser("host-result"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--file", required=True)
    p = sub.add_parser("status"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True)
    p = sub.add_parser("checkpoint"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--out-dir", required=True)
    p = sub.add_parser("restore"); p.add_argument("--base", required=True); p.add_argument("--archive", required=True); p.add_argument("--sha256", required=True)
    p = sub.add_parser("replan"); p.add_argument("--base", required=True); p.add_argument("--mission", required=True); p.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    try:
        result = guarded_dispatch(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
