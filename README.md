# PHOENIX VUC Community — 0.1.0

**Open-source community edition · Apache License 2.0**

VUC is a local, model-independent orchestration layer for evidence-gated work.
It turns a literal user objective into a task plan, supervises typed delegation
to authorized host tools, verifies outputs, and saves reproducible checkpoints.
The model is supplied by the host; the coordinator does not call an LLM API,
discover credentials, or execute arbitrary shell commands on behalf of the model.

## Run locally

Validated on Linux x86_64 with Python 3 and the bundled, original Go harness
0.0.2. The archive is verified during bootstrap. No paid inference or external
provider is necessary to run the included tests.

## Download a release

Download the ZIP and its `.sha256` file from the project's GitHub Releases page.
Keep both files in the same folder and verify the download on Linux with:

```sh
sha256sum -c phoenix-vuc-community-v0.1.0.zip.sha256
```

Extract the ZIP, open a terminal in the extracted folder, and follow the
commands below. Releases target Linux x86_64; the included Go runtime is not
provided for other operating systems or processor architectures.

Each published release is tested from its packaged ZIP before it is attached
to the GitHub Release. See [Security](docs/SECURITY.md) for reporting
vulnerabilities and the project's security boundaries.

From the extracted folder:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/mission_planner.py bootstrap --base ./local-state
python3 scripts/mission_planner.py --help
```

The end-to-end test is also a complete, executable example:
`python3 tests/test_end_to_end.py`. It uses deterministic scripted assistant
messages in place of live inference and a real local Go runtime. It creates a
temporary mission, verifies a real output, then restores it in a separate
runtime directory. See the included test report for observed results.

## Operational interface

- `start`: bind the literal request and mission specification.
- `next` / `respond`: expose and answer a model request.
- `host-result`: record host observations and scoped evidence.
- `status` / `close-status`: inspect mission and local closure.
- `checkpoint` / `restore`: preserve and recover mission state by SHA-256.
- `replan`: controlled recovery of a failed or blocked mission.

The host remains responsible for authorization and actual execution.
A reported external action is not the same as an executed external action.
No remote persistence, hosted agent binding or third-party model integration
is included in this edition.

## Origins and release boundary

This is an isolated adaptation of the owner's PHOENIX Agent Orchestration
Workbench 0.6.1. The original project is not part of this package.
The bundled upstream runtime is **[scitrera/agent-harness-go](https://github.com/scitrera/agent-harness-go)**, Apache-2.0;
its original archive, LICENSE and NOTICE are retained. The selected PHOENIX Community source is licensed under Apache-2.0; see LICENSE and NOTICE.

See `docs/RELEASE_SCOPE.md` for the precise boundary.
