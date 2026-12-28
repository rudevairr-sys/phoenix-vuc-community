# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
"""Real local Go runtime; deterministic scripted assistant messages, no model API."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "scripts" / "mission_planner.py"

class EndToEnd(unittest.TestCase):
    def test_isolated_mission(self):
        with tempfile.TemporaryDirectory(prefix="vuc-demo-") as root:
            root = Path(root)
            base = root / "state"
            def write(name, data):
                p = root / name
                p.write_text(json.dumps(data), encoding="utf-8")
                return str(p)
            def call(cmd, *args, dest=base, error=None):
                p = subprocess.run([sys.executable, str(CLI), cmd, "--base", str(dest), *map(str,args)],
                                   capture_output=True, text=True, timeout=30)
                if error:
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(error, p.stderr)
                    print("REJECTED:", error, flush=True)
                    return
                self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
                r = json.loads(p.stdout)
                print(cmd, r.get("status",r.get("phase")), flush=True)
                return r
            actual = call("bootstrap")
            self.assertIn("0.0.2",actual["engine_version"])
            objective = "Create and verify one local demonstration output."
            req = root / "request.txt"
            req.write_text(objective,encoding="utf-8")
            spec = dict(project="community-demo", objective=objective, criteria={"artifact":"Output text equals demonstration value."},
                        rules=["Local files only.", "No publication."],capabilities=["local-fixture"],
                        max_turns=12,max_requests_per_turn=12,max_retries=2)
            result = call("start","--request",req,"--spec",write("spec.json",spec))
            mid = result["mission_id"]
            mission_args = ["--mission",mid]
            def advance(expect):
                for _ in range(10):
                    r = call("next",*mission_args)
                    if r["status"] == expect:
                        return r
                    self.assertIn(r["status"],["READY","RUNNING"])
                self.fail("Never reached " + expect)
            def send(obj, request=None, error=None):
                r = request or advance("MODEL_REQUEST")
                return call("respond",*mission_args,"--request-id",r["request_id"],"--file",
                            write("response.json",{"role":"assistant","content":json.dumps(obj)}),error=error)
            r = advance("MODEL_REQUEST")
            send({"kind":"complete","result":"premature","outputs":[],"lessons":[]},r,error="VUC_PLAN_FIRST_REQUIRED")
            send(dict(kind="plan",summary="One local task",next="T01",strategy="Write then independently check",risks=[],
                      tasks=[dict(id="T01",title="Verify example",objective=objective,depends_on=[],acceptance=["artifact"],
                                  role="maintainer",capability_hints=["local-fixture"],max_attempts=2)]),r)
            r = advance("MODEL_REQUEST")
            send(dict(kind="delegate",task_id="T01",role="maintainer",capability="local-fixture",purpose="Unapproved external change",
                      effect="external_change",expected_outputs=["receipt"],acceptance=["artifact"]),
                 r,error="EXTERNAL_CHANGE_REQUIRES_AUTHORIZATION_REFERENCE")
            send(dict(kind="delegate",task_id="T01",role="maintainer",capability="local-fixture",purpose="Write a local example",
                      effect="local_write",expected_outputs=["outputs/result.txt"],acceptance=["artifact"]),r)
            action = advance("WAIT_HOST")
            workspace = Path(action["workspace"])
            artifact = workspace / "outputs/result.txt"
            artifact.write_text("verified demo\n",encoding="utf-8")
            digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            def receipt(action, observation):
                return call("host-result",*mission_args,"--file",write("receipt.json",
                    dict(action_id=action["action"]["action_id"],status="PASS",observations=observation,
                         evidence=[dict(kind="file",path="outputs/result.txt",sha256=digest)])))
            receipt(action,"Local example written.")
            send(dict(kind="verify",capability="local-fixture",purpose="Read and hash actual output",
                      expected="Exact demonstration text",criteria=["artifact"],dependencies=["outputs/result.txt"]))
            action = advance("WAIT_HOST")
            self.assertEqual(artifact.read_text(), "verified demo\n")
            self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(),digest)
            self.assertIn("artifact",receipt(action,"Exact text and digest checked.")["verified_criteria"])
            send(dict(kind="plan_update",summary="Verified output",next="Complete",rationale="Criterion verified",
                      completed_tasks=[dict(id="T01",evidence=[dict(kind="criterion",id="artifact")])],
                      activate_task=None,add_tasks=[]))
            send(dict(kind="complete",result="Verified one example.",outputs=["outputs/result.txt"],lessons=[]))
            done=advance("DONE")
            self.assertEqual(done["result"]["output_files"]["outputs/result.txt"]["sha256"],digest)
            cp=call("checkpoint",*mission_args,"--out-dir",root/"checkpoints")
            self.assertEqual(cp["persistence"]["status"],"LOCAL_CHECKPOINT_CREATED")
            dest=root/"restored"
            call("bootstrap",dest=dest)
            call("restore","--archive",cp["path"],"--sha256","0"*64,dest=dest,error="CHECKPOINT_ARCHIVE_HASH_MISMATCH")
            restored=call("restore","--archive",cp["path"],"--sha256",cp["sha256"],dest=dest)
            self.assertEqual(restored["phase"],"DONE")
            self.assertEqual(restored["mission_id"],mid)
            self.assertEqual((Path(restored["workspace"])/"outputs/result.txt").read_bytes(),artifact.read_bytes())
            closed=call("next",*mission_args,dest=dest)
            self.assertEqual(closed["status"],"DONE")
            self.assertEqual(set(closed["result"]["verified_criteria"]),{"artifact"})
            self.assertEqual(closed["result"]["verified_criteria"],done["result"]["verified_criteria"])
            print("E2E: real runtime, plan gate, delegation, evidence, completion, checkpoint, independent restore PASS",flush=True)

if __name__ == "__main__":
    unittest.main(verbosity=2)
