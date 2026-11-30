"""Smart Router decision client, vendored from vLLMSemanticRouter
(integrations/litellm/smart_router_hook.py).

Gateway note: in this stack the class below is NOT registered with LiteLLM directly. The
autorouter hook (gateway/hooks/autorouter/hook.py) builds it from the config/hooks.yaml settings,
runs it inside the gateway hook pipeline, maps the chosen lane to the CALLING TEAM's model, and
records cost and savings for the admin. Only change from upstream: no module-level instance (the
upstream `proxy_handler_instance`), so importing this file never reads os.environ.

Upstream description:

LiteLLM pre-call hook: route "smart-router/auto" with the Smart Router.

Decision mode. Clients keep calling YOUR LiteLLM with their own keys and send
model "smart-router/auto". For each such request this hook asks the Smart
Router's decision API (POST /api/v1/routing/preview: signals and decision
only, no generation) which lane fits, maps the lane to one of your LiteLLM
models, and lets LiteLLM call that model as usual. So every request is:

  - authenticated, budgeted, rate-limited and logged under the caller's own
    key, with the real model and its real cost;
  - retried, streamed and load-balanced by LiteLLM as usual;
  - tagged "smart-router", "smart-router:<decision>" and
    "smart-router:policy:<version>" in LiteLLM's logs;
  - recorded with why: the policy version and the deciding signals (task,
    difficulty, prompt-attack and correction scores, runner-up route) in the
    request metadata and the hook's log line, as names and numbers only;
  - answered with x-smart-router-decision / -lane / -model / -policy headers.

The Router never sees provider credentials and never generates text. Prompt
injection attempts (decision "block-prompt-attack" by default) are refused
here with HTTP 400 before any model is called.

A request for smart-router/auto never reaches a model without a decision
unless the Router is unavailable and the fail mode is "open":

  - combined with other models ("smart-router/auto,x", a LiteLLM batch
    completion that would call the backstop unrouted)     -> HTTP 400
  - sent with client-side fallbacks (fallbacks, context_window_fallbacks,
    content_policy_fallbacks: entries can carry their own messages) -> HTTP 400
  - and for ANY model: a fallback setting (request body or key/team
    router_settings_override) that names smart-router/auto  -> HTTP 400
  - not a chat completion with a non-empty messages list   -> HTTP 400
  - larger than SMART_ROUTER_MAX_PROMPT_BYTES once encoded  -> HTTP 413
  - the decision API answers 4xx (bad body, WAF, limits)   -> HTTP 400
    (413 and 429 are passed on; 401, a token problem, is HTTP 503)
  - the Router is unavailable (timeout, network error, 5xx, invalid answer)
    or answers a lane you did not map: SMART_ROUTER_FAIL_MODE decides,
    "open" (default) sends the request to the fallback lane WITHOUT the
    prompt-attack check, "closed" (recommended) rejects it with HTTP 503.

Requests for every other model pass through untouched, unless a fallback
names smart-router/auto.

Routing excerpt. The Router's decision model reads every token it is sent,
and on CPU that takes about 30 ms per token: 500 tokens of prose take about
12 s, a pasted CSV or log can keep it busy for minutes, and then every request
after it falls back unchecked (docs/known-issues.md, issue 1). So when the
messages hold more than SMART_ROUTER_EXCERPT_TOKENS (estimated) tokens of
text, the Router is sent an excerpt: the longest texts are cut to their
beginning and end, joined by "...", until the total fits; short
texts (usually the user's actual question) stay whole. Tokens are estimated
from the kind of characters (estimate_tokens): a character of prose is about
0.3 tokens, a digit, a symbol or a CJK character about 1, so a CSV is cut
about three times shorter than prose. Only the routing request is cut: the
model still receives the full request. Trade-offs:

  - the prompt-attack check reads the excerpt, so an instruction hidden in the
    middle of a long document is not seen. With fail mode "open" that is no
    loss: without the excerpt such a request times out and reaches the
    fallback lane with no check at all, so the excerpt is on by default. With
    "closed", the same request would be refused (503) instead, so the excerpt
    would weaken the check: it is off by default there and only turned on by
    setting SMART_ROUTER_EXCERPT_TOKENS explicitly (the hook logs a warning).
    Excerpted requests are tagged "smart-router:excerpted" for auditing;
  - the excerpt hides the request's length, so the hook applies the Router's
    long-context rule itself: an excerpted request estimated at
    SMART_ROUTER_LONG_CONTEXT_TOKENS or more, counted like the Router does
    (characters / 4, not the decision model's tokens), that is not
    blocked goes to SMART_ROUTER_LONG_CONTEXT_LANE as decision "long-context".

Install (docs/integration-existing-litellm.md):
  1. Put this file on LiteLLM's PYTHONPATH (bake it into your LiteLLM image).
  2. config.yaml:  litellm_settings.callbacks: ["smart_router_hook.proxy_handler_instance"]
     and a backstop model_list entry named smart-router/auto (example in
     integrations/litellm/config.example.yaml).
  3. Environment of the LiteLLM tasks:
       SMART_ROUTER_DECISION_URL    https://<router-alb>/api/v1/routing/preview   (required)
       SMART_ROUTER_DECISION_TOKEN  bearer token: <stack>/router-preview-token secret (required)
       SMART_ROUTER_LANES           claude-haiku=<model>,claude-sonnet=<model>,claude-opus=<model> (required)
       SMART_ROUTER_AUTO_MODEL      model name clients send          (default smart-router/auto)
       SMART_ROUTER_ROUTING_MODEL   the Router's routing model name (default vllm-sr/auto)
       SMART_ROUTER_FALLBACK_LANE   lane used when the Router fails  (default claude-sonnet)
       SMART_ROUTER_FAIL_MODE       open | closed                    (default open; closed recommended)
       SMART_ROUTER_BLOCK_DECISIONS decisions to refuse, comma list  (default block-prompt-attack)
       SMART_ROUTER_MAX_PROMPT_BYTES largest request, bytes, before the excerpt (default 8388608 = 8 MiB)
       SMART_ROUTER_EXCERPT_TOKENS  text the Router reads at most, estimated tokens; 0 = no excerpt
                                    (default 500 with fail mode open, 0 with closed)
       SMART_ROUTER_LONG_CONTEXT_TOKENS  long-context threshold for excerpted requests (default 64000,
                                    the Router's long_context signal)
       SMART_ROUTER_LONG_CONTEXT_LANE    lane for them                (default claude-sonnet)
       SMART_ROUTER_TIMEOUT_S       decision API timeout, seconds    (default 5)
       SMART_ROUTER_CA_BUNDLE       PEM file for a private CA        (optional)
       SMART_ROUTER_KEEPALIVE       reuse connections to the Router  (default true; "false" for a
                                    DNS name with one address per Router task, such as Cloud Map,
                                    so every decision resolves it again and spreads across tasks)
       SMART_ROUTER_ALLOW_HTTP      "true" only for plain HTTP inside a private network
                                    (the bundled stack, local tests)

Security: TLS certificates are always verified; the token is never logged;
prompt and answer text are never logged by this hook.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

# No dataclasses here: LiteLLM loads callback files with importlib without
# registering them in sys.modules, which breaks @dataclass at import time.

try:  # Inside the LiteLLM proxy.
    import httpx
    from fastapi import HTTPException
    from litellm.integrations.custom_logger import CustomLogger

    try:
        from litellm._logging import verbose_proxy_logger as log
    except Exception:  # pragma: no cover - older LiteLLM
        log = logging.getLogger("smart_router_hook")
except ImportError:  # Unit tests run without LiteLLM installed.
    httpx = None  # type: ignore[assignment]
    log = logging.getLogger("smart_router_hook")

    class CustomLogger:  # type: ignore[no-redef]
        pass

    class HTTPException(Exception):  # type: ignore[no-redef]
        def __init__(self, status_code: int, detail: Any = None) -> None:
            super().__init__(status_code, detail)
            self.status_code = status_code
            self.detail = detail


LANES = ("claude-haiku", "claude-sonnet", "claude-opus")
DEFAULT_AUTO_MODEL = "smart-router/auto"
# Room for a full-size image (Bedrock takes up to 3.75 MB per image, ~5 MB
# base64-encoded) or a document at the top of the Router's long-context
# signal (1024K tokens, ~4 MB of text), with headroom.
DEFAULT_MAX_PROMPT_BYTES = 8 * 1024 * 1024
# What the CPU decision model reads in about 12 s on a laptop (about 30 ms a
# token, docs/known-issues.md, issue 1). Raise it with a faster (GPU)
# decision model, up to its 32K-token input.
DEFAULT_EXCERPT_TOKENS = 500
# No text is cut below this, so every message keeps its start and end.
MIN_EXCERPT_BLOCK_TOKENS = 50
# Same as the Router's long_context signal (router/config.yaml). The Router
# counts that signal as about characters / 4, not with the decision model's
# tokenizer: 52K Chinese characters (~80K real tokens) and a 228K-character CSV
# (~190K) stay below 64K, 280K characters of prose are above.
DEFAULT_LONG_CONTEXT_TOKENS = 64_000
ROUTER_CHARS_PER_TOKEN = 4
# Connections from one LiteLLM worker to the Router (httpx's own defaults).
# Beyond this, decisions wait in the client instead of piling onto a busy Router.
MAX_ROUTER_CONNECTIONS = 100
MAX_KEPT_ROUTER_CONNECTIONS = 20
_ASCII_LETTERS = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ASCII_DIGITS = b"0123456789"
_ASCII_SPACE = b" \t\n\r\x0b\x0c"
_WORD = re.compile(rb"[A-Za-z]+")
# A plain ellipsis: a worded marker ("[... 32,098 characters left out for
# routing ...]") read like a meta-instruction and raised the prompt-attack score
# of harmless documents from about 0.3 to 0.7 (integrations/litellm/e2e). The
# count is logged instead (excerpt_omitted_chars).
EXCERPT_MARKER = "\n...\n"
LONG_CONTEXT_DECISION = "long-context"
_CHAT_CALL_TYPES = {"completion", "acompletion"}
# The decision API rejects unknown fields: send only what it reads.
_MESSAGE_FIELDS = ("role", "name", "content", "tool_calls", "tool_call_id", "function_call", "refusal")
# max_tokens is left out on purpose: the preview would count it into the
# prompt's token estimate for context signals, which the chat path doesn't.
_REQUEST_FIELDS = ("tools", "functions", "tool_choice", "function_call", "response_format")
_INFO_KEY = "smart_router"
# Routing hints a client may send in the request's `metadata` (router/config.yaml,
# `metadata` signals). Only these keys and values are forwarded: LiteLLM's
# request metadata also carries its own fields (keys, users, teams), which must
# not leave LiteLLM. A hint can only make a request cheaper (route
# `document-qa`, below the "hard" route).
HINT_KEY = "smart_router_task"
HINT_VALUES = frozenset({"document-qa"})

# For a policy that adds a `clarify` route back (the shipped one has none).
CLARIFY_PROMPT = (
    "The user's request is missing key details. Before doing the work, ask two or "
    "three short, specific questions about the goal, the audience, the scope and the "
    "expected format. Do not guess."
)


class ConfigError(ValueError):
    pass


def _auto_model(env: Mapping[str, str]) -> str:
    return env.get("SMART_ROUTER_AUTO_MODEL", "").strip() or DEFAULT_AUTO_MODEL


class Settings(NamedTuple):
    decision_url: str
    token: str
    lanes: Mapping[str, str]
    auto_model: str = DEFAULT_AUTO_MODEL
    # The model name the Router's recipe is published under: not the name
    # clients send to LiteLLM.
    routing_model: str = "vllm-sr/auto"
    fallback_lane: str = "claude-sonnet"
    fail_closed: bool = False
    block_decisions: frozenset = frozenset({"block-prompt-attack"})
    max_prompt_bytes: int = DEFAULT_MAX_PROMPT_BYTES
    timeout_s: float = 5.0
    ca_bundle: str | None = None
    keepalive: bool = True
    excerpt_tokens: int = DEFAULT_EXCERPT_TOKENS
    long_context_tokens: int = DEFAULT_LONG_CONTEXT_TOKENS
    long_context_lane: str = "claude-sonnet"

    def __repr__(self) -> str:  # never print the token
        return f"Settings(decision_url={self.decision_url!r}, lanes={dict(self.lanes)!r}, fail_closed={self.fail_closed})"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        url = env.get("SMART_ROUTER_DECISION_URL", "").strip()
        token = env.get("SMART_ROUTER_DECISION_TOKEN", "").strip()
        if not url:
            raise ConfigError("SMART_ROUTER_DECISION_URL is required")
        allow_http = env.get("SMART_ROUTER_ALLOW_HTTP", "").strip().lower() == "true"
        if not url.startswith("https://") and not (allow_http and url.startswith("http://")):
            raise ConfigError("SMART_ROUTER_DECISION_URL must be https:// (SMART_ROUTER_ALLOW_HTTP=true only inside a private network)")
        if not token:
            raise ConfigError("SMART_ROUTER_DECISION_TOKEN is required")

        lanes = parse_lanes(env.get("SMART_ROUTER_LANES", ""))
        fallback = env.get("SMART_ROUTER_FALLBACK_LANE", "claude-sonnet").strip()
        if fallback not in lanes:
            raise ConfigError(f"SMART_ROUTER_FALLBACK_LANE {fallback!r} is not one of the mapped lanes")
        mode = env.get("SMART_ROUTER_FAIL_MODE", "open").strip().lower()
        if mode not in ("open", "closed"):
            raise ConfigError("SMART_ROUTER_FAIL_MODE must be 'open' or 'closed'")
        try:
            timeout = float(env.get("SMART_ROUTER_TIMEOUT_S", "5"))
        except ValueError as error:
            raise ConfigError("SMART_ROUTER_TIMEOUT_S must be a number") from error
        if not 0 < timeout <= 60:
            raise ConfigError("SMART_ROUTER_TIMEOUT_S must be between 0 and 60")
        try:
            max_bytes = int(env.get("SMART_ROUTER_MAX_PROMPT_BYTES", "").strip() or DEFAULT_MAX_PROMPT_BYTES)
        except ValueError as error:
            raise ConfigError("SMART_ROUTER_MAX_PROMPT_BYTES must be a whole number of bytes") from error
        if max_bytes <= 0:
            raise ConfigError("SMART_ROUTER_MAX_PROMPT_BYTES must be greater than 0")
        blocks = frozenset(
            d.strip() for d in env.get("SMART_ROUTER_BLOCK_DECISIONS", "block-prompt-attack").split(",") if d.strip()
        )
        # Off by default when failing closed: there a request the Router cannot
        # check in time is refused, and an excerpt would let it through after a
        # partial prompt-attack check.
        default_excerpt = 0 if mode == "closed" else DEFAULT_EXCERPT_TOKENS
        excerpt = _whole_number(env, "SMART_ROUTER_EXCERPT_TOKENS", default_excerpt, minimum=0)
        if 0 < excerpt < MIN_EXCERPT_BLOCK_TOKENS:
            raise ConfigError(f"SMART_ROUTER_EXCERPT_TOKENS must be 0 (no excerpt) or at least {MIN_EXCERPT_BLOCK_TOKENS}")
        long_tokens = _whole_number(env, "SMART_ROUTER_LONG_CONTEXT_TOKENS", DEFAULT_LONG_CONTEXT_TOKENS, minimum=1)
        long_lane = env.get("SMART_ROUTER_LONG_CONTEXT_LANE", "claude-sonnet").strip()
        if long_lane not in lanes:
            raise ConfigError(f"SMART_ROUTER_LONG_CONTEXT_LANE {long_lane!r} is not one of the mapped lanes")
        return cls(
            decision_url=url,
            token=token,
            lanes=lanes,
            auto_model=_auto_model(env),
            routing_model=env.get("SMART_ROUTER_ROUTING_MODEL", "vllm-sr/auto").strip() or "vllm-sr/auto",
            fallback_lane=fallback,
            fail_closed=mode == "closed",
            block_decisions=blocks,
            max_prompt_bytes=max_bytes,
            timeout_s=timeout,
            ca_bundle=env.get("SMART_ROUTER_CA_BUNDLE", "").strip() or None,
            keepalive=_keepalive(env),
            excerpt_tokens=excerpt,
            long_context_tokens=long_tokens,
            long_context_lane=long_lane,
        )


def _keepalive(env: Mapping[str, str]) -> bool:
    raw = env.get("SMART_ROUTER_KEEPALIVE", "").strip().lower()
    if raw in ("", "true"):
        return True
    if raw == "false":
        return False
    raise ConfigError("SMART_ROUTER_KEEPALIVE must be 'true' or 'false'")


def _whole_number(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError as error:
        raise ConfigError(f"{name} must be a whole number") from error
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return value


def parse_lanes(raw: str) -> dict[str, str]:
    """"claude-haiku=a,claude-sonnet=b,claude-opus=c" -> {lane: litellm model}."""
    lanes: dict[str, str] = {}
    for item in raw.split(","):
        if not item.strip():
            continue
        lane, sep, model = item.partition("=")
        lane, model = lane.strip(), model.strip()
        if not sep or not lane or not model:
            raise ConfigError(f"SMART_ROUTER_LANES entry {item.strip()!r} must look like lane=model")
        if lane not in LANES:
            raise ConfigError(f"unknown lane {lane!r} in SMART_ROUTER_LANES (lanes: {', '.join(LANES)})")
        lanes[lane] = model
    missing = [lane for lane in LANES if lane not in lanes]
    if missing:
        raise ConfigError(f"SMART_ROUTER_LANES is missing {', '.join(missing)}")
    return lanes


def _refuse(status: int, error: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "message": message})


def _unavailable() -> HTTPException:
    return _refuse(503, "router_unavailable", "Routing is unavailable; try again shortly.")


def preview_body(data: Mapping[str, Any], routing_model: str) -> dict[str, Any]:
    """The decision API request: the Router's routing model, the messages and
    the fields that affect routing."""
    messages = []
    for message in data.get("messages") or []:
        if isinstance(message, dict):
            kept = {k: message[k] for k in _MESSAGE_FIELDS if message.get(k) is not None}
            kept.setdefault("content", message.get("content"))
            messages.append(kept)
    body: dict[str, Any] = {"model": routing_model, "messages": messages}
    for key in _REQUEST_FIELDS:
        if data.get(key) is not None:
            body[key] = data[key]
    hint = routing_hint(data)
    if hint:
        body["metadata"] = {HINT_KEY: hint}
    return body


def routing_hint(data: Mapping[str, Any]) -> str | None:
    """The client's routing hint (`metadata.smart_router_task`), if it is a known one."""
    for key in ("metadata", "litellm_metadata"):
        md = data.get(key)
        value = md.get(HINT_KEY) if isinstance(md, dict) else None
        if isinstance(value, str) and value.strip() in HINT_VALUES:
            return value.strip()
    return None


def _text_slots(messages: list[dict]) -> list[tuple[int, int | None, str]]:
    """(message index, content part index or None, text) for every text in the messages."""
    slots = []
    for i, message in enumerate(messages):
        content = message.get("content")
        if isinstance(content, str):
            slots.append((i, None, content))
        elif isinstance(content, list):
            for j, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    slots.append((i, j, part["text"]))
    return slots


def estimate_tokens(text: str) -> float:
    """About how many tokens the Router's decision model reads for `text`.

    Fitted on its tokenizer (vela3-fast): within 25% for prose, code, CSV,
    JSON, logs, URLs, hex dumps, Spanish, Hindi, Chinese and binary noise
    (prose is about 3.6 characters a token, CSV 1.2, Chinese 0.65). Random
    letter strings (base64, generated IDs) come out about 40% low. A word
    counts once, and its letters past the sixth half a token each, because
    long or made-up words split into pieces. Fast on megabytes.
    """
    ascii_bytes = text.encode("ascii", "ignore")
    letters = len(ascii_bytes) - len(ascii_bytes.translate(None, _ASCII_LETTERS))
    digits = len(ascii_bytes) - len(ascii_bytes.translate(None, _ASCII_DIGITS))
    spaces = len(ascii_bytes) - len(ascii_bytes.translate(None, _ASCII_SPACE))
    symbols = len(ascii_bytes) - letters - digits - spaces
    other = len(text) - len(ascii_bytes)  # non-ASCII characters
    words = _WORD.findall(ascii_bytes)
    long_word_letters = sum(len(w) - 6 for w in words if len(w) > 6)
    return 1.4 * len(words) + 0.5 * long_word_letters + 0.9 * digits + 0.8 * symbols + 1.75 * other


def _cap(lengths: list[float], budget: float) -> float:
    """The largest per-text size so that the texts, each cut to it, fit in `budget` (water filling)."""
    remaining, left = budget, len(lengths)
    for length in sorted(lengths):
        if length * left <= remaining:
            remaining -= length
            left -= 1
            continue
        return remaining // left
    return max(lengths)


def _cut(text: str, keep: int) -> str:
    keep = max(2, min(keep, len(text)))
    head = (keep + 1) // 2
    tail = keep - head
    return text[:head] + EXCERPT_MARKER + (text[-tail:] if tail else "")


def excerpt_messages(messages: list[dict], budget: int) -> tuple[list[dict], float, int]:
    """Cut the longest texts to beginning + end, so the text totals about
    `budget` estimated tokens. Returns the messages, the estimated tokens of
    the whole text, and how many characters were left out (0: unchanged).
    Short texts are kept whole. Never changes `messages`."""
    slots = _text_slots(messages)
    sizes = [estimate_tokens(text) for _, _, text in slots]
    total = sum(sizes)
    if budget <= 0 or total <= budget:
        return messages, total, 0
    cap = max(_cap(sizes, budget), MIN_EXCERPT_BLOCK_TOKENS)
    out = [dict(m) for m in messages]
    omitted = 0
    for (i, j, text), size in zip(slots, sizes, strict=True):
        if size <= cap:
            continue
        keep = max(2, min(len(text), int(len(text) * cap / size)))  # same density, fewer characters
        omitted += len(text) - keep
        cut = _cut(text, keep)
        if j is None:
            out[i]["content"] = cut
        else:
            if out[i]["content"] is messages[i]["content"]:
                out[i]["content"] = [dict(p) if isinstance(p, dict) else p for p in messages[i]["content"]]
            out[i]["content"][j]["text"] = cut
    return out, total, omitted


class Preview(NamedTuple):
    """The routing request as sent, and what the excerpt did to it."""

    payload: bytes
    text_chars: int  # characters of text in the client's messages
    omitted_chars: int  # characters left out by the routing excerpt (0: sent whole)


def _encode(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def prepare_preview(data: Mapping[str, Any], settings: Settings) -> Preview:
    """The exact bytes sent to the decision API, with the routing excerpt applied.

    Raises HTTPException(413) when the whole request (before the excerpt) is
    above SMART_ROUTER_MAX_PROMPT_BYTES, and HTTPException(400) if it cannot
    be encoded as JSON. Both are decided here, before any call, so neither can
    turn into a fallback.
    """
    body = preview_body(data, settings.routing_model)
    try:
        full = _encode(body)
    except (TypeError, ValueError) as error:  # NaN/Infinity, lone surrogates, non-JSON objects
        raise _refuse(400, "request_rejected", "This request could not be prepared for routing.") from error
    if len(full) > settings.max_prompt_bytes:
        raise _refuse(
            413,
            "request_too_large",
            f"This request is too large to route ({len(full)} bytes; the limit is {settings.max_prompt_bytes}).",
        )
    text_chars = sum(len(text) for _, _, text in _text_slots(body["messages"]))
    messages, _, omitted = excerpt_messages(body["messages"], settings.excerpt_tokens)
    if not omitted:
        return Preview(full, text_chars, 0)
    return Preview(_encode({**body, "messages": messages}), text_chars, omitted)


def encode_preview(data: Mapping[str, Any], settings: Settings) -> bytes:
    """The exact bytes sent to the decision API (see prepare_preview)."""
    return prepare_preview(data, settings).payload


def decision_api_rejection(status: int) -> HTTPException:
    """The caller's answer when the decision API refuses a request (HTTP 4xx).

    Never a fallback: a caller can provoke most 4xx (an oversized or malformed
    body, a WAF signature, a rate limit), and falling back would skip the
    prompt-attack check.
    """
    if status == 401:  # the hook's own token was refused: an operator problem
        return _unavailable()
    if status == 413:
        return _refuse(413, "request_too_large", "This request is too large to route.")
    if status == 429:
        return _refuse(429, "router_rate_limited", "Routing is busy; try again shortly.")
    return _refuse(400, "request_rejected", "This request was rejected by the routing service.")


class Answer(NamedTuple):
    """What the decision API said.

    problem: the Router could not answer (network error, timeout, 5xx,
        invalid answer); the fail mode applies.
    rejected_status: the decision API refused the request (4xx); the request
        is refused whatever the fail mode.
    """

    decision: str | None = None
    lane: str | None = None
    problem: str | None = None
    rejected_status: int | None = None
    details: dict | None = None  # decision_details(): why, as names and numbers
    # The Router refused on purpose: its prompt-attack check could not run and
    # it is set to refuse (ROUTER_ATTACK_CHECK_UNAVAILABLE=refuse). Never the fallback lane.
    refused_unchecked: bool = False


# Names the Router reports (signals, labels, routes) come from router/config.yaml,
# but they are checked anyway, so nothing else can reach logs or metadata.
_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_HASH = re.compile(r"^[0-9a-fA-F]{8,128}$")


def _score(value: Any, digits: int) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:  # NaN
        return None
    return round(float(value), digits)


def decision_details(body: Mapping[str, Any]) -> dict:
    """Why the Router chose its route: the policy version and the deciding
    signals, as names and numbers only.

    Never copies text from the request: the decision API echoes the prompt
    (`original_text`), and that must not reach logs or LiteLLM's spend logs.

      policy         first 12 characters of the Router's config hash: which
                     version of router/config.yaml decided
      task           [label, confidence] of the strongest task label
      difficulty     [label, confidence] of the strongest difficulty label
      prompt_attack  jailbreak score (blocked at >= 0.8 by default)
      correction     "the last answer was wrong" score
      runner_up      the route that would have won next
      signal_errors  signals the decision model failed to answer (timeouts)
    """
    out: dict[str, Any] = {}
    config_hash = body.get("config_hash")
    if isinstance(config_hash, str) and _HASH.match(config_hash):
        out["policy"] = config_hash[:12].lower()
    confidences = body.get("signal_confidences")
    confidences = confidences if isinstance(confidences, dict) else {}
    for name, prefix in (("task", "systemone:task:"), ("difficulty", "systemone:difficulty:")):
        labels = [
            (key[len(prefix):], score)
            for key, value in confidences.items()
            if isinstance(key, str) and key.startswith(prefix) and _NAME.match(key[len(prefix):])
            and (score := _score(value, 2)) is not None
        ]
        if labels:
            out[name] = list(max(labels, key=lambda item: item[1]))
    for name, key, digits in (("prompt_attack", "jailbreak:prompt_attack", 3), ("correction", "systemone:correction", 2)):
        score = _score(confidences.get(key), digits)
        if score is not None:
            out[name] = score
    ranking = body.get("decision_ranking")
    runner_up = ranking.get("runner_up") if isinstance(ranking, dict) else None
    if isinstance(runner_up, str) and _NAME.match(runner_up):
        out["runner_up"] = runner_up
    errors = body.get("signal_errors")
    if isinstance(errors, dict) and errors:
        out["signal_errors"] = sorted(k for k in errors if isinstance(k, str) and _NAME.match(k))
        reason = errors.get("jailbreak:prompt_attack")
        if isinstance(reason, str) and _NAME.match(reason):
            out["attack_check_error"] = reason  # why the prompt-attack check has no answer
    return out


ATTACK_SIGNAL = "jailbreak:prompt_attack"


def _refused_unchecked(resp: Any) -> bool:
    """A 503 that says the prompt-attack check failed and the route asked to refuse (`fail_request`)."""
    try:
        body = resp.json()
    except Exception:
        return False
    matches = body.get("signal_error_matches") if isinstance(body, dict) else None
    return isinstance(matches, dict) and matches.get(ATTACK_SIGNAL) is True


# The check had nothing to read (an empty message): nothing was let through unchecked.
NOTHING_TO_CHECK = "systemone_invalid_question"


def request_is_empty(messages: Any) -> bool:
    """No message carries anything to check: every content is empty or
    whitespace text, with no other parts (images, files) and no tool calls."""
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            return False
        if message.get("tool_calls") or message.get("function_call"):
            return False
        content = message.get("content")
        if content is None:
            continue
        if isinstance(content, str):
            if content.strip():
                return False
        elif isinstance(content, list):
            for part in content:
                if not (isinstance(part, dict) and part.get("type") == "text"
                        and isinstance(part.get("text"), str) and not part["text"].strip()):
                    return False
        else:
            return False
    return True


def attack_check_skipped(answer: Answer, messages: Any = None) -> bool:
    """The Router answered, but reports that its prompt-attack check failed (signal_errors).

    Not when there was nothing to check: an empty message reports
    `systemone_invalid_question`, and refusing it as "routing unavailable"
    (HTTP 503) would blame an outage for a client's empty request. The
    Router's reason alone is not trusted for that exemption: the hook must
    see for itself that the request is empty (request_is_empty).
    """
    details = answer.details or {}
    if ATTACK_SIGNAL not in (details.get("signal_errors") or []):
        return False
    return not (details.get("attack_check_error") == NOTHING_TO_CHECK and request_is_empty(messages))


def details_for_log(details: Mapping[str, Any] | None) -> str:
    """ policy=… task=code:0.99 difficulty=easy:0.84 prompt_attack=0.0 … (leading space; empty if none)."""
    if not details:
        return ""
    parts = []
    for key, value in details.items():
        if isinstance(value, list) and key == "signal_errors":
            parts.append(f"{key}={','.join(value)}")
        elif isinstance(value, list):
            parts.append(f"{key}={value[0]}:{value[1]}")
        else:
            parts.append(f"{key}={value}")
    return " " + " ".join(parts)


class Route(NamedTuple):
    decision: str
    lane: str
    model: str
    problem: str | None = None


def resolve(settings: Settings, answer: Answer, messages: Any = None) -> Route:
    """Turn the Router's answer (or failure) into the model LiteLLM should call.

    Raises HTTPException for a refused request (decision API 4xx), a blocked
    decision (400), and when the Router failed and fail mode is closed (503).
    """
    if answer.rejected_status is not None:
        raise decision_api_rejection(answer.rejected_status)
    if answer.refused_unchecked:
        # The Router's own setting says refuse: the hook's fail mode does not override it.
        raise _unavailable()
    decision, lane, problem = answer.decision, answer.lane, answer.problem
    if not problem and decision in settings.block_decisions:
        raise _refuse(400, "request_blocked", "This request was blocked by the content policy. Please rephrase it.")
    if not problem and lane not in settings.lanes:
        problem = f"router selected lane {lane!r}, which SMART_ROUTER_LANES does not map"
    if not problem and settings.fail_closed and attack_check_skipped(answer, messages):
        # The Router answered, but its prompt-attack check did not run (the
        # decision model timed out on it): failing closed means not unchecked.
        problem = "the prompt-attack check did not run"
    if problem:
        if settings.fail_closed:
            raise _unavailable()
        return Route("fallback", settings.fallback_lane, settings.lanes[settings.fallback_lane], problem)
    return Route(str(decision), str(lane), settings.lanes[str(lane)])


def _model_names(model: Any) -> list[str]:
    """The model names LiteLLM will call for this `model` value.

    LiteLLM treats a comma-separated chat `model` ("a,b") as a batch
    completion over each stripped name, so the auto model hidden in such a
    list would reach its backstop deployment without a decision.
    """
    if isinstance(model, str):
        return [name.strip() for name in model.split(",")]
    if isinstance(model, (list, tuple)):
        return [name.strip() for item in model if isinstance(item, str) for name in item.split(",")]
    return []


# Fallback settings LiteLLM's router reads per request: client-side ones from
# the request body, key/team ones from router_settings_override.
_FALLBACK_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks", "default_fallbacks")


def _fallback_targets(value: Any) -> set[str]:
    """Every string anywhere in a fallback setting, keys included, split and
    stripped like a model value.

    Deliberately shape-blind: LiteLLM reads the same dict either as a
    client-side entry ({"model": "a", "messages": ...}) or as a mapping
    ({"model": ["b"], "a": ["c"]} maps both "model" and "a"), so guessing
    the shape here could miss a target LiteLLM will call.
    """
    if isinstance(value, str):
        return set(_model_names(value))
    if isinstance(value, (list, tuple)):
        return {name for item in value for name in _fallback_targets(item)}
    if isinstance(value, dict):
        return {name for key, item in value.items() for name in _fallback_targets(key) | _fallback_targets(item)}
    return set()


def _fallback_settings(data: Mapping[str, Any]) -> list[Any]:
    sources = [data]
    override = data.get("router_settings_override")
    if isinstance(override, dict):
        sources.append(override)
    return [source[field] for source in sources for field in _FALLBACK_FIELDS if source.get(field)]


def _is_chat_request(data: Mapping[str, Any], call_type: Any) -> bool:
    messages = data.get("messages")
    return (
        call_type in _CHAT_CALL_TYPES
        and isinstance(messages, list)
        and bool(messages)
        and all(isinstance(message, dict) for message in messages)
    )


def _metadata(data: dict) -> dict | None:
    """The request's LiteLLM metadata dict (created if absent), or None."""
    key = "litellm_metadata" if isinstance(data.get("litellm_metadata"), dict) else "metadata"
    md = data.get(key)
    if md is None:
        md = data[key] = {}
    return md if isinstance(md, dict) else None


class SmartRouterHook(CustomLogger):
    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        super().__init__()
        env = os.environ if env is None else env
        self.settings: Settings | None = None
        self.config_problem: str | None = None
        # Known even when the rest of the configuration is broken, so a
        # misconfigured hook still guards the right model name.
        self.auto_model = _auto_model(env)
        self._client = None
        try:
            self.settings = Settings.from_env(env)
            if self.settings.fail_closed and self.settings.excerpt_tokens:
                log.warning(
                    "smart_router_hook: SMART_ROUTER_EXCERPT_TOKENS=%s with fail mode closed: long requests are "
                    "routed after a prompt-attack check of an excerpt instead of being refused",
                    self.settings.excerpt_tokens,
                )
        except ConfigError as error:
            # Don't take LiteLLM down: every smart-router/auto request is
            # rejected (503) until the configuration is fixed.
            self.config_problem = f"misconfigured: {error}"
            log.error("smart_router_hook: %s", error)

    def _http(self):
        if self._client is None or self._client.is_closed:
            assert self.settings is not None
            # Without keep-alive, every decision opens a new connection and
            # resolves the Router's name again: with one DNS record per Router
            # task (Cloud Map), a kept connection would send every decision of
            # this LiteLLM task to the same Router task.
            # Limits are explicit: httpx.Limits() alone means NO cap on
            # connections, unlike the client's default (100 open, 20 kept).
            limits = httpx.Limits(
                max_connections=MAX_ROUTER_CONNECTIONS,
                max_keepalive_connections=MAX_KEPT_ROUTER_CONNECTIONS if self.settings.keepalive else 0,
            )
            self._client = httpx.AsyncClient(
                timeout=self.settings.timeout_s,
                verify=self.settings.ca_bundle or True,
                follow_redirects=False,
                limits=limits,
            )
        return self._client

    async def ask_router(self, payload: bytes) -> Answer:
        """POST the encoded preview request. Never raises."""
        assert self.settings is not None
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.settings.token}"}
        try:
            resp = await self._http().post(self.settings.decision_url, content=payload, headers=headers)
        except Exception as exc:  # network errors, timeouts
            return Answer(problem=f"decision call failed ({type(exc).__name__})")
        status = resp.status_code
        if 400 <= status < 500:
            return Answer(problem=f"decision API returned HTTP {status}", rejected_status=status)
        if status == 503 and _refused_unchecked(resp):
            return Answer(problem="the Router refused: its prompt-attack check could not run", refused_unchecked=True)
        if status != 200:
            return Answer(problem=f"decision API returned HTTP {status}")
        try:
            body = resp.json()
        except ValueError:
            return Answer(problem="decision API returned invalid JSON")
        if not isinstance(body, dict):
            return Answer(problem="decision API returned an unexpected answer")
        result = body.get("decision_result")
        decision = body.get("routing_decision") or (result.get("decision_name") if isinstance(result, dict) else None)
        lane = body.get("selected_model")
        return Answer(
            decision if isinstance(decision, str) else None,
            lane if isinstance(lane, str) else None,
            details=decision_details(body),
        )

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = data.get("model")
        if any(self.auto_model in _fallback_targets(setting) for setting in _fallback_settings(data)):
            # LiteLLM's router would call the backstop deployment unrouted.
            log.info("smart_router_hook: action=rejected status=400 reason=auto_model_as_fallback")
            raise _refuse(400, "unsupported_request", f"{self.auto_model} cannot be used as a fallback model.")
        if model != self.auto_model:
            if self.auto_model not in _model_names(model):
                return data
            if not (isinstance(model, str) and model.strip() == self.auto_model):
                # "smart-router/auto,team-haiku": a LiteLLM batch completion
                # that would call the backstop deployment unrouted.
                log.info("smart_router_hook: action=rejected status=400 reason=combined_models")
                raise _refuse(
                    400,
                    "unsupported_request",
                    f"{self.auto_model} cannot be combined with other models in one request.",
                )
        client_fallbacks = [field for field in _FALLBACK_FIELDS if data.get(field)]
        if client_fallbacks:
            # A client-side fallback entry can carry its own messages, which
            # the Router never sees, and would override the routed lane.
            log.info("smart_router_hook: action=rejected status=400 reason=client_fallbacks")
            raise _refuse(
                400,
                "unsupported_request",
                f"{self.auto_model} picks the model itself; remove {', '.join(client_fallbacks)} from the request.",
            )
        if not _is_chat_request(data, call_type):
            # smart-router/auto is a real model_list entry (the backstop), so
            # passing this through would reach a model with no decision.
            log.info("smart_router_hook: action=rejected status=400 reason=unsupported_request call_type=%s", call_type)
            raise _refuse(
                400,
                "unsupported_request",
                f"{self.auto_model} only routes chat completions (/v1/chat/completions) with a non-empty messages list.",
            )
        if self.settings is None:
            log.error("smart_router_hook: %s; rejecting %s", self.config_problem, self.auto_model)
            raise _refuse(503, "router_unavailable", "Routing is not configured.")

        try:
            preview = prepare_preview(data, self.settings)
        except HTTPException as error:
            log.info("smart_router_hook: action=rejected status=%s reason=%s", error.status_code, error.detail["error"])
            raise

        started = time.monotonic()
        answer = await self.ask_router(preview.payload)
        decision_ms = round((time.monotonic() - started) * 1000, 1)
        excerpt = f" excerpt_omitted_chars={preview.omitted_chars}" if preview.omitted_chars else ""
        why = details_for_log(answer.details)
        try:
            route = resolve(self.settings, answer, data.get("messages"))
        except HTTPException as error:
            if answer.problem:
                log.warning("smart_router_hook: %s; rejected with HTTP %s decision_ms=%s%s", answer.problem, error.status_code, decision_ms, excerpt)
            elif error.status_code == 503 and attack_check_skipped(answer, data.get("messages")):
                log.warning(
                    "smart_router_hook: the prompt-attack check did not run; rejected with HTTP 503 decision_ms=%s%s%s",
                    decision_ms, excerpt, why,
                )
            else:
                log.info(
                    "smart_router_hook: decision=%s action=rejected status=%s decision_ms=%s%s%s",
                    answer.decision, error.status_code, decision_ms, excerpt, why,
                )
            raise
        if route.problem:
            log.warning("smart_router_hook: %s; using fallback lane %s", route.problem, route.lane)
        elif preview.omitted_chars and preview.text_chars / ROUTER_CHARS_PER_TOKEN >= self.settings.long_context_tokens:
            # The excerpt hid the length the Router's long-context rule reads.
            lane = self.settings.long_context_lane
            route = Route(LONG_CONTEXT_DECISION, lane, self.settings.lanes[lane])

        data["model"] = route.model
        if route.decision == "clarify":
            data["messages"] = [{"role": "system", "content": CLARIFY_PROMPT}, *data["messages"]]
        md = _metadata(data)
        details = answer.details or {}
        skipped = not route.problem and attack_check_skipped(answer, data.get("messages"))
        if skipped:
            log.warning("smart_router_hook: the prompt-attack check did not run; routed unchecked (SMART_ROUTER_FAIL_MODE=open)")
        overridden = route.decision != answer.decision and not route.problem
        if md is not None:
            md[_INFO_KEY] = {
                "decision": route.decision,
                "lane": route.lane,
                "model": route.model,
                "decision_ms": decision_ms,
                **({"problem": route.problem} if route.problem else {}),
                **({"excerpt_omitted_chars": preview.omitted_chars} if preview.omitted_chars else {}),
                **({"hint": hint} if (hint := routing_hint(data)) else {}),
                # The Router's own route, when the hook replaced it (long-context rule).
                **({"router_decision": answer.decision} if overridden else {}),
                **details,
            }
            tags = md.get("tags") if isinstance(md.get("tags"), list) else []
            md["tags"] = [
                *tags,
                "smart-router",
                f"smart-router:{route.decision}",
                *(["smart-router:excerpted"] if preview.omitted_chars else []),
                # Fail mode open: routed although the prompt-attack check did not run.
                *(["smart-router:attack-check-skipped"] if skipped else []),
                # Which version of router/config.yaml decided: spend can be compared across policy changes.
                *([f"smart-router:policy:{details['policy']}"] if details.get("policy") else []),
            ]
        log.info(
            "smart_router_hook: decision=%s lane=%s model=%s decision_ms=%s%s%s%s",
            route.decision, route.lane, route.model, decision_ms, excerpt,
            f" router_decision={answer.decision}" if overridden else "", why,
        )
        return data

    async def async_post_call_response_headers_hook(
        self, data, user_api_key_dict, response, request_headers=None, litellm_call_info=None
    ):
        md = data.get("litellm_metadata") if isinstance(data.get("litellm_metadata"), dict) else data.get("metadata")
        info = md.get(_INFO_KEY) if isinstance(md, dict) else None
        if not isinstance(info, dict):
            return None
        return {
            "x-smart-router-decision": str(info.get("decision")),
            "x-smart-router-lane": str(info.get("lane")),
            "x-smart-router-model": str(info.get("model")),
            "x-smart-router-decision-ms": str(info.get("decision_ms")),
            **({"x-smart-router-policy": str(info["policy"])} if info.get("policy") else {}),
        }
