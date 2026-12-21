#!/usr/bin/env bash
# Build (and optionally verify) the local POC image.
#
# Packages the committed state of the paired checkouts — metrics-service and
# metrics-utility, side by side — into one local image. The build context is
# produced with `git archive HEAD`, so only committed source is packaged;
# working-tree and untracked changes are never included. Nothing is pushed.
# See docs/poc-image-build.md.
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PARENT=$(cd "$REPO_ROOT/.." && pwd)
UTILITY_ROOT="$PARENT/metrics-utility"
STORE_DIR="$PARENT/sample-export"
GENERATION=""
BASE_IMAGE="${POC_METRICS_BASE_IMAGE:-}"
TAG=""
BUILD_ONLY=0
STAGE_ONLY=0

usage() {
    cat <<'EOF'
Usage: tools/poc_image_build.sh [options]

  --build-only        Build the image but skip the isolated verification runs.
  --stage-only        Stage the build context and check it; never call docker.
  --tag TAG           Image tag (default: localhost/anstrat-2255/metrics-poc:<svc7>-<util7>).
  --base-image REF    Cached Metrics Service base image, preferably by digest (or POC_METRICS_BASE_IMAGE).
  --store DIR         Store root holding <generation>/manifest.json
                      (default: ../sample-export). Mounted read-only for verification.
  --generation UUID   Generation to verify (default: the only one under --store).
  -h, --help          Show this help.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --build-only) BUILD_ONLY=1 ;;
        --stage-only) STAGE_ONLY=1 ;;
        --tag) TAG="$2"; shift ;;
        --base-image) BASE_IMAGE="$2"; shift ;;
        --store) STORE_DIR="$2"; shift ;;
        --generation) GENERATION="$2"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

[ -d "$UTILITY_ROOT" ] || { echo "paired metrics-utility checkout not found at $UTILITY_ROOT" >&2; exit 1; }
for repo in "$REPO_ROOT" "$UTILITY_ROOT"; do
    git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
        || { echo "$repo is not a git checkout" >&2; exit 1; }
done
SERVICE_SHA=$(git -C "$REPO_ROOT" rev-parse HEAD)
UTILITY_SHA=$(git -C "$UTILITY_ROOT" rev-parse HEAD)
[ -n "$TAG" ] || TAG="localhost/anstrat-2255/metrics-poc:${SERVICE_SHA:0:7}-${UTILITY_SHA:0:7}"

echo "==> Staging committed source (git archive HEAD)"
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/metrics-poc-context.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT INT TERM
mkdir -p "$STAGE/metrics-service" "$STAGE/metrics-utility"
git -C "$REPO_ROOT" archive "$SERVICE_SHA" | tar -x -C "$STAGE/metrics-service"
git -C "$UTILITY_ROOT" archive "$UTILITY_SHA" | tar -x -C "$STAGE/metrics-utility"
python3 "$REPO_ROOT/tools/poc_locked_parquet_requirements.py" \
    "$STAGE/metrics-service/uv.lock" "$STAGE/locked-parquet-requirements.txt"
cp "$REPO_ROOT/Dockerfile.poc" "$STAGE/Dockerfile.poc"

# Stage must contain only what the build needs and nothing user-local.
fail=0
for required in Dockerfile.poc locked-parquet-requirements.txt \
                metrics-service/apps metrics-service/uv.lock metrics-service/manage.py \
                metrics-utility/metrics_utility; do
    if [ ! -e "$STAGE/$required" ]; then
        echo "staged context is missing: $required" >&2
        fail=1
    fi
done
if [ "$(grep -cE '^(duckdb|pyarrow)==' "$STAGE/locked-parquet-requirements.txt")" -ne 2 ]; then
    echo "staged locked requirements do not contain exactly duckdb and pyarrow" >&2
    fail=1
fi
if find "$STAGE" \( -name .git -o -name .venv -o -name build -o -name '*.egg-info' \
                    -o -name __pycache__ -o -name settings.local.py -o -name '.env*' \
                    -o -name '*.pem' -o -name '*.key' \) -print -quit | grep -q .; then
    echo "staged context contains excluded paths:" >&2
    find "$STAGE" \( -name .git -o -name .venv -o -name build -o -name '*.egg-info' \
                     -o -name __pycache__ -o -name settings.local.py -o -name '.env*' \
                     -o -name '*.pem' -o -name '*.key' \) >&2
    fail=1
fi
[ "$fail" -eq 0 ] || exit 1
echo "stage OK: $(find "$STAGE" -type f | wc -l | tr -d ' ') files"

if [ "$STAGE_ONLY" -eq 1 ]; then
    exit 0
fi

command -v docker >/dev/null || { echo "docker CLI not found" >&2; exit 1; }
[ -n "$BASE_IMAGE" ] || { echo "specify the Metrics Service image using --base-image or POC_METRICS_BASE_IMAGE" >&2; exit 2; }

# DOCKER_BUILDKIT=0: the docker CLI talks to a Podman server whose local image
# store BuildKit (docker-container driver) cannot see; the classic builder
# uses the Podman socket and the cached, digest-pinned base image.
echo "==> Building $TAG"
echo "    base:     $BASE_IMAGE"
echo "    service:  $SERVICE_SHA"
echo "    utility:  $UTILITY_SHA"
DOCKER_BUILDKIT=0 docker build --pull=false \
    --file "$STAGE/Dockerfile.poc" \
    --build-arg BASE_IMAGE="$BASE_IMAGE" \
    --build-arg SERVICE_REVISION="$SERVICE_SHA" \
    --build-arg UTILITY_REVISION="$UTILITY_SHA" \
    -t "$TAG" "$STAGE"

if [ "$BUILD_ONLY" -eq 1 ]; then
    exit 0
fi

[ -d "$STORE_DIR" ] || { echo "store not found: $STORE_DIR (use --store)" >&2; exit 1; }
STORE_DIR=$(cd "$STORE_DIR" && pwd)

resolve_generation() {
    if [ -n "$GENERATION" ]; then
        printf '%s\n' "$GENERATION"
        return
    fi
    local found count
    found=$(find "$STORE_DIR" -mindepth 2 -maxdepth 2 -name manifest.json -print \
        | while IFS= read -r path; do basename "$(dirname "$path")"; done | LC_ALL=C sort)
    count=$(printf '%s\n' "$found" | grep -c . || true)
    if [ "$count" -ne 1 ]; then
        echo "expected exactly one generation manifest under $STORE_DIR, found $count:" >&2
        printf '%s\n' "$found" >&2
        echo "pass --generation UUID (and --store DIR)" >&2
        exit 1
    fi
    printf '%s\n' "$found"
}

GEN=$(resolve_generation)

echo "==> Verify: packaged CLI entrypoint via dumb-init (network none)"
docker run --rm --network none "$TAG" /usr/bin/metrics-service --help

echo "==> Verify: generation $GEN in $STORE_DIR, read-only mount (network none)"
docker run --rm --network none \
    -v "$STORE_DIR:/poc-sample:ro" \
    -e METRICS_SERVICE_POC_ANALYTICS_STORE=/poc-sample \
    "$TAG" /usr/bin/python3.12 manage.py poc_analytics_pipeline verify "$GEN"

echo "==> Done. Image is local only; nothing was pushed or deployed."
