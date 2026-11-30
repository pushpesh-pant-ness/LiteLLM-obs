# syntax=docker/dockerfile:1.7
# vLLM Semantic Router with the Smart Router policy baked in (from vLLMSemanticRouter/router/).
# Built by the runner only while the autorouter hook is enabled (gateway/hooks/autorouter/compose.yaml):
# base image = images.router of config/stack.yaml, pinned by tag AND digest.
#
# The Router only decides; it never calls a model and holds no provider or LiteLLM keys. Its only
# interface is the decision API on :8080 (bearer ROUTER_PREVIEW_TOKEN), reachable on the stack's
# Docker networks only (no host port). Change routing by editing config.yaml and re-running.
ARG VLLM_SR_IMAGE
FROM ${VLLM_SR_IMAGE}

LABEL org.opencontainers.image.title="llm-gateway-autorouter" \
      org.opencontainers.image.description="vLLM Semantic Router for the gateway's autorouter hook"

COPY config.yaml /app/config/config.yaml
# Applies ROUTER_ATTACK_CHECK_UNAVAILABLE, starts the readiness endpoint, then the Router.
COPY --chmod=0755 entrypoint.sh /app/smart-router-entrypoint.sh
COPY --chmod=0644 readiness.py /app/smart-router-readiness.py

# Non-root; a fresh docker volume mounted at /app/models copies this ownership.
RUN mkdir -p /app/models && chown 65532:65532 /app/models
USER 65532:65532

# Writable locations only (/tmp and the model cache volume): the root filesystem is read-only.
ENV HOME=/tmp \
    TMPDIR=/tmp \
    HF_HOME=/app/models/.cache/huggingface \
    VLLM_SR_CONFIG_BACKUP_DIR=/tmp/vllm-sr/config-history

# Upstream `make validate-router`, as a build step: the pinned Router binary checks the policy, so
# an invalid config.yaml fails the image build instead of the running Router. Offline, no model.
RUN ROUTER_PREVIEW_TOKEN=validate-only /usr/local/bin/router --config=/app/config/config.yaml \
        -gateway=extproc -validate-config

# 8080 decision API (token)   8081 readiness for health checks   9190 Prometheus metrics
EXPOSE 8080 8081 9190

# "standalone" refuses to start without an OpenAI-compatible listener, so the Router runs as
# "extproc": same decision API on 8080; the ext_proc gRPC port (50051) is not used or published.
ENTRYPOINT ["/app/smart-router-entrypoint.sh"]
CMD ["-gateway=extproc"]
