#!/bin/sh
# Start the Router with the per-environment settings it cannot read from the
# environment itself, then hand over to the Router (arguments are passed on).
# Also starts router/readiness.py (GET :8081/ready and /healthy, the decision
# API's health without its token, for health checks) and keeps it running.
#
#   ROUTER_ATTACK_CHECK_UNAVAILABLE   what happens to a request when the
#                                     prompt-attack check could not run
#                                     (the decision model timed out or failed)
#     allow  (default)  continue to the other routes, without the check
#     refuse            the request fails; no model is called
#
# The Router reads `${NAME}` only in some fields, not in a route's
# `on_unknown`, so `refuse` writes a copy of router/config.yaml to /tmp with
# the marked line changed. The shipped file stays valid as it is.
set -eu

config=/app/config/config.yaml
marker="# attack-check-unavailable"

case "${ROUTER_ATTACK_CHECK_UNAVAILABLE:-allow}" in
  allow)
    ;;
  refuse)
    rendered="${TMPDIR:-/tmp}/router-config.yaml"
    # No end-of-line anchor: a checkout with CRLF line endings must work too.
    sed "s/on_unknown: no_match\( *\)$marker/on_unknown: fail_request\1$marker/" "$config" > "$rendered"
    if ! grep -q "on_unknown: fail_request *$marker" "$rendered"; then
      echo "entrypoint: the line marked '$marker' was not found in $config" >&2
      exit 1
    fi
    config="$rendered"
    echo "entrypoint: ROUTER_ATTACK_CHECK_UNAVAILABLE=refuse (requests the prompt-attack check could not see are refused)" >&2
    ;;
  *)
    echo "entrypoint: ROUTER_ATTACK_CHECK_UNAVAILABLE must be 'allow' or 'refuse', not '${ROUTER_ATTACK_CHECK_UNAVAILABLE}'" >&2
    exit 1
    ;;
esac

# Health checks cannot send the decision API's token; readiness.py answers for
# them. ECS and Cloud Map depend on it, so it is restarted whenever it exits
# (the pause keeps a persistent failure, such as a taken port, from spinning).
(
  while :; do
    python3 /app/smart-router-readiness.py
    echo "smart-router: readiness.py exited with status $?; restarting in 5 s" >&2
    sleep 5
  done
) &

exec /usr/local/bin/router --config="$config" "$@"
