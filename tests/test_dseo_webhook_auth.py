"""F4: DataforSEO postbacks must carry the shared secret.

The webhook writes market.referencePrice, which prices customers' cover. Before, anyone who
could reach it could post a fake result and change prices.
"""
import asyncio
import json
from unittest.mock import MagicMock

import pytest
from starlette.requests import Request

from routers.enrich import dseo_webhook
from utils import dseo_auth


def _request(query: str, body: dict) -> Request:
    raw = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/dseo/webhook",
             "query_string": query.encode(), "headers": [(b"content-type", b"application/json")]}
    return Request(scope, receive)


FAKE_RESULT = {"tasks": [{"data": {"function": "products", "tag": "681aa2f1c4b21d0f8c9e0044",
                                   "postback_url": "https://api.example/dseo/webhook?id=1&key=s3cret"},
                          "result": []}]}


@pytest.fixture
def stored(monkeypatch):
    results = MagicMock()
    monkeypatch.setattr(dseo_webhook, "dseo_results_collection", results)
    handled = []
    monkeypatch.setattr(dseo_webhook, "_process_task", lambda t: handled.append(t) or {"status": "no_results"})
    return results, handled


def _call(query):
    from fastapi import BackgroundTasks
    return asyncio.run(dseo_webhook.dseo_webhook(_request(query, FAKE_RESULT), BackgroundTasks()))


@pytest.mark.parametrize("query", ["id=1", "id=1&key=wrong", "id=1&key="])
def test_a_postback_without_the_secret_is_refused_and_nothing_is_written(monkeypatch, stored, query):
    monkeypatch.setenv("DSEO_WEBHOOK_SECRET", "s3cret")
    results, handled = stored
    assert _call(query).status_code == 401
    results.insert_one.assert_not_called()
    assert handled == []


def test_with_no_secret_configured_every_postback_is_refused(monkeypatch, stored):
    monkeypatch.delenv("DSEO_WEBHOOK_SECRET", raising=False)
    assert _call("id=1&key=anything").status_code == 401


def test_an_authentic_postback_is_processed_and_stored_without_the_secret(monkeypatch, stored):
    monkeypatch.setenv("DSEO_WEBHOOK_SECRET", "s3cret")
    results, handled = stored
    assert _call("id=1&key=s3cret").status_code == 200
    assert len(handled) == 1
    saved = json.dumps(results.insert_one.call_args[0][0]["payload"])
    assert "s3cret" not in saved


def test_submissions_need_a_secret_and_carry_it(monkeypatch):
    monkeypatch.delenv("DSEO_WEBHOOK_SECRET", raising=False)
    with pytest.raises(ValueError):
        dseo_auth.postback_url("https://api.example")
    monkeypatch.setenv("DSEO_WEBHOOK_SECRET", "s3cret")
    assert dseo_auth.postback_url("https://api.example/") == \
        "https://api.example/dseo/webhook?id=$id&key=s3cret"
