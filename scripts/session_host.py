#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 PHOENIX
"""Keep the harness process tree alive across host tool calls.

Use a persistent exec/PTY session in executors that kill background children
when a command exits. Send one JSON object per line: {"args":["next", ...]}.
No shell evaluation; only the sibling public planner is executable.
"""
import json,subprocess,sys
from pathlib import Path

def main():
    planner=Path(__file__).with_name('mission_planner.py')
    print(json.dumps({'status':'SESSION_READY','protocol':'phoenix.session-host/1'}),flush=True)
    for line in sys.stdin:
        try:
            request=json.loads(line)
            if request=={'close':True}:
                print(json.dumps({'status':'SESSION_CLOSING','note':'Checkpoint at a stable boundary before closing.'}),flush=True);return 0
            args=request['args']
            if not isinstance(args,list) or not args or any(not isinstance(x,str) for x in args):raise ValueError('ARGS_REQUIRED')
            result=subprocess.run([sys.executable,str(planner),*args],capture_output=True,text=True)
            try:payload=json.loads(result.stdout if result.returncode==0 else result.stderr or result.stdout)
            except ValueError:payload={'stdout':result.stdout,'stderr':result.stderr}
            print(json.dumps({'exit_code':result.returncode,'result':payload},ensure_ascii=False),flush=True)
        except (ValueError,TypeError,KeyError,OSError) as exc:
            print(json.dumps({'exit_code':1,'result':{'status':'ERROR','error':str(exc)}}),flush=True)
    return 0
if __name__=='__main__':raise SystemExit(main())
