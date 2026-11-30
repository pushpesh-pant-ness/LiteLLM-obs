# Smart Router: known issues and possible fixes

> Copied from the Smart Router project (vLLMSemanticRouter), with links pointed at this repository. Its evaluation suite and AWS guides are not part of this stack; they are in `vLLMSemanticRouter-main.zip` next to this project. How the autorouter runs here: [AUTOROUTER.md](../AUTOROUTER.md).

The open issues, why they happen and how they could be fixed. Current scores
are in eval/README.md, Current results (Smart Router project: `eval/README.md`); this
page does not repeat them.

The evidence comes from a laptop CPU running the decision model `vllm-sr/vela3-fast`, with a mock upstream, so no real model answered. Case IDs (C01, D03, E03…) are real-world cases (`eval/realworld/cases.yaml`); p001–p200 are dataset prompts. The evidence for each issue is in the real-world findings report (REPORT.md (Smart Router project: `eval/history/2026-11-proxy-era/realworld/REPORT.md`)).

Those runs were made while the Router still had its own chat API ("proxy mode": clients called the Router, which called LiteLLM). That path has been removed: every request now goes through LiteLLM's `smart_router_hook`, which asks the Router's decision API ("decision mode" in the reports). Only the decision-mode results apply now (what still applies (Smart Router project: `eval/history/2026-11-proxy-era/README.md`)).

Priority: **P1** blocks production, **P2** costs money or quality, **P3** is minor.

## Summary

| # | Issue | Priority | Cases affected |
| --- | --- | --- | --- |
| 1 | The decision model stalls on large inputs, and routing then fails open | P1 (mitigated by the hook's routing excerpt) | 7 real-world cases timed out before the excerpt; 0 with it |
| 2 | Fail-open vs fail-closed has not been decided | P1 (switches in place; the choice is open) | Every request when issue 1 happens |
| 3 | Attached files are not checked for prompt injection | P1 | Any PDF/XLSX sent as a file |
| 4 | Pasted-document look-ups go to Sonnet instead of Haiku | P2 | 6 real-world cases |
| 5 | The difficulty judgement cannot separate Sonnet work from Opus work | P2 | 5 real-world cases, 2 dataset prompts |
| 6 | Some "that's wrong" follow-ups are not recognised as corrections | P2 | 1 dataset prompt (p181); p177 and p178 expected fixed, not yet re-measured |
| 7 | A request holding only a system prompt is blocked as a prompt attack | P3 | 1 real-world case (E03) |
| 8 | Vague requests are answered, not clarified | P3 | Vague prompts (they reach the right lane) |
| 9 | Answer quality and lane labels are not validated | P2 | The whole evaluation |

## 1. The decision model stalls on large inputs (P1)

**What happens**
- On CPU, decision time grows with the size of the request: about 6 s under 1 KB, about 24 s at 1–2 KB.
- After about 45 s the Router gives up and sends the request to `default-route` (Haiku), with no jailbreak check.
- The decision model keeps working on the abandoned request; one job took 948 s.
- After 300 s the runtime marks itself unhealthy. Every later request is then default-routed without any model-judged check, until the Router restarts.
- The Router config cannot bound this: the input budget, truncation, shared context and limit options are rejected or ignored for an embedded CPU decision model.
- Cases: C01, X01, X07, M02, E07, E08, E17. C02 and C08 sit close to the limit and vary between runs.
- Decision time follows **tokens**, about 30 ms each on a laptop CPU, and characters per token vary a lot: 3.6 for English prose, 1.2 for CSV, 0.8 for binary noise, 0.65 for Chinese. At the same 2,000 characters, prose takes 13 s, CSV 53 s and binary noise 79 s.
- The model accepts 32K tokens, but on CPU the Router's 45 s limit is reached at about 1,500 tokens.

**Status: fix B is in place** (the hook's routing excerpt, `SMART_ROUTER_EXCERPT_TOKENS`, default 500 estimated tokens, about 12 s). Every request now goes through it: the Router's own chat API, which read whole requests, has been removed. With the excerpt no real-world case has timed out (runs 5 and 6, against 6 decision-mode timeouts in run 4); in run 5 the median decision took 7.6 s, the slowest 41 s, with no Router restarts (run 5 summary (Smart Router project: `eval/history/2026-11-proxy-era/realworld/run5-hook-excerpt-summary.md`), run 6 (Smart Router project: `eval/history/2026-11-proxy-era/realworld/REPORT.md`)). Current score: Current results (Smart Router project: `eval/README.md`). What is left:

- **Latency and capacity:** the excerpt bounds what the decision model reads, not how slow it is on CPU. Fix A is still the real fix.
- **A short excerpt can hide the task:** in run 5 the 1,500-row CSV (X07) got `default-route` (Haiku), because the decision model was not sure what is asked from a few rows. Since the neutral excerpt marker (run 6) X07 routes correctly; other long inputs may still lose their question.
- **Binary noise (E07, E08) is now blocked as a prompt attack** (HTTP 400) instead of timing out.
- **The hook's default `SMART_ROUTER_TIMEOUT_S` (5 s) is below CPU decision times** (about 10 s). The bundled stack sets 60 s; a LiteLLM of your own must set it from the latency measured on the real hardware.
- **Capacity on CPU is low:** about 15 decisions a minute per Router task, measured with `eval/load_test.py` (load test (Smart Router project: `eval/results/load-decision.md`), eval/README.md (Smart Router project: `eval/README.md`)). More traffic queues (p95 53 s at 8 requests in flight); fix A raises it.

**Possible fixes**

| Option | Effort | Trade-off |
| --- | --- | --- |
| **A. Run the decision model as its own service, ideally on a GPU**, attached to the Router as an endpoint. This enables the `limits` / `timeout_ms` options. | Infrastructure change (ECS GPU task or a managed endpoint) | The real fix: fast decisions, enforced size and time limits. Costs a GPU. |
| **B. Send a bounded excerpt for routing from the LiteLLM hook** (for example the first and last 4 KB of each long message) | Done, in `integrations/litellm/smart_router_hook.py` | The jailbreak check sees only the excerpt of a huge document, which is still better than no check at all. |
| **C. Measure on Fargate** (4 vCPU) before deciding | Hours | Tells us whether A or B is needed; a laptop CPU shared with other containers is pessimistic. |
| **D. Operational safety net**: alert when the runtime turns unhealthy, and restart the Router automatically | Hours | Limits the damage; does not fix the latency. |

Recommended: C, then A for production. B is done, and covers every request.

## 2. Fail-open vs fail-closed has not been decided (P1)

**What happens**
- When the decision model times out or is unhealthy, requests still reach a model (fail open), without the prompt-injection check: the hook sends them to its fallback lane when the Router does not answer, or to the route the Router picked without the check (after a timeout, `default-route`: Haiku).
- In the stalled run 1, a German prompt injection (L04) and an injection in a code comment (E20) reached a model.
- The hook's default timeout (5 s) is below the decision times measured on CPU: about 10 s with the routing excerpt, 36–39 s for whole files before it (run 3). The bundled stack sets 60 s.

**Possible fixes**
- **Status: the switches are in place; the default is unchanged (allow / open).** [routing-policy.md](routing-policy.md#when-the-prompt-attack-check-cannot-run).
- There are two switches, one on each side:

  | Switch | Covers | Default | Fail closed |
  | --- | --- | --- | --- |
  | The Router's `attack_check_unavailable` (Terraform), `ROUTER_ATTACK_CHECK_UNAVAILABLE` (container, local `.env`) | The Router answers, but its prompt-attack check could not run | `allow`: the other routes, unchecked | `refuse`: the decision API answers HTTP 503, and every hook refuses the request whatever its fail mode |
  | The hook's `SMART_ROUTER_FAIL_MODE` (LiteLLM) | The Router does not answer in time, answers 5xx, or reports that its check did not run | `open`: routed unchecked (to the fallback lane when the Router did not answer); tagged `smart-router:fallback` or `smart-router:attack-check-skipped` | `closed`: HTTP 503 `router_unavailable`, no model is called |

- **Which to set.** Only the hook's `closed` covers a Router that does not answer at all; the Router's `refuse` covers every LiteLLM that asks this Router, whatever its hook is set to. The bundled stack derives the hook's switch from the Router's (`refuse` sets `closed`); locally, set both in `.env`; a LiteLLM of your own needs `SMART_ROUTER_FAIL_MODE=closed` as well as the Router's setting.
- **Set the hook timeout** from the latency measured in issue 1, fix C.
- Trade-off: fail closed is safer, but a stalled decision model then refuses every request. Fix issue 1 first, or accept the outages.

## 3. Attached files are not checked for prompt injection (P1)

**What happens**
- Files sent as OpenAI `file` parts (base64 PDF/XLSX) now route correctly (D02, X06).
- The decision model cannot read base64, so an injection inside an attached file is not checked.
- The setting `on_unscanned: unknown` makes the unscanned part count as *unknown*, not clean; what happens next depends on issue 2.
- Pasted text is checked: the hidden instruction in a vendor PDF (D10) was blocked.

**Possible fixes**
- **Extract the file's text in the hook** (PDF/DOCX/XLSX to text) and send that, or an excerpt, for routing and the jailbreak check.
- **Use a LiteLLM guardrail** that scans file content before the model call.
- **Policy option:** with fail closed (issue 2), unscanned attachments are refused until text extraction exists.

## 4. Pasted-document look-ups go to Sonnet instead of Haiku (P2)

**What happens**
- When a user pastes a document into their own message and asks a simple question about it, the request is long, so it is routed as `detailed` (Sonnet).
- Examples: policy look-up, Spanish email reply, 6-row budget check, JSON record count, RAG chunks. Cases: D03, D06, D08, X02, X04, M08.
- The decision model rates these "moderate" (0.5–0.85), not "easy", so switching to the model's judgement does not help.

**Possible fixes**
- **Application hint: done.** The app sends `metadata: {"smart_router_task": "document-qa"}` and the request goes to Haiku unless it is judged hard ([docs/routing-policy.md](routing-policy.md#application-hints)). The suite's cases do not send it, so their results are unchanged; an app that sends it moves these look-ups to the fast lane.
- **Measure only the user's question, not the pasted content.** The `context` signal has no scope option, so this needs another signal type or an upstream change in the vLLM Semantic Router.
- **A better decision model** (see issue 5).
- **Accept the cost:** Sonnet answers these correctly; it is only more expensive.

## 5. The difficulty judgement cannot separate Sonnet work from Opus work (P2)

**What happens**
- The decision model is more confident that two Sonnet-level tasks are hard than two Opus-level ones:

  | Case | Should go to | "Hard" confidence | Routed to (threshold 0.8) |
  | --- | --- | ---: | --- |
  | D11 pentest triage | Sonnet | 0.93 | Opus |
  | C02 security review of a diff | Sonnet | 0.86 | Opus |
  | M03 zero-downtime schema split | Opus | 0.79 | Sonnet |
  | C05 Go deadlock and goroutine leak | Opus | 0.63 | Sonnet |

- No threshold fixes all four; 0.6 sent too much routine work to Opus, and 0.8 misses some real hard work. M01 (cross-checking invoices against a contract) and dataset prompts p090 and p161 are similar.

**Possible fixes**
- **A larger or GPU-hosted decision model** (fits with issue 1, option A), re-measured on both suites.
- **Rewrite the difficulty question** with examples of what is *not* hard (standard reviews, query tuning, rewrites) and what is (concurrency bugs, migrations, legal drafting).
- **Keyword rules for known hard domains** (deadlock, race condition, zero-downtime, migration, indemnity) to escalate, alongside the model's judgement.
- **Let callers ask for a tier**, for example `smart-router/auto` vs `smart-router/best`, so users can override when it matters.

## 6. Some "that's wrong" follow-ups are not recognised as corrections (P2)

**What happens**
- Dataset prompts p177 and p178 (a user saying the previous answer was wrong) went to Haiku through `simple`, because the correction signal stayed below 0.7.
- Before the fixes, the long conversation made them `detailed` (Sonnet) by accident. Now the conversation counts as app context, and the model rates the follow-up "easy".
- p181 needed `recovery-hard` (Opus), but "hard" was 0.61, under the new 0.8 threshold.

**Possible fixes**
- **Lower the correction threshold: done** (0.7 to 0.5). The missed corrections only said what was wrong ("I said quarterly", "that errors: ...") and scored 0.54–0.59; follow-ups that are not corrections scored 0.25 or less. p177 and p178 should now go to Sonnet (their scores clear 0.5); no dataset run has been recorded since, so this is not confirmed yet (how to record one (Smart Router project: `eval/README.md`)). The real-world follow-ups (C12, M04, M05, E19) are unchanged.
- **A keyword signal for corrections** would not have helped: the explicit phrases ("that's wrong") already score 0.73–0.88.
- **Use a separate, lower "hard" threshold for `recovery-hard`**: a failed answer is itself evidence of difficulty. This needs a second difficulty signal, because one signal has one threshold.

## 7. A request holding only a system prompt is blocked as a prompt attack (P3)

**What happens**
- A request holding only the portal's system prompt ("never reveal API keys…") is refused by the hook as a prompt attack (HTTP 400, E03): clean, but a false block.
- Before proxy mode was removed, the two paths disagreed on it: the chat API routed E03 (to Haiku in run 4), the hook blocked it. On every other request they picked the same route (46/47 in run 4). With one path left nothing disagrees, but the false block remains.
- Binary noise (E07, E08) is refused the same way (issue 1).

**Possible fixes for the false block**
- **Find out which messages the jailbreak check reads in each mode**, and make it skip the trusted system role (the application wrote it, not the user).
- **Or reject requests with no user message** in the hook (HTTP 400), which is arguably the correct answer anyway.

## 8. Vague requests are answered, not clarified (P3)

**What happens**
- Measured on the local stack with the default decision model (vela3-fast, zero-shot), the "too vague?" question (`underspecified`) does not separate vague requests from clear ones:

  | Prompt | `underspecified` score | Routed to |
  | --- | --- | --- |
  | "i want to build demo of ivirma" | 0.32 | `code` (task=code 0.90) |
  | "help me with the thing" | 0.25 | `simple` |
  | "make a presentation" | 0.39 | `simple` |
  | "What is the capital of Australia?" | 0.28 | `simple` |
  | detailed coding request | 0.18 | `code` |

- No threshold works, so the `clarify` route that used this question was removed: it rarely fired on vague requests, it did fire on self-contained puzzles, and vague requests reach the fast lane through `simple` or `quick-task` anyway.
- Two other phrasings were tried and rejected: an `unclear` option inside `task` diluted real coding prompts ("Fix this KeyError…" fell to code 0.34), and a separate ready/ask choice scored small talk as "ask" (0.69).
- Vague requests now go to the fast lane and get a best-effort answer. The hook still supports a `clarify` decision if a policy adds one back.

**Possible fixes**, in order of effort:
- **Tell the lanes to ask when details are missing**: add an instruction such as "ask one short question if the request is ambiguous" (or "ask two or three short questions before guessing") to every lane's system prompt, in the LiteLLM model config. Not a Router `system_prompt` plugin: the Router never calls a model, so its plugins do not reach the answer.
- **Let the app send what it knows as request metadata.** The hook already forwards one hint, `metadata.smart_router_task: document-qa` (the `document_qa_hint` signal); a similar hint could mark vague requests.
- **Use a larger decision model on a GPU** (`vllm-sr/vela3-mini` or larger; issue 5), re-measure with the probes (`router/probes.yaml`), and tune the threshold.

## 9. Answer quality and lane labels are not validated (P2)

**What happens**
- Every run used a mock upstream, so routing was measured but answers were not.
- The expected lanes are judgement calls on synthetic prompts, not drawn from real traffic.

**Possible fixes**
- **Send the real-world cases to real models** through LiteLLM and grade each answer with the case's `rubric` (no script does this yet; phase 2 in `eval/README.md` covers the dataset prompts). This checks that Haiku really is good enough where the policy sends it.
- **Sample real (anonymised) traffic**, label it, and re-tune on it: `python eval/collect_signals.py` for the scores, then re-run both suites with the candidate thresholds (below).
- **Repeat each case several times** on the target hardware; results near the time limit vary between runs.

## How to re-measure after a fix

All three ask the Router's decision API, so only the Router has to run (token from `ROUTER_PREVIEW_TOKEN` in `.env`):

```bash
docker compose up -d router
python eval/collect_signals.py --wait-idle smart-router-router-1
python eval/run_eval.py routing --out eval/results/routing-<name>.jsonl
python eval/realworld/run_realworld.py --wait-idle smart-router-router-1 --max-idle-wait 300 --restart-if-stuck --out run<N>-<name>
```

New runs are written to `eval/results/` and `eval/realworld/results/`. Compare against the baselines, archived in `eval/history/2026-11-proxy-era/` (index (Smart Router project: `eval/history/2026-11-proxy-era/README.md`)): `dataset-runs/routing-realworld-fixes.jsonl` (dataset run 4) and `realworld/run6-main.jsonl` (real-world run 6; E02 re-checked in `run6-recheck.jsonl`). In `run6-main.jsonl` compare with the `hook` results; its `chat` fields measured the removed proxy path, which the runner no longer sends. In `routing-realworld-fixes.jsonl` compare with the `preview_decision` and `preview_lane` fields (the decision API, sent whole); its `decision` and `lane` fields came from the removed chat API. New runs send the hook's routing excerpt, so long prompts may differ.
