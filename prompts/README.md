# Routing prompts

The prompt set of the autorouter's end-to-end test (`.\run.ps1 test-routing`, `tests/e2e/routing_e2e.py`).
Every prompt is sent by **every** team, through the real path: team key → LiteLLM → autorouter hook →
Router → provider. Then the decision, lane, team model, cost, baseline and saving are checked.

| File | Level | Prompts |
|---|---|---|
| [L1-trivial.yaml](L1-trivial.yaml) | 1 trivial | small talk, a short fact, a vague request |
| [L2-quick.yaml](L2-quick.yaml) | 2 quick | quick sums (with and without an app system prompt), a document question with and without the app's hint |
| [L3-moderate.yaml](L3-moderate.yaml) | 3 moderate | code with tests, a worked calculation, analysis, a long policy, a follow-up turn |
| [L4-hard.yaml](L4-hard.yaml) | 4 hard | proofs (English, Chinese), a hard concurrency bug |
| [L5-special.yaml](L5-special.yaml) | 5 special | a correction, an image, a ~80K-token document, a prompt attack |

16 prompts are the Router's own labelled probes, unchanged (vLLMSemanticRouter
`router/probes.yaml`, here `gateway/hooks/autorouter/router/probes.yaml`). 3 are gateway extras:
`analysis`, `follow-up` and `long-document`.

## Format

```yaml
level: 3                        # 1 trivial ... 5 special; the file's prompts are reported under it
name: moderate
description: Code, worked maths, analysis and longer writing: the balanced lane.
prompts:
  - id: coding                  # unique; E2E_SKIP=coding,image leaves prompts out
    description: Write a function with unit tests.
    source: router probes (vLLMSemanticRouter router/probes.yaml)   # or: gateway extra
    metadata: {smart_router_task: document-qa}   # optional: request metadata (the app's routing hint)
    expect_decisions: [code]    # Router decisions that count as right (gateway/hooks/autorouter/router/config.yaml)
    expect_lane: balanced       # fast | balanced | reasoning | refused, or a list; for reading only
    messages:                   # OpenAI chat messages, sent as they are
      - role: user
        content: Write a Python function that parses ISO-8601 timestamps ...
```

- `content` may also be a list of parts, e.g. `{type: image_url, image_url: {url: data:image/png;base64,...}}`.
- A very long message can be generated instead of written out:

  ```yaml
  - role: user
    generate:
      repeat: "Section {n}. The supplier shall ... "   # {n} = 1, 2, ... times
      times: 1099
      then: "\n\nQuestion: ..."                       # appended once at the end
  ```

- `expect_decisions` is what the test scores the Router against (a miss is a WARN, because decisions
  are model-judged). The lane check comes from the Router policy itself, and `expect_lane` is only
  documentation.
- A prompt whose `expect_decisions` holds `block-prompt-attack` must be refused with HTTP 400 at $0.

## Adding prompts

Add an entry to the file of its level (or a new `L<n>-<name>.yaml`; every `*.yaml` here is
loaded), then run:

```powershell
.\run.ps1 test-routing
```

To try only some prompts or teams, set these environment variables first:

```powershell
$env:E2E_TEAMS = 'search'
$env:E2E_SKIP = 'long-document,image'
```

`tests/test_prompts.py` checks the files offline: format, unique ids, and that every expected
decision exists in the Router policy.
