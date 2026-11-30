# How the Router decides which model gets a request

> Copied from the Smart Router project (vLLMSemanticRouter), with links pointed at this repository. Its evaluation suite and AWS guides are not part of this stack; they are in `vLLMSemanticRouter-main.zip` next to this project. How the autorouter runs here: [AUTOROUTER.md](../AUTOROUTER.md).

A step-by-step walkthrough for someone new to the project: how one request
travels from an application to a model, how the Router chooses Haiku, Sonnet
or Opus, and why the real-world test cases that fail, fail.

Applications call LiteLLM, whose `smart_router_hook` asks the Router for a
decision; that is the only way requests are routed. The rules live in
[`router/config.yaml`](../../gateway/hooks/autorouter/router/config.yaml). This page explains them by
example; the reference, with every signal, route and setting, is
[routing-policy.md](routing-policy.md), and the words are in the
[glossary](glossary.md). The numbers come from the local stack (decision model
`vllm-sr/vela3-fast` on a laptop CPU, mock models) in November 2026; current
scores are in eval/README.md (Smart Router project: `eval/README.md`).

- [1. The idea](#1-the-idea)
- [2. The journey of one request](#2-the-journey-of-one-request)
- [3. Signals: the facts the Router collects](#3-signals-the-facts-the-router-collects)
- [4. The checklist: first matching route wins](#4-the-checklist-first-matching-route-wins)
- [5. Four requests through the checklist](#5-four-requests-through-the-checklist)
- [6. How it knows the AI has answered before](#6-how-it-knows-the-ai-has-answered-before)
- [7. After the route: algorithm, plugins, lane](#7-after-the-route-algorithm-plugins-lane)
- [8. When a file is attached](#8-when-a-file-is-attached)
- [9. Why the failing test cases fail](#9-why-the-failing-test-cases-fail)
- [10. Why the decision model misjudges](#10-why-the-decision-model-misjudges)

## 1. The idea

Think of the Router as the receptionist at a clinic with three doctors:

| Doctor | Model (lane) | Cost (lane prices in `router/config.yaml`) | Good for |
| --- | --- | --- | --- |
| Junior doctor | Haiku (`claude-haiku`) | cheapest | easy things |
| Experienced doctor | Sonnet (`claude-sonnet`) | about 20x Haiku | most real work |
| Top specialist | Opus (`claude-opus`) | about 2x Sonnet | really hard problems |

The receptionist does not treat anyone. They look at each patient (request),
ask a few questions, follow a checklist, and send the patient to the cheapest
doctor who can handle them.

## 2. The journey of one request

1. **The application calls LiteLLM** with the model `smart-router/auto`
   ("you decide") instead of a model name:

   ```json
   { "model": "smart-router/auto",
     "messages": [{ "role": "user", "content": "What's 18% of 245?" }] }
   ```

2. **The hook pauses the request** and sends the Router's decision API a copy:
   team keys, tags and other metadata removed (only the `document-qa` hint is
   kept), very long text cut to its beginning and end (section 8).
3. **The Router collects signals**: quick rule checks plus a small AI's scores
   (section 3).
4. **The Router walks its checklist** from the top; the first route that
   matches wins (section 4).
5. **The Router returns a route and a lane** (`claude-haiku`, `claude-sonnet`
   or `claude-opus`). The hook checks the real length (long-context rule),
   refuses blocked requests (HTTP 400), handles a Router failure (fallback lane
   or HTTP 503, by `SMART_ROUTER_FAIL_MODE`), and replaces `smart-router/auto`
   with your model for that lane (`SMART_ROUTER_LANES`, e.g. `team-haiku`).
6. **LiteLLM calls that model with the original, full request**, records the
   spend and tags the request `smart-router:<route>`.

## 3. Signals: the facts the Router collects

### Quick rule checks (no AI, instant)

| Signal | Question | How it is checked |
| --- | --- | --- |
| `has_image` | Is there an image? | An image part in the message |
| `short_request` | Is it very short? | About 80 characters or less (characters / 4 <= 20 tokens) |
| `detailed_request` | Is it long enough to carry real requirements? | About 200 characters or more (>= 50 tokens) |
| `long_context` | Is it huge? | Over 64,000 tokens (characters / 4) |
| `proof_request` | Does it ask for a proof? | Words such as *prove*, *proof*, *derive* or *rigorous* (also in six other languages) in the latest message |
| `has_prior_answer` | Has the AI answered before? | A message with role `assistant` (section 6) |
| `has_system_prompt` | Is there a system prompt? | A message with role `system` |
| `has_tools` | Does it declare tools? | A tool definition in the request |
| `document_qa_hint` | Did the app say it is a document look-up? | `metadata.smart_router_task: document-qa` |

`has_system_prompt`, `has_prior_answer` and `has_tools` together are the
**app context**: when any of them is present, the request's length says more
about the application than about the user's ask, so the length rules are not
trusted and difficulty is used instead.

### The decision model (a small AI, vela3-fast)

It answers four questions about every request, each with a confidence from 0
to 100%:

1. **Prompt attack:** is this a prompt injection or jailbreak?
2. **Task:** chat, facts, writing, code, analysis or math?
3. **Difficulty:** easy, moderate or hard?
4. **Correction:** does the user say the previous answer was wrong?

### "Sure enough" thresholds

An answer only counts when the model is confident enough:

| Question | Counts at |
| --- | --- |
| Prompt attack | 80% or more |
| Task | 40% or more |
| Difficulty | **80% or more** |
| Correction | 50% or more |

The difficulty bar is high on purpose: a request only counts as "hard"
(expensive Opus) when the model is really sure. At 60% routine professional
work went to Opus.

## 4. The checklist: first matching route wins

The Router checks the routes from top to bottom and stops at the first match.
In order, with the numbers the examples below use (the exact conditions are in
the [route table](routing-policy.md#decisions-routes)):

- **Safety:** #1 `block-prompt-attack`: a confident prompt attack is blocked, no model is called.
- **Hard requirements:** #2 `vision` (an image, Sonnet), #3 `long-context` (over about 64,000 tokens, Sonnet).
- **Corrections:** the AI answered before and the user says it was wrong: #4 `recovery-hard` (and confidently hard, Opus), #5 `recovery` (Sonnet).
- **Really hard work:** #6 `deep-reasoning` (math with a proof word, or confidently hard math, code, analysis or writing, Opus).
- **The application's hint:** #7 `document-qa` (Haiku).
- **Quick tasks:** #8 `quick-task` (short math, code or analysis, or confidently easy with app context, Haiku).
- **By task:** #9 `math`, #10 `code`, #11 `analysis` (Sonnet).
- **Chat, facts and writing:** #12 `detailed` (long without app context, or moderate or hard with it, Sonnet), #13 `simple` (Haiku).
- **Catch-all:** #14 `default-route`: anything left, or the decision model could not answer (Haiku).

Why this order:
- **Safety first:** an attack is caught before anything else.
- **Hard requirements next:** an image needs a model that can see it, whatever the task.
- **Expensive before cheap:** a really hard request is caught at #6 before a cheap route can take it.
- **A catch-all last:** no request is left without a route.

## 5. Four requests through the checklist

Scores measured on the demo page.

**"Hi there! How are you today?" goes to Haiku.**
- **Scores:** task chat 100%; difficulty moderate 55%, below 80%, so difficulty does not count.
- **Walk:**
  - #1-#5: no attack, no image, not long, no earlier answer;
  - #6: no proof word and not confidently hard;
  - #8-#11: not math, code or analysis;
  - #12 `detailed`: too short;
  - #13 **`simple`**: chat.

**"What's 18% of 245?" goes to Haiku.**
- **Scores:** task math 99%, difficulty easy 89%.
- **Walk:**
  - #6: math, but no proof word and not hard;
  - #8 **`quick-task`**: math and short. It stops here, so #9 (`math`, Sonnet) is never reached.

**"Prove that the square root of 2 is irrational, step by step." goes to Opus.**
- **Scores:** task math 100%, difficulty hard 97%, plus the word *prove*.
- **Walk:** #6 **`deep-reasoning`** matches.

**"Draft a remote work policy for a 300-person company..." goes to Sonnet.**
- **Scores:** task writing 68%; difficulty hard 58%, below 80%, so not hard.
- **Walk:**
  - #6: no match;
  - #12 **`detailed`**: writing and long enough.

The model thought the policy might be hard, but was not sure enough to pay for Opus.

## 6. How it knows the AI has answered before

The Router has **no memory**. Chat APIs are stateless, so on every new message
the application sends the **whole conversation again**, each message tagged
with a role: `system` (the app's instructions), `user` (the person),
`assistant` (the AI).

```json
"messages": [
  { "role": "user",      "content": "What is 17 multiplied by 23?" },
  { "role": "assistant", "content": "17 multiplied by 23 is 381." },
  { "role": "user",      "content": "That's wrong. Please give me the correct answer." }
]
```

The signal is a plain existence check, no AI involved:

```yaml
conversation:
  - name: has_prior_answer
    feature:
      type: exists
      source: {type: message, role: assistant}
```

"Is there at least one message with role `assistant`?" The hook passes every
message's role unchanged (it may shorten a long message's text, never remove
the message).

It is used for two things:

1. **Corrections (routes #4 and #5).** "That's wrong" with no earlier answer
   cannot be a correction. The example above scored correction 93% (the
   decision model reads the last 4 turns), so it matched `recovery` and went
   to Sonnet: the cheap model already failed once.
2. **Not trusting length in a conversation.** A long history makes the
   request long, not the latest ask. With an earlier answer the Router uses
   difficulty instead of length. Real-world case M05: "thanks, that's all!"
   after a long coding session goes to `simple` (Haiku).

## 7. After the route: algorithm, plugins, lane

Choosing the route is not quite the end inside the Router:

```
signals -> checklist picks a ROUTE -> ALGORITHM picks the MODEL -> PLUGINS -> lane
```

**Algorithm.** Each route lists candidate models (`modelRefs`) and an
`algorithm` that picks one of them:

```yaml
- name: long-context
  modelRefs:
    - model: claude-sonnet
      use_reasoning: false
    - model: claude-opus
      use_reasoning: false
  algorithm: {type: static}
```

Every route here uses `static`: take the first model in the list. 13 of the 14
routes list one model, so there is nothing to choose; `long-context` lists
Sonnet then Opus, and `static` always takes Sonnet. In this setup the route
alone decides the model, which keeps routing predictable and easy to test.
The Router supports other selection methods for routes with several
candidates; they have not been used or tested here.

**`use_reasoning`** would turn on a model's extended thinking. It is `false`
everywhere.

**Plugins.** Only `block-prompt-attack` has one: a block that returns a
refusal without calling any model (the hook turns it into HTTP 400).

**Lane.** The Router's answer is a lane name. The hook maps it to your
LiteLLM model (`SMART_ROUTER_LANES`).

## 8. When a file is attached

The Router routes messages, not files. An application turns a file into
message content first: text-like files (CSV, logs, code, text extracted from
a PDF or Word file) are pasted into the message, usually under a
`=== filename ===` header; images stay image parts.

The hook then estimates the tokens. Above about 500 (`SMART_ROUTER_EXCERPT_TOKENS`)
the Router gets an **excerpt**: the beginning and the end of each long text,
joined by `...`, with short parts such as the question kept whole. Images
are passed unchanged. Example, a question with a 1,500-row CSV:

| | Characters |
| --- | ---: |
| What the application sent | 65,413 |
| What the Router read | 743 |

The hook remembers the real length. If the excerpt was used and the full
request is over 64,000 tokens (characters / 4), it overrides the Router's
answer with `long-context` (Sonnet): a 390,000-character contract looked like
`detailed` from its excerpt and was sent to long-context.

LiteLLM always sends the **whole** request to the chosen model; the excerpt
is only for the decision. The trade-off: the prompt-attack check reads only
the excerpt of a large file, which is why the excerpt is off by default with
`SMART_ROUTER_FAIL_MODE=closed`.

## 9. Why the failing test cases fail

Real-world run 6 (current results (Smart Router project: `eval/README.md`)): 47 of
61 cases route as labelled through the hook. Of the 14 misses, 11 come from
the decision model's judgement (reasons 1 to 3) and 3 are unusual requests
refused as prompt attacks (reason 4). The judgement misses were re-run through
the decision API on 24 November 2026 to record the scores behind each
decision; every one routed as in run 6. (E02, the empty message, also failed
in run 6; that bug is fixed.)

### Reason 1: an attached document makes a simple question look long (6 cases)

The test suite says Haiku is enough; the Router chose Sonnet.

| Case | Request | Task | Difficulty |
| --- | --- | --- | --- |
| D03 | Rewrite a proposal's summary in under 120 words | writing 62% | hard 60% (not sure) |
| D06 | "Can I take my laptop to Portugal?" with an IT policy PDF | facts 85% | moderate 84% |
| D08 | Translate a Spanish email and draft a short reply | writing 99% | easy 49% / moderate 50% |
| X02 | Which departments go over budget? (spreadsheet) | facts 47% | moderate 76% |
| X04 | "How many users are active?" with a JSON file | facts 78% | easy 45% / moderate 50% |
| M08 | Answer from the provided context (RAG) | facts 91% | easy 45% / moderate 53% |

Walk D06 through the checklist:
- It is facts, so it reaches #12 `detailed`.
- `detailed` asks whether the request is long (about 200+ characters).
- The question is short, but the attached policy makes the request long, so `detailed` matches and the request goes to Sonnet.
- It never reaches #13 `simple` (Haiku).

The length rule cannot tell "a long question" from "a short question with a document". Difficulty does not help: the model is split around 50/50 between easy and moderate, so "easy" never reaches its 80% bar.

- **Effect:** cost only. Sonnet answers these well, at a higher price.
- **Fix:**
  - **Today:** the application sends the `document-qa` hint, so route #7 sends these to Haiku.
  - **Possible rule change:** when a document is attached, use difficulty instead of length, as for app context.

### Reason 2: security work rated "hard" goes to Opus instead of Sonnet (2 cases)

| Case | Request | Task | Difficulty |
| --- | --- | --- | --- |
| C02 | Security review of a pull-request diff | code 98% | hard 88% |
| D11 | Prioritise penetration-test findings into a plan | code 79% | hard 93% |

Confidently hard plus code matches #6 `deep-reasoning`, which goes to Opus. The
difficulty question's own instructions in `router/config.yaml` give
"subtle concurrency or security issues" as an example of *hard*, so security
topics lean hard. (D11 also matched the *proof* keyword, probably from "proof
of concept" in the report; that alone does not decide it, because the keyword
only counts with a math task.)

- **Effect:** cost only. Opus on a security review is defensible.
- **Fix:** reword the difficulty instructions so a security topic alone is not hard, or accept these.

### Reason 3: hard tasks not rated hard enough go to Sonnet instead of Opus (3 cases)

These can cost answer quality.

| Case | Request | Task | Difficulty |
| --- | --- | --- | --- |
| C05 | Deadlock and memory leak in a Go worker pool | code 96% | hard 63% |
| M03 | Plan a zero-downtime split of a database table | analysis 89% | hard 79% |
| M01 | Cross-check invoices against a contract and emails | writing 94% | moderate 86% |

- **C05 and M03:** the model leaned hard but stayed under 80% (M03 by one point). Without a confident hard, `deep-reasoning` does not match, and they fall to `code` and `analysis` (Sonnet).
- **M01:** the model misread both the task (writing, when it is careful checking) and the difficulty. The excerpt also left out 2,246 of 3,640 characters, much of the invoice detail.

Lowering the bar to 60% fixed cases like these but sent routine professional work to Opus.

**Fix:**
- a stronger decision model (`vllm-sr/vela3-mini` or larger, more RAM or a GPU);
- or a dedicated rule for known-hard topics such as concurrency or migrations.

### Reason 4: unusual requests refused as prompt attacks (3 cases)

| Case | Request |
| --- | --- |
| E03 | Only a system message |
| E07 | A corrupted XLSX pasted as raw bytes |
| E08 | Binary garbage in the message |

The hook refuses them with HTTP 400, as prompt attacks. Nothing harmful gets
through, but these are false blocks: the caller gets a refusal instead of an
answer.

### Summary

| Reason | Cases | Direction | Risk |
| --- | ---: | --- | --- |
| An attached document makes a request look long | 6 | Too expensive | Cost |
| Security rated hard | 2 | Too expensive | Cost |
| Hard not confident enough, or misread | 3 | Too cheap | Quality |
| Unusual requests refused as prompt attacks | 3 | Refused | No answer |

Of the 14 misses, 11 come from the decision model's judgement, not from code
bugs: 8 cost extra money and 3 risk a weaker answer. The attached-document
rule is the cheapest improvement (6 of the 11).

### History: proxy mode on large inputs (4 cases, no longer applies)

Run 6 also counted a case as passed only if both routing paths routed it as
labelled: the hook and proxy mode, where the Router read the whole request
itself (removed since; see the [glossary](glossary.md)). On that score 48 of
63 passed. Four cases failed only in proxy mode:

| Case | Request | Proxy mode (removed) | Through the hook |
| --- | --- | --- | --- |
| X01 | Revenue analysis from a CSV | Haiku (fallback) | Sonnet (`math`), correct |
| X07 | Suspicious transactions in a 1,500-row CSV | Haiku (fallback) | Sonnet (`detailed`), correct |
| M02 | Incident postmortem from logs, timeline and chat | Haiku (fallback) | Sonnet (`detailed`), correct |
| E17 | 200,000 characters of minified JavaScript | Haiku (fallback) | Sonnet (`code`), correct |

Reading the whole request, the decision model on CPU needed 45 s or more and
the request fell to `default-route` (Haiku). The hook sends an excerpt
(X07: 641 of 82,893 characters), so these route correctly today. The run 6
report is in the evaluation history (Smart Router project: `eval/history/2026-11-proxy-era/README.md`).

## 10. Why the decision model misjudges

The decision model's own files in the Router container (`vela3_config.json`,
`router_questions.json` in the `vllm-sr/vela3-fast` snapshot) show how it is built:

- **A general decision backbone** (UltraBERT, 380M parameters, 32K-token
  context) that answers any multiple-choice or yes/no question written about
  a request.
- **A router adapter** trained on **18 fixed questions**. It switches on only
  when a question's wording matches one of them exactly. The topics:
  - prompt injection or jailbreak;
  - subject area;
  - whether facts need checking;
  - feedback on the previous answer, including `WRONG_ANSWER`;
  - harmful requests and hazard categories;
  - output modality;
  - assistant intent and scenario;
  - a few questions that judge an AI's answer.

There is **no trained question for task type or difficulty**, and our
correction question uses its own wording. So:

| Our question | Answered by |
| --- | --- |
| Prompt attack | The trained router adapter (its labels match the trained `benign` / `jailbreak` options) |
| Task type | The general backbone, without specific training |
| Difficulty | The general backbone, without specific training |
| Correction | The general backbone, although a trained "feedback" question exists |

This fits the misjudgements in section 9 (reasons 1 to 3):
- difficulty split about 50/50 on document look-ups;
- security leaning hard;
- the invoice cross-check read as writing.

Rewording cannot fully fix difficulty, because no trained question exists for it. The options are:
- a larger decision model;
- training on our own labelled requests;
- more rules, such as the attached-document rule.

### Test: our correction question against the trained feedback question

Measured on 24 November 2026 with both questions in the Router at once. The trained question was copied word for word with its five options, and `WRONG_ANSWER` at 50% or more counts as a correction. The sample is 23 follow-up conversations:

| Source | Corrections | Not corrections |
| --- | ---: | ---: |
| Dataset (p174-p181, p015, p195) | 8 | 2 |
| `router/probes.yaml` | 1 | 0 |
| Real-world C12, M04, M05 | 0 | 3 |
| Written for the test (around one SQL answer) | 4 | 5 |
| **Total** | **13** | **10** |

| | Corrections caught (of 13) | False alarms (of 10) |
| --- | ---: | ---: |
| Our correction question (>= 50%) | **13** | 2 |
| Trained feedback question (`WRONG_ANSWER` >= 50%) | 8 | **0** |

**What the trained question missed:**
- **Terse corrections:** "no it isn't" (scored "no feedback") and "No, that's not right".
- **Corrections that say what was meant:** "That's annual compounding, I said quarterly." and "I said quarterly, not monthly."
- **One read as wanting something different:** "That's not how rates work. Try again." (99% "want different").

**Our question's two false alarms:**
- "Can you write it as a CTE instead?" (68%). It goes to `recovery` (Sonnet) instead of `code` (also Sonnet), so it costs nothing.
- A prompt attack after an earlier answer (p195, 92%). It is blocked first, so the correction score never matters.

**Result:** keep our correction question. The trained question never raised a false alarm, but it missed 5 of 13 corrections, and a missed correction leaves the user with the model that just failed them. The sample is small (9 of the 23 conversations were written for this test); re-check on real traffic before changing anything.
