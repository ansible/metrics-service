# POC image build — Controller analytics (Parquet) pilot

Packages the paired `metrics-service` and `metrics-utility` checkouts into one
**local** image for verification. Local only: nothing is pushed or deployed.

| File | Purpose |
| --- | --- |
| `Dockerfile.poc` | Build recipe. Shadow-installs the committed checkouts into `/opt/jobs-site` on top of the digest-pinned product base image. |
| `tools/poc_image_build.sh` | Helper: stages the context, builds, tags and (optionally) verifies. |
| `tools/poc_locked_parquet_requirements.py` | Writes the `--require-hashes` requirements for the locked `parquet-poc` extra (`duckdb`, `pyarrow`) from `metrics-service/uv.lock`. |

## What the image contains

- **Base:** supply your deployment's cached Python 3.12 Metrics Service image, preferably by digest. It supplies the packaged runtime; its packages are not upgraded.
- **Committed source only** via `git archive <commit>` for each checkout —
  uncommitted, ignored and untracked files (including secrets) can never
  reach the source archive. Commit the checkout you intend to package first.
- **Shadow install** in `/opt/jobs-site` (prepended on `PYTHONPATH`): both
  checkouts, plus `duckdb` and `pyarrow` pinned and hash-checked from
  `metrics-service/uv.lock` (`parquet-poc` extra). Locked versions are never
  resolved from index ranges.
- Base image's entrypoint (`dumb-init`), user (`metrics`) and working
  directory are unchanged. The default `Dockerfile` is not used.

## Build

Prereqs: docker-compatible CLI whose server answers `docker version`
(Podman 5.6.2 in the reference environment; builds use `DOCKER_BUILDKIT=0`
so the classic builder can use the Podman socket and the cached base image),
and network access to PyPI at build time.

```sh
cd metrics-service
export POC_METRICS_BASE_IMAGE="$AAP_METRICS_IMAGE"
bash tools/poc_image_build.sh                 # build + verify
bash tools/poc_image_build.sh --build-only    # build only
bash tools/poc_image_build.sh --stage-only    # stage and check the context; no docker
```

Tag: `localhost/anstrat-2255/metrics-poc:<service7>-<utility7>`.
The build fails unless everything imports from `/opt/jobs-site`.

## Verify (isolated, read-only sample)

The helper mounts `--store` (default `../sample-export`) read-only and uses
the generation passed via `--generation`, or discovers it: exactly one
`<generation>/manifest.json` must exist under the store. `verify` checks
that inventory, checksums and row counts match the manifest — it does not
attest the manifest is authentic.

```sh
docker run --rm --network none <tag> /usr/bin/metrics-service --help
docker run --rm --network none -v "$STORE:/poc-sample:ro" \
    -e METRICS_SERVICE_POC_ANALYTICS_STORE=/poc-sample \
    <tag> /usr/bin/python3.12 manage.py poc_analytics_pipeline verify <generation>
```

## Limits

- Local proof of packaging only: no cluster, database, Controller, HCC or
  Segment endpoint is contacted or modified (`--network none` and a
  read-only sample mount). Nothing is pushed.
- Exercising `metrics-service --help`, the Django management command and the
  sample verifier does **not** exercise migrations, the task system, nginx
  or the web UI.
- The image captures committed source only. The tag is recreated on rebuild;
  source identity lives in the `poc.service.revision` / `poc.utility.revision`
  labels alongside the digest-pinned `poc.base.image`.
- Python wheels embed build-time metadata, so image digests are not
  bit-reproducible; reproduce by git refs and labels, not by image ID.
