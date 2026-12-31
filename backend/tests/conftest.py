from __future__ import annotations

import pytest



@pytest.fixture(autouse=True)
def block_client_secret_requests(monkeypatch: pytest.MonkeyPatch):
    """Keep the refresh job from contacting Microsoft unless a test provides its own responses."""

    def offline(request):
        raise client_secret_expiry.LookupFailure("unavailable")

    from app.services import client_secret_expiry

    monkeypatch.setattr(client_secret_expiry, "_request_json", offline)
