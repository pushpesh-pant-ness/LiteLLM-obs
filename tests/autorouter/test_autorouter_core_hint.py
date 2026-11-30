"""gateway/hooks/autorouter/smart_router.py: the application's routing hint.

A client may send `metadata.smart_router_task` ("document-qa"); the hook
forwards that one key and value to the decision API and nothing else from
LiteLLM's request metadata.
"""

from __future__ import annotations

import asyncio
import json

from test_autorouter_core import FakeHook, hook, settings

QUESTION = [{"role": "user", "content": "What is the hotel cap in Paris?"}]


def sent(payload: bytes) -> dict:
    return json.loads(payload)


def test_known_hint_is_forwarded_alone():
    data = {"model": "smart-router/auto", "messages": QUESTION,
            "metadata": {"smart_router_task": "document-qa", "user_api_key": "sk-secret", "tags": ["team-a"]}}
    body = sent(hook.encode_preview(data, settings()))
    assert body["metadata"] == {"smart_router_task": "document-qa"}
    assert "sk-secret" not in json.dumps(body) and "team-a" not in json.dumps(body)


def test_hint_in_litellm_metadata_too():
    data = {"model": "smart-router/auto", "messages": QUESTION, "litellm_metadata": {"smart_router_task": " document-qa "}}
    assert sent(hook.encode_preview(data, settings()))["metadata"] == {"smart_router_task": "document-qa"}


def test_unknown_or_odd_hints_are_not_forwarded():
    for md in ({"smart_router_task": "make-it-opus"}, {"smart_router_task": 1}, {"other": "document-qa"}, "x", None):
        data = {"model": "smart-router/auto", "messages": QUESTION, "metadata": md}
        assert "metadata" not in sent(hook.encode_preview(data, settings()))


def test_no_metadata_means_no_metadata_sent():
    assert "metadata" not in sent(hook.encode_preview({"model": "smart-router/auto", "messages": QUESTION}, settings()))


def test_hint_is_recorded():
    h = FakeHook(("document-qa", "claude-haiku", None))
    data = {"model": "smart-router/auto", "messages": QUESTION, "metadata": {"smart_router_task": "document-qa"}}
    out = asyncio.run(h.async_pre_call_hook(None, None, data, "acompletion"))
    assert out["model"] == "team-haiku"
    assert out["metadata"]["smart_router"]["hint"] == "document-qa"
    assert sent(h.calls[0])["metadata"] == {"smart_router_task": "document-qa"}
