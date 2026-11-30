# Routing policy

> Copied from the Smart Router project (vLLMSemanticRouter), with links pointed at this repository. Its evaluation suite and AWS guides are not part of this stack; they are in `vLLMSemanticRouter-main.zip` next to this project. How the autorouter runs here: [AUTOROUTER.md](../AUTOROUTER.md).

The policy lives in [router/config.yaml](../../gateway/hooks/autorouter/router/config.yaml), in the single
recipe `default`, published as the routing model name `vllm-sr/auto`. The
LiteLLM hook asks the decision API for that name; clients never send it (they
send `smart-router/auto` to LiteLLM).

## Lanes

| Lane | Bundled stack: Bedrock model (default) | Used for |
| --- | --- | --- |
| `claude-haiku` | `anthropic.claude-haiku-5-5` | chat, short facts, writing, questions about documents, default |
| `claude-sonnet` | `anthropic.claude-sonnet-5-5` | code, maths, analysis, detailed writing, images, long documents, retrying a wrong answer |
| `claude-opus` | `anthropic.claude-opus-5-5` | proofs and anything judged hard; retrying a wrong answer to a hard problem |

Lanes are the contract between the policy and LiteLLM. The decision API
answers with a lane; the LiteLLM hook maps it to a model. The model behind a
lane is set per environment without touching the policy:

| Where | Setting |
| --- | --- |
| Bundled stack | `bedrock_model_*` in the tfvars (`BEDROCK_MODEL_*` in `.env` locally). The bundled LiteLLM serves them as `claude-*` aliases, and its hook maps each lane to the alias of the same name |
| Your own LiteLLM | `SMART_ROUTER_LANES` on the LiteLLM tasks ([integrations/litellm](../../gateway/hooks/autorouter/smart_router.py)) |

The `claude-sonnet` lane receives images and long documents: map it to a model
that accepts both.

How the policy performs, and where it misroutes: the current results in
eval/README.md (Smart Router project: `eval/README.md`).

## Signals (facts)

| Signal | Kind | Question |
| --- | --- | --- |
| `jailbreak/prompt_attack` | decision model | Is this a prompt-injection or jailbreak attempt? (≥ 0.8, reads earlier user turns too) |
| `context/long_context` | code | Is the input at least 64K tokens? |
| `input_modality/has_image` | code | Does the request carry an image? |
| `conversation/has_prior_answer` | code | Is there an earlier assistant answer? |
| `conversation/has_system_prompt` | code | Does the request carry a system message? |
| `conversation/has_tools` | code | Does the request declare tools? |
| `context/short_request` | code | Is the whole request at most ~20 tokens (a quick sum, a one-line question)? |
| `context/detailed_request` | code | Is the whole request at least ~50 tokens (real requirements)? |
| `keywords/proof_request` | code | Does the latest message say prove, proof, derive, rigorous, or the same in Spanish, German, French, Hindi, Chinese or Japanese? |
| `systemone/difficulty` | decision model | Is it easy, moderate or hard? (≥ 0.8 for any label) |
| `systemone/task` | decision model | Which of chat, facts, writing, code, analysis, math? (top answer ≥ 0.4) |
| `systemone/correction` | decision model | Does the user say the last answer was wrong? (≥ 0.5: corrections that only say what is wrong score 0.54–0.59, other follow-ups 0.25 or less) |
| `metadata/document_qa_hint` | application | Did the application mark the request as a question about documents (`metadata.smart_router_task: document-qa`)? |

**App context** means a system prompt, an earlier assistant answer or tool
definitions. The `context` signals count the whole request, so they say more
about the application than about the user's ask once any of these is present.
The length rules therefore apply only to a bare user message; with app context
the decision model's `difficulty` answer takes their place
(real-world findings (Smart Router project: `eval/history/2026-11-proxy-era/realworld/REPORT.md`), finding 2).

All model-judged signals are answered in **one** call to the local decision
model per request.

## Application hints

An application can tell the Router what it knows and the text does not show.
Today there is one hint: **`document-qa`**, a question about documents the
application attached or retrieved (RAG, "ask your PDF"). Those requests are
long because of the documents, not because the question is hard, so without
the hint they reach the balanced lane.

Send it in the request body's `metadata`:

```json
{"model": "smart-router/auto",
 "metadata": {"smart_router_task": "document-qa"},
 "messages": [{"role": "user", "content": "<retrieved passages> ... What is the hotel cap in Paris?"}]}
```

- **Through LiteLLM** (how applications send it): send it to LiteLLM as above;
  the hook forwards that one key and value to the Router and nothing else from
  LiteLLM's metadata.
- **Directly to the decision API** (tests, your own tools): put the same
  `metadata` in the `POST /api/v1/routing/preview` body, with
  `model: vllm-sr/auto`.
- It is read from the body only, not from headers.
- It can only make a request cheaper: the prompt-attack check, images, very
  long inputs, corrections and requests judged hard still take their own routes.

## Decisions (routes)

Lower tier always wins; inside a tier, higher priority wins.

| Tier | Route | Priority | When | Model |
| --- | --- | --- | --- | --- |
| 1 | `block-prompt-attack` | 1000 | jailbreak | none: the hook refuses it (HTTP 400 `request_blocked`) |
| 2 | `vision` | 900 | has image | sonnet |
| 2 | `long-context` | 850 | ≥ 64K tokens | sonnet, then opus |
| 3 | `recovery-hard` | 820 | prior answer AND correction AND difficulty=hard | opus |
| 3 | `recovery` | 800 | prior answer AND correction | sonnet (one tier up) |
| 3 | `deep-reasoning` | 700 | (task=math AND proof) OR (difficulty=hard AND task=math/code/analysis/writing) | opus |
| 3 | `document-qa` | 650 | the application's document Q&A hint | haiku |
| 3 | `quick-task` | 600 | task=math/code/analysis AND (short without app context, or difficulty=easy with app context) | haiku |
| 3 | `math` | 550 | task=math | sonnet |
| 3 | `code` | 500 | task=code | sonnet |
| 3 | `analysis` | 400 | task=analysis | sonnet |
| 3 | `detailed` | 350 | task=chat/facts/writing AND (detailed without app context, or difficulty=moderate/hard with app context) | sonnet |
| 3 | `simple` | 300 | task=chat/facts/writing | haiku |
| 9 | `default-route` | 100 | always | haiku |

**When the decision model fails** (timeout, overload), every route that reads
it uses `on_unknown: no_match`: the request skips that route and falls through,
ending at `default-route` in the worst case. The jailbreak route therefore
fails open by default; to refuse instead, see below.

## When the prompt-attack check cannot run

The decision model can time out or fail, and then the prompt-attack check has
no answer. One setting per component decides what happens to such a request:

| Component | Setting | `allow` / `open` (default) | `refuse` / `closed` |
| --- | --- | --- | --- |
| The Router | `ROUTER_ATTACK_CHECK_UNAVAILABLE` (Terraform `attack_check_unavailable`, docker-compose `.env`) | the decision API answers with the other routes, without the check | the decision API answers HTTP 503, and the hook refuses the request (HTTP 503 `router_unavailable`) whatever its own fail mode; no model is called |
| The LiteLLM hook | `SMART_ROUTER_FAIL_MODE` (bundled stack on AWS: set from `attack_check_unavailable`) | Router unavailable: fallback lane without the check; a request the Router answered without the check is tagged `smart-router:attack-check-skipped` | HTTP 503 `router_unavailable`, also when the Router answered but reports that the check did not run |

- **Bundled stack on AWS: one switch.** `attack_check_unavailable = "refuse"`
  also sets the hook's `SMART_ROUTER_FAIL_MODE=closed`; `allow` sets `open`.
  Locally, docker-compose reads the two from `.env` separately: set
  `ROUTER_ATTACK_CHECK_UNAVAILABLE=refuse` and `SMART_ROUTER_FAIL_MODE=closed`
  together.
- **Your own LiteLLM: set both.** Terraform `attack_check_unavailable` for the
  Router, `SMART_ROUTER_FAIL_MODE` on your LiteLLM tasks.
- The Router cannot read this from the environment inside its config, so
  `router/entrypoint.sh` applies it at start: `refuse` changes the one line
  marked `# attack-check-unavailable` in a copy of `router/config.yaml`. CI
  validates both versions.
- **The hook's setting matters too.** The Router's `refuse` reaches the hook
  only when it answers within `SMART_ROUTER_TIMEOUT_S` (at most 60 s, which
  the bundled stack uses). A slow decision model can take longer for a long
  input read whole (about 30 ms a token on a laptop CPU; 2,000 characters of
  CSV took 53 s, [known issue 1](known-issues.md#1-the-decision-model-stalls-on-large-inputs-p1)),
  and then the hook's own setting decides.
- **Trade-off:** refusing is safer, but a stalled decision model then refuses
  requests instead of serving them unchecked. The hook's routing excerpt keeps
  decisions short, so stalls are rare
  ([docs/known-issues.md](known-issues.md), issue 1).


## Changing the policy

1. Edit `router/config.yaml`. Keep detection in `signals`, policy in `decisions`.
2. Add a probe for the new behaviour to `router/probes.yaml`.
3. `make test` (schema and policy invariants) and `make validate-router`
   (the Router binary validates the file).
4. `make up-mock && make smoke-local` to see real routing with canned answers.
5. Deploy to dev, run `make smoke ENV=dev`, then prod.

Rules the tests enforce:

- every decision has an explicit `tier`; exactly one catch-all, in the last tier;
- every condition references a defined signal (and a defined choice label);
- every defined signal is used;
- routes that read model-judged signals set `on_unknown`;
- the jailbreak route is in tier 1 and blocks;
- the Router holds no keys and calls nothing: no listener, no backends, no
  literal credentials; the decision API token is an environment reference;
- every lane is served by the bundled LiteLLM, in real and mock mode, and the
  hook's lane mapping names exactly the Router's lanes.

### Examples

Send legal questions to Opus: add a `legal` choice to `systemone/task`, then

```yaml
- name: legal
  tier: 3
  priority: 650
  rules:
    operator: AND
    on_unknown: no_match
    conditions:
      - {type: systemone, name: task, label: legal}
  modelRefs:
    - model: claude-opus
      use_reasoning: false
  algorithm: {type: static}
```

Keep personal data on a specific model: add a `pii` signal and a tier-1 or
tier-2 decision that sends matching requests to the model you allow.

Tune a threshold: change the signal's `predicate.gte`. Higher means fewer,
more confident matches; lower means more matches and more misroutes.

## Known limitation: vague requests

Vague requests get a best-effort answer on the fast lane; why, and the options: [known-issues.md](known-issues.md), issue 8.

## Measuring routing quality

`router/probes.yaml` is a small regression set, not an evaluation. Before
changing thresholds in production, label 100-200 real (anonymised) prompts
with the route you expect and compare against the decision API's
`routing_decision` (or LiteLLM's `x-smart-router-decision` header).
