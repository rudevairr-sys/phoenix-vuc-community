# Security

PHOENIX VUC Community is a local orchestration prototype, not a hosted agent
service or a security boundary around a privileged host. The host remains
responsible for reviewing requests, granting authorization, and performing
delegated actions.

## Reporting a vulnerability

If private vulnerability reporting is enabled, report suspected vulnerabilities
through GitHub's
[private vulnerability reporting](https://github.com/rudevairr-sys/phoenix-vuc-community/security/advisories/new)
for this repository. Do not include exploit details, credentials, personal
data, or live mission data in a public issue. If private reporting is
unavailable, contact the repository maintainer privately through GitHub before
publishing technical details.

## Security boundaries and safe use

- Use a dedicated local state directory. Mission inputs, outputs, checkpoints,
  and logs may contain sensitive information; protect and remove them as
  appropriate.
- Review the literal objective, plan, requested host actions, and evidence.
  VUC's plan and evidence gates help structure review; they do not grant
  authorization or prove that an external action occurred.
- The community edition does not call a model provider, discover credentials,
  provide remote persistence, or include the private PHOENIX canon and
  integrations. Do not add credentials or live mission data to the repository.
- Bootstrap verifies the bundled runtime's expected hashes. Hashes detect
  changes against the values in the source; they do not independently prove
  that a release or publisher is trustworthy.
- Releases are intended for Linux x86_64. The runtime archive and test coverage
  do not establish support or safety on other platforms or with live models.

## Release status

This is an experimental community release; no response time or maintenance
commitment is promised. When using the project, prefer the latest published
release.
