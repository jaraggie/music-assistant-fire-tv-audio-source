# Feedback loop

The loop separates automated provider correctness, live API/native behavior, and
physical audio confirmation.

## Automated gate

Run `python3 scripts/feedback_loop.py`. It validates the manifest and executes
the stubbed provider tests. Build output is recorded with a SHA-256 by
`scripts/build_artifact.py`.

## Pi development gate

Use an isolated Music Assistant development instance on the Pi with a separate
data directory and ports. Load this package through MA's development provider
directory mechanism. Do not replace the production MA App or share its mutable
database.

Record a redacted JSON evidence file with these checks:

- `source_discovery`
- `cold_selection`
- `post_expiry_selection`
- `same_source_reuse`
- `source_isolation`
- `probe_side_effects`
- `rollback`

Each check must have `status: "pass"` before the evidence is accepted. The
`physical_audio` field must explicitly be `pass`, `unknown`, or `not_run`; API
success and MA state are not physical-audio proof.

Run `python3 scripts/feedback_loop.py --evidence evidence.json` after the live
run. Keep credentials, bearer tokens, raw audio, and signed URLs out of the
evidence file.

## Promotion

Promotion requires the artifact SHA, live evidence, rollback evidence, and the
Robhub Fire TV change gate. A future public community-catalog submission also
requires a tagged release, catalog checks, and maintainer review.
