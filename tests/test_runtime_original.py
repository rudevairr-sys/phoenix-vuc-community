#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
# Adapted from PHOENIX VUC 0.6.1 regression test; portable archive path (2026-12-28).
"""Deterministic regression checks for the model-side bridge and checkpoint contract."""
import argparse
import copy
import json
from pathlib import Path
import tempfile
import unittest
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import deep_agent as d

ARCHIVE = Path(__file__).resolve().parents[1] / "assets" / "agent-harness-go-v0.0.2-linux-amd64.zip"

class RuntimeChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix="phx-runtime-regression-")
        cls.base=Path(cls.tmp.name)/"base"
        d.activate(cls.base,ARCHIVE)
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def setUp(self):
        self.spec=Path(self.tmp.name)/"spec.json"
        self.spec.write_text(json.dumps({"project":"regression","objective":"Verify runtime contract","criteria":{"accept":"Check output"}}))
        start=d.start(self.base,self.spec,[])
        self.m=Path(start["path"]);self.s=d.load(self.m)
        self.out=self.m/"workspace/outputs/result.txt";self.out.write_text("verified output")
    def receipt(self,status="PASS",rid="first"):
        return {"kind":"verify","status":status,"criteria":["accept"],"workspace_sha256":d.workspace_digest(self.m),"action_id":rid}
    def test_premature_completion_rejected(self):
        with self.assertRaisesRegex(d.AgentError,"ACCEPTANCE_NOT_VERIFIED"):
            d.control(self.m,self.s,json.dumps({"kind":"complete","result":"premature","outputs":["outputs/result.txt"]}))
    def test_later_negative_receipt_revokes_pass(self):
        self.s["receipts"]=[self.receipt(),self.receipt("FAIL","second")]
        self.assertEqual(d.verified_criteria(self.m,self.s),{})
    def test_output_change_invalidates_verification(self):
        self.s["receipts"]=[self.receipt()]
        self.assertIn("accept",d.verified_criteria(self.m,self.s))
        self.out.write_text("changed")
        self.assertEqual(d.verified_criteria(self.m,self.s),{})
    def test_terminal_tamper_rejected(self):
        self.s["phase"]="DONE";self.s["receipts"]=[self.receipt()]
        self.s["result"]={"output_files":{"outputs/result.txt":{"bytes":self.out.stat().st_size,"sha256":d.file_sha(self.out)}}}
        d.verify_terminal(self.m,self.s);self.out.write_text("tampered")
        with self.assertRaisesRegex(d.AgentError,"TERMINAL_VERIFICATION_STALE"):
            d.verify_terminal(self.m,self.s)
    def test_path_escape_and_symlink_rejected(self):
        for p in ("../escape","inputs/../escape","/tmp/file","outputs/.hidden","outputs/a:b"):
            with self.subTest(p=p), self.assertRaises(d.AgentError): d.confined(self.m/"workspace",p)
        (self.m/"workspace/outputs/link").symlink_to(self.spec)
        with self.assertRaisesRegex(d.AgentError,"SYMLINK_SCOPE"):
            d.confined(self.m/"workspace","outputs/link")
    def test_shell_is_not_admitted(self):
        row={"request":{"messages":[],"tools":[{"function":{"name":"shell"}}]}}
        msg={"role":"assistant","content":None,"tool_calls":[{"type":"function","id":"call1","function":{"name":"shell","arguments":"{}"}}]}
        with self.assertRaisesRegex(d.AgentError,"NATIVE_TOOL_NOT_ADMITTED"):
            d.validate_response(self.m,self.s,row,msg)
    def test_duplicate_native_call_id_rejected(self):
        self.s["native_turns"]=[{"native_tools":[{"call_id":"call1"}]}]
        row={"request":{"messages":[],"tools":[{"function":{"name":"read_file"}}]}}
        msg={"role":"assistant","content":None,"tool_calls":[{"type":"function","id":"call1","function":{"name":"read_file","arguments":json.dumps({"path":"outputs/result.txt"})}}]}
        with self.assertRaisesRegex(d.AgentError,"NATIVE_CALL_ID_REUSED"):
            d.validate_response(self.m,self.s,row,msg)
    def test_pending_host_action_reentry_and_receipt_replay(self):
        self.s["phase"]="WAIT_HOST";self.s["pending"]={"kind":"host_action","effect":"read","capability":"local-reference","purpose":"Recover approved decision","expected":"Receipt","action_id":"action1"}
        self.s["decisions"]=["Preserve previous decision"];d.save(self.m,self.s)
        cp=d.checkpoint(self.m,Path(self.tmp.name)/"checkpoints")
        base2=Path(self.tmp.name)/("reentry-"+self.s["mission_id"])
        d.activate(base2,ARCHIVE)
        restored=d.restore(base2,cp["path"],cp["sha256"])
        m2=d.mission_path(base2,self.s["mission_id"])
        self.assertEqual(restored["pending_action"],self.s["pending"])
        self.assertEqual(d.load(m2)["decisions"],self.s["decisions"])
        raw=Path(self.tmp.name)/"host-result.json";raw.write_text(json.dumps({"action_id":"action1","status":"PASS","observations":"File observed","evidence":[{"kind":"file","path":"outputs/result.txt"}]}))
        d.host_result(m2,raw)
        self.assertTrue(d.host_result(m2,raw)["idempotent"])
        self.assertEqual(len(d.load(m2)["receipts"]),1)
        raw.write_text(json.dumps({"action_id":"action1","status":"FAIL","observations":"different"}))
        with self.assertRaisesRegex(d.AgentError,"HOST_RECEIPT_CONFLICT"):d.host_result(m2,raw)
    def test_checkpoint_hash_mismatch(self):
        cp=d.checkpoint(self.m,Path(self.tmp.name)/"checkpoints")
        with self.assertRaisesRegex(d.AgentError,"CHECKPOINT_ARCHIVE_HASH_MISMATCH"):
            d.restore(self.base,cp["path"],"0"*64)
    def test_uncertain_external_effect_not_repeated(self):
        self.s["phase"]="WAIT_HOST";self.s["pending"]={"kind":"host_action","effect":"external_change","capability":"test","purpose":"test","expected":"receipt","action_id":"ext1"};d.save(self.m,self.s)
        p=Path(self.tmp.name)/"uncertain.json";p.write_text(json.dumps({"action_id":"ext1","status":"UNCERTAIN","observations":"Effect not reconciled"}))
        r=d.host_result(self.m,p);self.assertEqual(r["status"],"BLOCKED")
        with self.assertRaisesRegex(d.AgentError,"RECONCILE_EXTERNAL_EFFECT_FIRST"):d.retry(self.m,"retry")

if __name__=="__main__":
    a=argparse.ArgumentParser();a.add_argument("--archive",default=ARCHIVE);args=a.parse_args();ARCHIVE=Path(args.archive)
    unittest.main(argv=[__file__],verbosity=2)
