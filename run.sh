#!/usr/bin/env bash
# LLM gateway runner (Git Bash / Linux / macOS). Same commands as run.ps1.
#
#   ./run.sh              build + run end to end: validate config, fill .env, pull images,
#                         start, wait until healthy, provision teams / keys / Langfuse projects
#   ./run.sh test-unit    offline tests (tests/gateway, tests/autorouter): no stack needed
#   ./run.sh test         end-to-end self-test of the running stack (temporary keys only)
#   ./run.sh test-routing autorouter end to end: prompts of every complexity, sent by every team
#   ./run.sh provision    re-apply config/teams.yaml + hook setup (no restart)
#   ./run.sh render       only validate config/ and regenerate .build/
#   ./run.sh status | logs [svc] | compose <args> | pull | down
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1
ROOT=$(pwd -W 2>/dev/null || pwd)        # Windows path for Docker Desktop under Git Bash
CMD=${1:-up}; [[ $# -gt 0 ]] && shift
CENV=.build/compose.env

step() { echo; echo "==> $1"; }
die()  { echo "ERROR: $1" >&2; exit 1; }
envval() { { grep -E "^$1=" "$CENV" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | sed "s/^'//; s/'$//"; }
yamlval() { # yamlval images.litellm  (two-level keys of config/stack.yaml only)
  awk -v sec="${1%%.*}" -v key="${1#*.}" '
    /^[^ #][^:]*:/ { cur = $1; sub(":", "", cur) }
    cur == sec && $1 == key":" { v = $2; gsub(/["\047]/, "", v); print v; exit }' config/stack.yaml
}
compose_files() { # compose.yaml + the compose files of enabled hooks (.build/compose-files.txt)
  local f
  if [[ -f .build/compose-files.txt ]]; then
    while IFS= read -r f; do f=${f%$'\r'}; [[ -n "$f" ]] && printf -- '-f\n%s\n' "$f"; done < .build/compose-files.txt
  else printf -- '-f\ncompose.yaml\n'; fi
}
# Image build contexts are copied to a local folder first: inside OneDrive (or another cloud-synced
# folder) files are reparse points, which Docker's builder refuses ("invalid file request").
BUILD_LOCAL="${TMPDIR:-/tmp}/llm-gateway-build/$(basename "$PWD")"
sync_build_context() {
  rm -rf "$BUILD_LOCAL"; mkdir -p "$BUILD_LOCAL/.build"
  cp -R .build/litellm-image "$BUILD_LOCAL/.build/" && cp -R gateway "$BUILD_LOCAL/"
  BUILD_ROOT=$(cd "$BUILD_LOCAL" && { pwd -W 2>/dev/null || pwd; }); export BUILD_ROOT
}
if [[ -z "${BUILD_ROOT:-}" ]]; then
  if [[ -d "$BUILD_LOCAL" ]]; then BUILD_ROOT=$(cd "$BUILD_LOCAL" && { pwd -W 2>/dev/null || pwd; }); else BUILD_ROOT=$ROOT; fi
  export BUILD_ROOT
fi
dc() {
  [[ -f "$CENV" ]] || die "no $CENV yet - run ./run.sh first"
  local files; mapfile -t files < <(compose_files)
  docker compose --env-file "$CENV" "${files[@]}" "$@"
}

docker info >/dev/null 2>&1 || die "Docker is not running."
docker compose version >/dev/null 2>&1 || die "docker compose v2 is required."
mkdir -p .state

case "$CMD" in
  status)    dc ps; exit ;;
  logs)      dc logs -f --tail 100 "$@"; exit ;;
  compose)   dc "$@"; exit ;;
  down)      dc down; echo "Stopped. Data kept in the volumes."; exit ;;
  provision) step provision; dc run --rm -T provision; exit ;;
  test-unit) # offline tests in the LiteLLM image; pytest installed once into volume llm-gateway-pytest
    step "offline tests: tests/gateway, tests/autorouter (no stack needed)"
    LITE=$(yamlval images.litellm); PY=$(yamlval images.python); VOL=llm-gateway-pytest
    if ! docker run --rm -v "$VOL:/pt" "$PY" python -c "import os,sys; sys.exit(0 if os.path.isdir('/pt/pytest') else 1)" >/dev/null 2>&1; then
      echo "  installing pytest into volume $VOL (once)"
      cert=(); [[ -s certs/ca-bundle.pem ]] && cert=(--cert /certs/ca-bundle.pem)
      docker run --rm -v "$VOL:/pt" -v "$ROOT/certs:/certs:ro" "$PY" pip install -q --root-user-action=ignore --target /pt "${cert[@]}" pytest \
        || die "could not install pytest (network / certs/README.md)"
    fi
    docker run --rm --user 0:0 -e PYTHONPATH=/pt -e PYTHONDONTWRITEBYTECODE=1 -e LITELLM_LOCAL_MODEL_COST_MAP=True \
      -v "$VOL:/pt:ro" -v "$ROOT:/w:ro" -w /w --entrypoint python "$LITE" -m pytest -q -p no:cacheprovider tests "$@"
    exit ;;
  test)      step self-test; dc run --rm -T selftest; exit ;;
  test-routing) step "routing end to end (autorouter)"; fwd=(); for v in E2E_TEAMS E2E_SKIP E2E_MAX_TOKENS E2E_PAUSE; do [[ -n "${!v:-}" ]] && fwd+=(-e "$v"); done; dc run --rm -T "${fwd[@]}" --entrypoint python selftest -I -u /w/tests/e2e/routing_e2e.py; exit ;;
  up|pull|render) ;;
  *) die "unknown command '$CMD' (up | test-unit | test | test-routing | provision | render | status | logs | compose | pull | down)" ;;
esac

LITE=$(yamlval images.litellm); PULL=$(yamlval images.pull); PULL=${PULL:-missing}
[[ -n "$LITE" ]] || die "config/stack.yaml: images.litellm is missing"
ensure_image() {
  local img=$1
  if [[ "$PULL" == always ]] || { [[ "$PULL" == missing ]] && ! docker image inspect "$img" >/dev/null 2>&1; }; then
    echo "  pull  $img"; docker pull -q "$img" >/dev/null || die "could not pull $img"
  elif ! docker image inspect "$img" >/dev/null 2>&1; then
    die "image $img is not on this machine and images.pull is 'never'"
  fi
}
render() { docker run --rm --pull never --user 0:0 --entrypoint python -v "$ROOT:/w" -w /w "$LITE" -I tools/render.py "$@"; }

step "1/6 config (config/*.yaml + .env -> .build/)"
ensure_image "$LITE"
render || die "fix the above and run again"
[[ "$CMD" == render ]] && exit 0

step "2/6 images (images.pull: $PULL; build the gateway image)"
mapfile -t IMAGES < <(render --images | tr -d '\r' | sed '/^$/d')
for img in "${IMAGES[@]}"; do ensure_image "$img"; done
lock() {
  echo "# image digests in use - written by run.sh $(date -u +%FT%TZ)"
  for img in "${IMAGES[@]}"; do
    echo "$img  $(docker image inspect --format '{{index .RepoDigests 0}}' "$img" 2>/dev/null || echo '(local build)')"
  done
  [[ "${1:-}" == built ]] && dc config --images 2>/dev/null | tr -d '\r' | grep ':local$' | sort -u | while read -r img; do
    echo "$img  (local build $(docker image inspect --format '{{.Id}}' "$img" 2>/dev/null))"
  done
  return 0
}
echo "  ${#IMAGES[@]} images ready"
[[ "$CMD" == pull ]] && { lock > images.lock; exit 0; }
# The gateway's LiteLLM image (images.litellm + entrypoint + ENABLED hooks only) and the images of
# services enabled hooks add (e.g. the autorouter's Router), built from the pulled bases.
echo "  build gateway image ($(envval IMG_GATEWAY), hooks: $(envval GATEWAY_HOOKS))"
sync_build_context
dc build --quiet || die "docker compose build failed - see above"
lock built > images.lock
echo "  images ready (digests in images.lock)"

if [[ -s certs/corp-root-ca.pem ]]; then
  docker run --rm --pull never --user 0:0 --entrypoint python -v "$ROOT:/w" -w /w "$LITE" -I tools/build_ca_bundle.py \
    || die "could not build certs/ca-bundle.pem"
fi

step "3/6 start containers"
dc up -d --remove-orphans
dc restart litellm >/dev/null     # LiteLLM reads config + hooks only at start

step "4/6 wait until healthy"
HOST=$(envval BIND_ADDRESS); [[ "$HOST" == 0.0.0.0 ]] && HOST=127.0.0.1
check() {
  local name=$1 url=$2 i
  for i in $(seq 1 60); do
    if curl -fsS -o /dev/null --noproxy '*' --max-time 5 "$url" 2>/dev/null; then echo "  ok    $name"; return 0; fi
    sleep 5
  done
  echo "  FAIL  $name did not answer at $url (./run.sh logs $3)"; return 1
}
ok=true
for ((p = $(envval PORT_LITELLM); p <= $(envval PORT_LITELLM_LAST); p++)); do
  check "LiteLLM :$p" "http://$HOST:$p/health/liveliness" litellm || ok=false
done
check Langfuse   "http://$HOST:$(envval PORT_LANGFUSE)/api/public/health" langfuse-web || ok=false
check Grafana    "http://$HOST:$(envval PORT_GRAFANA)/api/health" grafana || ok=false
check Prometheus "http://$HOST:$(envval PORT_PROMETHEUS)/-/ready" prometheus || ok=false
code=$(dc ps -a --format '{{.ExitCode}}' db-setup 2>/dev/null | head -1)
if [[ "$code" == 0 ]]; then echo "  ok    db-setup"; else echo "  FAIL  db-setup (exit ${code:-?})"; ok=false; fi
# Services added by hooks (.build/wait.txt: service|minutes|note). Not ready in time = a note.
if [[ -s .build/wait.txt ]]; then
  while IFS='|' read -r svc minutes note; do
    [[ -n "$svc" ]] || continue
    note=${note%$'\r'}; end=$(( $(date +%s) + minutes * 60 )); health=
    while (( $(date +%s) < end )); do
      health=$(dc ps --format '{{.Health}}' "$svc" 2>/dev/null | head -1 | tr -d '\r')
      [[ "$health" == healthy ]] && break
      sleep 15
    done
    if [[ "$health" == healthy ]]; then echo "  ok    $svc"
    else echo "  note  $svc not ready after $minutes min (${health:-?}): $note. Watch: ./run.sh logs $svc"; fi
  done < .build/wait.txt
fi

step "5/6 provision (teams, keys, Langfuse projects, Grafana team orgs, metrics key)"
if $ok; then dc run --rm -T provision || ok=false; else echo "  skipped (stack not healthy)"; fi

step "6/6 ready"
dc ps --format '  {{.Service}}: {{.State}} {{.Health}}' | sort -u
cat <<EOF

  LiteLLM API  $(envval LITELLM_PUBLIC_URL)          Bearer KEY_<TEAM>_<KEY> (apps) | LITELLM_MASTER_KEY (admin)
  LiteLLM UI   $(envval LITELLM_PUBLIC_URL)/ui       LITELLM_UI_USERNAME / LITELLM_UI_PASSWORD
  Langfuse     $(envval LANGFUSE_PUBLIC_URL)          LANGFUSE_ADMIN_EMAIL / LANGFUSE_ADMIN_PASSWORD
  Grafana      $(envval GRAFANA_PUBLIC_URL)          GRAFANA_ADMIN_USER / GRAFANA_ADMIN_PASSWORD (admin: all teams, autorouter savings)
                                         team-<id> / GRAFANA_TEAM_<ID>_PASSWORD (a team: its own spend only)
  Prometheus   $(envval PROMETHEUS_PUBLIC_URL)
  Credentials: .env (this folder).  Self-test: ./run.sh test
EOF
$ok || { echo; die "some checks failed - see above"; }
