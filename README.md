# Music Assistant Fire TV Audio Source

Experimental community-provider package exposing each explicitly enabled Fire TV
audio-sharing source as a selectable Music Assistant audio source.

## Safety boundary

This provider is not an audio capture implementation. It reads the enabled Fire
TV entities from Home Assistant and starts the existing
`fire_tv_snapshot.audio_share_start` coordinator only after an explicit native
Music Assistant source selection. Metadata scans and stream-detail probes are
read-only and never request consent.

The package enforces one active Fire TV source at a time, stable source IDs,
authorized destination mapping, source-scoped reader paths, active-generation
reuse, expiry recovery, and bounded cleanup. It does not claim physical audio
delivery or synchronization.

## Development

```sh
python3 scripts/validate.py
python3 scripts/build_artifact.py
python3 scripts/feedback_loop.py --evidence path/to/evidence.json
```

The test suite stubs the Music Assistant and Home Assistant boundaries, so CI
does not need household credentials or a live server. The package can be loaded
by a Music Assistant development server with `--dev-providers-dir`; keep that
server isolated from production MA data and player control.

## Pi development deployment

Build an artifact locally, copy only the versioned artifact to the isolated Pi
development MA instance, and record its SHA-256 before loading it. The
deployment target and credentials stay outside this repository. Do not copy the
provider into the production MA App's managed provider directory.

The live feedback loop must verify source discovery, cold selection, manual TV
consent, fresh capture readiness, post-expiry selection, same-source destination
reuse, different-source rejection, no-consent scans/probes, rollback, and the
mandatory Robhub Fire TV gate. Physical audio confirmation remains a separate
manual acceptance step.

## Community catalog path

This repository is intentionally experimental. A future catalog submission still
needs a tagged release, catalog checks, and maintainer review. Until then, use
an isolated development server rather than modifying the production Music
Assistant App.

## License

Apache License 2.0. See `LICENSE`.
