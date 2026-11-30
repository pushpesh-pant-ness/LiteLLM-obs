# Glossary

> Copied from the Smart Router project (vLLMSemanticRouter), with links pointed at this repository. Its evaluation suite and AWS guides are not part of this stack; they are in `vLLMSemanticRouter-main.zip` next to this project. How the autorouter runs here: [AUTOROUTER.md](../AUTOROUTER.md).

The words this project uses, in plain language, grouped: the parts, how a
request is routed, how it is deployed, and how routing is measured. A term in
*italics* inside an entry has its own entry on this page.

## The parts

| Term | Meaning |
| --- | --- |
| **Smart Router** | This project: a service that picks which AI model should answer each request. |
| **vLLM Semantic Router** (the Router) | The open-source router this project is built on ([upstream](https://github.com/vllm-project/semantic-router)). We run its container image and configure it with [`router/config.yaml`](../../gateway/hooks/autorouter/router/config.yaml); we do not change its code. |
| **LiteLLM** | An open-source proxy that gives one API for many model providers and handles keys, budgets, rate limits and spend logs ([upstream](https://github.com/BerriAI/litellm)). Clients always call LiteLLM; it calls the models. |
| **Hook** (`smart_router_hook`) | The Python file LiteLLM loads to route requests: it asks the *decision API* for a *lane* and swaps in that lane's model ([`integrations/litellm/`](../AUTOROUTER.md)). The bundled LiteLLM image ships the same file. Its settings are the `SMART_ROUTER_*` environment variables ([list](../AUTOROUTER.md#settings)). |
| **`smart-router/auto`** | The model name clients send to LiteLLM. The *hook* replaces it with the chosen lane's model. (`vllm-sr/auto` is the Router's own routing model name, which only the hook sends.) |
| **Decision API** | The Router's only interface: `POST /api/v1/routing/preview` on port 8080, with a bearer token (the *decision token*). The hook asks it which lane fits; it returns the *route*, the lane and every *signal*, without calling a model. |
| **Decision token** | The decision API's bearer token. One value with four names: `ROUTER_PREVIEW_TOKEN` (local `.env`, the Router), the Secrets Manager secret `router-preview-token` (AWS), `SMART_ROUTER_DECISION_TOKEN` (the hook), and `SMART_ROUTER_PREVIEW_TOKEN` (the live smoke tests and the demo page). |
| **Decision model** | A small AI model inside the Router (`vllm-sr/vela3-fast`, on CPU) that answers the model-judged signals in one batched call. It only judges the request; it never answers the user. Not to be confused with the decision API, which is how the hook asks the Router. |
| **Readiness endpoint** | [`router/readiness.py`](../../gateway/hooks/autorouter/router/readiness.py) on port 8081: `GET /ready` (load balancer) and `GET /healthy` (container health checks), status code only, no token. Details: health checks (Smart Router project: `operations.md`). |

## How a request is routed

| Term | Meaning |
| --- | --- |
| **Lane** | A capability tier the Router chooses between: `claude-haiku` (fast, cheap), `claude-sonnet` (balanced), `claude-opus` (strongest). Each environment maps a lane to a real model name (`SMART_ROUTER_LANES` on the hook). |
| **Signal** | One fact about a request that routes test: from a cheap check (is there an image? how long is it? is there an earlier answer?) or from the *decision model* (task type, difficulty, correction, prompt injection). |
| **Confidence / threshold** | How sure the decision model is about a signal (0 to 1), and the minimum it must reach to count, for example "hard" needs ≥ 0.8. |
| **Route** (or *decision*) | A named rule in `router/config.yaml` that sends matching requests to a lane, for example `code`, `simple` or `deep-reasoning`. The route that matched is returned by the decision API and in LiteLLM's `x-smart-router-decision` response header. |
| **Tier / priority** | Order in which routes are tried: safety first (block attacks), then capability (images, very long inputs), then intent (task and difficulty), then the default. Inside a tier, the higher priority wins. |
| **`default-route`** | The route used when nothing else matched, or when the decision model failed or timed out. It goes to the fast lane. |
| **Application hint** | A routing hint an application may send: `metadata.smart_router_task: document-qa` for a question about documents it attached or retrieved. The hook forwards only that key and value; route `document-qa` sends such requests to the fast lane unless judged hard ([routing policy](routing-policy.md#application-hints)). |
| **Routing excerpt** | What the hook sends the Router for a long request: the beginning and end of each long text, joined by `...`, short parts kept whole, images unchanged (`SMART_ROUTER_EXCERPT_TOKENS`, default 500 estimated tokens with fail mode open, off with closed). Only the decision uses it; the model always gets the full request. Tagged `smart-router:excerpted`. |
| **Long-context override** | For an excerpted request, the hook applies the long-context rule itself, because the excerpt hides the length: if the full request is `SMART_ROUTER_LONG_CONTEXT_TOKENS` (default 64,000, counted as characters / 4) or more and not blocked, it uses route `long-context` and lane `SMART_ROUTER_LONG_CONTEXT_LANE` (default `claude-sonnet`) instead of the Router's answer. |
| **Fail mode** (open / closed) | What the hook does when the Router cannot answer (timeout, network error, HTTP 5xx, invalid answer), set by `SMART_ROUTER_FAIL_MODE`: `open` (default) routes to the *fallback lane*, without the prompt-attack check; `closed` (recommended) refuses with HTTP 503. When the Router answered but its prompt-attack check did not run, `open` routes the request as decided (tagged `smart-router:attack-check-skipped`) and `closed` refuses it with HTTP 503. A refusal by the Router itself, or a decision API 4xx, is never sent to the fallback lane. The Router's own switch for a prompt-attack check that could not run is `ROUTER_ATTACK_CHECK_UNAVAILABLE` (`allow` or `refuse`); in the bundled stack one Terraform switch, `attack_check_unavailable`, sets both. |
| **Fallback lane** | The lane fail mode `open` uses when the Router cannot answer: `SMART_ROUTER_FALLBACK_LANE`, default `claude-sonnet`. |
| **Policy version** | The first 12 characters of the hash of the Router's `config.yaml`, so you can tell which policy routed a request. The hook adds it as the `x-smart-router-policy` header and the tag `smart-router:policy:<version>` when the Router reports it. |
| **Proxy mode** (removed) | A second way to route that no longer exists: clients called the Router's own OpenAI-compatible API (port 8899) and the Router forwarded to LiteLLM. It was removed on 2026-11-26 (#18); every request now goes through the hook. The term remains in older evaluation reports (history (Smart Router project: `eval/history/2026-11-proxy-era/README.md`)), which call the hook path *decision mode* and report "both modes" results. Migrating an old setup: upgrading.md (Smart Router project: `upgrading.md`). |

## How it is deployed

| Term | Meaning |
| --- | --- |
| **Bundled / external** | Deployment choice (`litellm_mode` in Terraform). Bundled: this stack also runs its own LiteLLM (with the hook), database and cache, and clients call that LiteLLM. External: only the Router, next to a LiteLLM you already run. |
| **Client key** | The LiteLLM key clients of the bundled stack send (`LITELLM_CLIENT_KEY` locally, secret `litellm-client-key` on AWS). It may call only `smart-router/auto`, so no request skips routing. |

## How routing is measured

| Term | Meaning |
| --- | --- |
| **Probe** | A request with the route it must get, in [`router/probes.yaml`](../../gateway/hooks/autorouter/router/probes.yaml). The live smoke tests send every probe to the decision API and, in the bundled stack, through LiteLLM. |
| **Mock upstream** | `eval/mock_upstream.py` (Smart Router project: `eval/mock_upstream.py`): a stand-in model server (OpenAI-compatible) that returns canned answers, so routing can be tested end to end without calling or paying for a model. |
| **Dataset / real-world suite** | The two evaluation sets: 200 labelled prompts (`eval/dataset/` (Smart Router project: `eval/dataset`)) and 63 realistic cases with files and edge cases (`eval/realworld/` (Smart Router project: `eval/realworld`)). |
| **Exact / over / under** | Evaluation verdicts: the request reached the expected lane, a more expensive one than needed, or a weaker one. |
