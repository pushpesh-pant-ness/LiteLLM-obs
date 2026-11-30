# The gateway's LiteLLM image: the LiteLLM release of config/stack.yaml (images.litellm) with the
# hook pipeline baked in. Built by the runner on every run (step 2), from the context that
# tools/render.py stages in .build/litellm-image/:
#
#   gateway/entrypoint.py       the one callback LiteLLM loads (builds the hook pipeline)
#   gateway/hooks/              hook framework + ONLY the hooks enabled in config/hooks.yaml
#   hooks.json                  their order and settings
#
# So a hook is part of the image exactly when it is enabled: disable it, re-run, and its code is
# gone from the image. The LiteLLM config itself (.build/litellm.yaml) stays mounted.
ARG LITELLM_IMAGE
FROM ${LITELLM_IMAGE}

ARG GATEWAY_HOOKS=""
LABEL org.opencontainers.image.title="llm-gateway-litellm" \
      org.opencontainers.image.description="LiteLLM with the gateway hook pipeline baked in" \
      gateway.hooks="${GATEWAY_HOOKS}"

# Read-only for the non-root LiteLLM user (65532): owned by root, world-readable.
# Order matters: BuildKit creates the missing parent /etc/litellm with the mode of the FIRST copy,
# so the directory (0755) goes first; copied first, hooks.json (0644) would leave /etc/litellm
# not traversable.
COPY --chmod=0755 gateway/ /etc/litellm/gateway/
COPY --chmod=0644 hooks.json /etc/litellm/hooks.json
ENV GATEWAY_HOOKS_FILE=/etc/litellm/hooks.json \
    PYTHONDONTWRITEBYTECODE=1
