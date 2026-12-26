"""FRANK_PROVISION_SECRET_PREVIOUS: a second accepted bearer while the first is being replaced."""
import hmac
import logging

import pytest
from fastapi.testclient import TestClient

CURRENT, PREVIOUS = "c" * 64, "p" * 64
CALLS = [("GET", "/frank/capacity", None),
         ("POST", "/frank/provision", {"campaign_id": "camp-a", "campaign_slug": "bad slug!",
                                       "mcp_url": "https://app.example.invalid/api/mcp", "mcp_api_key": "k"}),
         ("POST", "/frank/chat", {"campaign_slug": "camp-a", "role": "admin", "session_key": "web:1", "body": {}})]
PASSED = {"/frank/capacity": 200, "/frank/provision": 400, "/frank/chat": 404}  # what follows the check


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", CURRENT)
    monkeypatch.delenv("FRANK_PROVISION_SECRET_PREVIOUS", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from frank_control import app as app_mod
    from frank_control import capacity
    monkeypatch.setattr(capacity, "mem_available_bytes", lambda: 1)
    return TestClient(app_mod.app)


def _statuses(client, token):
    return {path: client.request(method, path, json=body, headers={"Authorization": f"Bearer {token}"}).status_code
            for method, path, body in CALLS}


REFUSED = dict.fromkeys(PASSED, 401)


def test_both_secrets_are_accepted_on_every_route(client, monkeypatch):
    monkeypatch.setenv("FRANK_PROVISION_SECRET_PREVIOUS", PREVIOUS)
    assert _statuses(client, CURRENT) == PASSED
    assert _statuses(client, PREVIOUS) == PASSED
    assert _statuses(client, "x" * 64) == REFUSED


def test_a_removed_previous_secret_is_refused(client):
    assert _statuses(client, PREVIOUS) == REFUSED
    assert _statuses(client, CURRENT) == PASSED


@pytest.mark.parametrize("value", ["", "   ", "short", "p" * 42, " " + "p" * 42 + " "])
def test_an_unusable_previous_secret_grants_nothing_and_leaves_the_current_one_working(client, monkeypatch, value):
    monkeypatch.setenv("FRANK_PROVISION_SECRET_PREVIOUS", value)
    for token in (value, value.strip()):
        assert _statuses(client, token) == REFUSED
    assert _statuses(client, CURRENT) == PASSED


@pytest.mark.parametrize("value", ["", "short"])
def test_a_previous_secret_does_not_replace_an_unusable_current_one(client, monkeypatch, value):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", value)
    monkeypatch.setenv("FRANK_PROVISION_SECRET_PREVIOUS", PREVIOUS)
    assert _statuses(client, PREVIOUS) == dict.fromkeys(PASSED, 503)


def test_every_secret_is_compared_even_after_a_match(client, monkeypatch):
    monkeypatch.setenv("FRANK_PROVISION_SECRET_PREVIOUS", PREVIOUS)
    from frank_control import app as app_mod
    compared = []

    class Spy:
        @staticmethod
        def compare_digest(a, b):
            compared.append(b)
            return hmac.compare_digest(a, b)
    monkeypatch.setattr(app_mod, "hmac", Spy)
    client.get("/frank/capacity", headers={"Authorization": f"Bearer {CURRENT}"})
    assert compared == [CURRENT.encode(), PREVIOUS.encode()]


@pytest.mark.parametrize("value, level, words", [
    (PREVIOUS, logging.INFO, "also accepted"), ("too-short-value", logging.WARNING, "ignored"), (None, None, None)])
def test_the_start_log_says_whether_a_previous_secret_counts_and_never_shows_it(
        client, monkeypatch, caplog, value, level, words):
    if value is not None:
        monkeypatch.setenv("FRANK_PROVISION_SECRET_PREVIOUS", value)
    caplog.set_level(logging.INFO, logger="frank_control")
    with client:
        pass
    lines = [r for r in caplog.records if "FRANK_PROVISION_SECRET_PREVIOUS" in r.getMessage()]
    assert [r.levelno for r in lines] == ([level] if level else [])
    assert all(words in r.getMessage() for r in lines)
    assert CURRENT not in caplog.text and (value is None or value not in caplog.text)
