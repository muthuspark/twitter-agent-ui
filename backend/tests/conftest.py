import hashlib
import hmac

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def owner_client(monkeypatch, tmp_path):
    from app import main

    proxy_secret = "test-proxy-secret"
    owner_password = "test-owner-password"
    client_address = "127.0.0.1"
    monkeypatch.setenv("TWITTER_AGENT_PROXY_SECRET", proxy_secret)
    monkeypatch.setenv("TWITTER_AGENT_OWNER_PASSWORD", owner_password)
    monkeypatch.setenv("TWITTER_AUTH_FILE", str(tmp_path / "twitter-auth.json"))
    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)
    monkeypatch.setattr(main, "get_twitter_account_id", lambda **kwargs: "test-account-id")
    monkeypatch.setattr(main, "get_twitter_account_identity", lambda **kwargs: ("test-account-id", None))
    monkeypatch.setattr(main, "OWNER_SESSION_SECRET", None)
    monkeypatch.setattr(main, "VERIFIED_ACCOUNT_BINDINGS", {})
    client = TestClient(main.app, client=(client_address, 50000))
    client.headers.update({
        "Origin": main.LOCAL_APP_ORIGINS[0],
        "x-twitter-agent-client-address": client_address,
        "x-twitter-agent-proxy-auth": hmac.new(
            proxy_secret.encode(), client_address.encode(), hashlib.sha256
        ).hexdigest(),
        "Sec-Fetch-Site": "same-origin",
    })
    response = client.post(
        "/api/settings/twitter-auth/session",
        json={"password": owner_password},
    )
    response.raise_for_status()
    return client
