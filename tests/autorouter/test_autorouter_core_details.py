"""gateway/hooks/autorouter/smart_router.py: why a request was routed.

The hook records the policy version and the deciding signals (names and
numbers) in LiteLLM's metadata, tags, logs and response headers, and never the
prompt: the decision API echoes it back as `original_text`.
"""

from __future__ import annotations

import asyncio
import json

from test_autorouter_core import GOOD_ENV, FakeHook, FakeResponse, HTTPHook, chat, hook, rejected

SECRET = "TOP-SECRET-PROMPT"

# A real decision API answer (trimmed), for "Write a Python function that reverses a linked list."
ROUTER_ANSWER = {
    "config_hash": "eb8eeb1151314bebe599bea087506d4e4bb9d16104b0c802754556d08c4de37a",
    "original_text": SECRET,
    "routing_decision": "quick-task",
    "selected_model": "claude-haiku",
    "decision_result": {"decision_name": "quick-task", "matched_signals": {"systemone": ["task:code"]}},
    "decision_ranking": {"winner": "quick-task", "runner_up": "code", "reason": "priority 600 > 500"},
    "signal_confidences": {
        "jailbreak:prompt_attack": 1.128e-05,
        "jailbreak:prompt_attack:benign": 0.99998,
        "systemone:correction": 0.1793,
        "systemone:difficulty": 0.6218,
        "systemone:difficulty:easy": 0.1228,
        "systemone:difficulty:hard": 0.2554,
        "systemone:difficulty:moderate": 0.6218,
        "systemone:task": 0.9900,
        "systemone:task:code": 0.9900,
        "systemone:task:facts": 0.0047,
    },
}


def route(h, data):
    return asyncio.run(h.async_pre_call_hook(None, None, data, "acompletion"))


def test_details_from_a_real_answer():
    assert hook.decision_details(ROUTER_ANSWER) == {
        "policy": "eb8eeb115131",
        "task": ["code", 0.99],
        "difficulty": ["moderate", 0.62],
        "prompt_attack": 0.0,
        "correction": 0.18,
        "runner_up": "code",
    }


def test_details_never_contain_request_text():
    hostile = {
        **ROUTER_ANSWER,
        "config_hash": SECRET,  # not a hash
        "signal_confidences": {
            f"systemone:task:{SECRET} and more words": 0.99,  # not a label name
            "systemone:task:code": 0.5,
            "systemone:difficulty:hard": float("nan"),
            "systemone:difficulty:easy": True,
            "jailbreak:prompt_attack": "high",
        },
        "decision_ranking": {"runner_up": f"{SECRET} with spaces"},
        "signal_errors": {"systemone:task": "systemone_timeout", f"{SECRET} x": "y"},
    }
    details = hook.decision_details(hostile)
    assert SECRET not in json.dumps(details)
    assert details == {"task": ["code", 0.5], "signal_errors": ["systemone:task"]}


def test_details_of_odd_answers_are_empty_not_errors():
    for body in ({}, {"signal_confidences": None, "decision_ranking": "x", "signal_errors": []}):
        assert hook.decision_details(body) == {}
    assert hook.details_for_log({}) == "" and hook.details_for_log(None) == ""


def test_signal_errors_are_reported_by_name():
    body = {"signal_errors": {"systemone:task": "systemone_timeout", "jailbreak:prompt_attack": "systemone_timeout"}}
    assert hook.decision_details(body) == {"signal_errors": ["jailbreak:prompt_attack", "systemone:task"],
                                           "attack_check_error": "systemone_timeout"}


def test_routed_request_records_why(caplog):
    h = HTTPHook(FakeResponse(200, ROUTER_ANSWER))
    with caplog.at_level("INFO"):
        out = route(h, chat(SECRET))
    info = out["metadata"]["smart_router"]
    assert info["policy"] == "eb8eeb115131" and info["task"] == ["code", 0.99] and info["runner_up"] == "code"
    assert "smart-router:policy:eb8eeb115131" in out["metadata"]["tags"]
    headers = asyncio.run(h.async_post_call_response_headers_hook(out, None, None))
    assert headers["x-smart-router-policy"] == "eb8eeb115131"
    assert "policy=eb8eeb115131 task=code:0.99 difficulty=moderate:0.62" in caplog.text
    assert SECRET not in json.dumps(info) and SECRET not in " ".join(out["metadata"]["tags"])
    assert SECRET not in caplog.text and "token-123" not in caplog.text


def test_blocked_request_logs_its_attack_score(caplog):
    answer = {**ROUTER_ANSWER, "routing_decision": "block-prompt-attack",
              "signal_confidences": {"jailbreak:prompt_attack": 0.97}}
    with caplog.at_level("INFO"):
        err = rejected(HTTPHook(FakeResponse(200, answer)), chat(SECRET))
    assert err.status_code == 400
    assert "action=rejected" in caplog.text and "prompt_attack=0.97" in caplog.text and "policy=eb8eeb115131" in caplog.text
    assert SECRET not in caplog.text


def test_long_context_rule_keeps_the_routers_own_route():
    h = FakeHook(("simple", "claude-haiku", None))
    out = route(h, chat("The cat sat on the mat. " * 12_000))
    info = out["metadata"]["smart_router"]
    assert info["decision"] == "long-context" and info["router_decision"] == "simple"


def test_fallback_has_no_details_and_no_policy_tag():
    h = HTTPHook(FakeResponse(503), env={**GOOD_ENV, "SMART_ROUTER_FAIL_MODE": "open"})
    out = route(h, chat("hi"))
    info = out["metadata"]["smart_router"]
    assert info["decision"] == "fallback" and "policy" not in info
    assert not [t for t in out["metadata"]["tags"] if t.startswith("smart-router:policy:")]
    assert "x-smart-router-policy" not in asyncio.run(h.async_post_call_response_headers_hook(out, None, None))
