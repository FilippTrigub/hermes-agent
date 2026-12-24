"""/frank/chat accepts only a signed-in user's key, ``web:<positive integer>``.

The key becomes Hermes's X-Hermes-Session-Key: it names whose chat this is, whose sessions
session_search may read, and which user frank-ingest attributes a campaign tool call to.
"""
import pytest
from fastapi.testclient import TestClient

SECRET = "s" * 64


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FRANK_PROVISION_SECRET", SECRET)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from frank_control.app import app
    return TestClient(app)


def _chat(client, key):
    return client.post("/frank/chat", headers={"Authorization": f"Bearer {SECRET}"}, json={
        "campaign_slug": "camp-a", "role": "volunteer", "session_key": key,
        "body": {"messages": [{"role": "user", "content": "hi"}]}})


@pytest.mark.parametrize("key", ["", "web:", "web:0", "web:-1", "web:007", "cli:7", "web:7 ", " web:7",
                                 "web:7\n", "web:abc", "web:1" + "0" * 19, "WEB:7", "web:7/x"])
def test_a_key_that_is_not_web_and_a_positive_integer_is_refused(client, key):
    response = _chat(client, key)
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "invalid session_key"}


@pytest.mark.parametrize("key", ["web:1", "web:987654", "web:9" * 1])
def test_a_valid_key_passes_to_the_profile_lookup(client, key):
    assert _chat(client, key).status_code == 404  # no such profile here; the key itself was accepted
