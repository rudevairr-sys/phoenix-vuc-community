# Release review — functional scope

Included: original Go runtime archive; adapted Python mission planner,
deep agent, operational contract, original evidence scope and session host,
regression tests and newly written end-to-end test. The core is the
maintainer-facing plan/delegation/evidence/checkpoint workflow.
This release also includes GitHub Actions checks, a security reporting policy,
and a tested ZIP distribution with a SHA-256 sidecar.

Changes: direct routing to the original Go harness coordinator; standalone
local-only preflight and closure, removal of private external CodePori bridge
and remote Memorista adapter from the executable path. The native runtime
is unchanged. Some original internal identifiers remain solely for compatibility.
No personal or live mission data is included.

Excluded: private PHOENIX matrix/canon, remote runtime bindings, private
agents and prompts, private persistence adapters, account credentials,
source records, historical checkpoints, and optional Rust/provider integrations.
No change is made to the original installation.

No live model or remote integration was tested in this edition.
The CI and release workflows test the published local behavior; they do not
add remote integrations or change the execution and authorization model.
