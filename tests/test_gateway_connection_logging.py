"""Gateway login logs must omit raw user IDs and futures account numbers.

Synthetic placeholders only — never paste real broker-issued IDs.
"""

from __future__ import annotations

import logging

from src.config.settings import AccountConfig, AppConfig, CredentialConfig
from src.gateway.connection import ConnectionManager
from src.gateway.event_bus import EventBus

FAKE_USER = "A123456789"
FAKE_LAST4 = "6789"
FAKE_FULL_ACCOUNT = "F999988887777"
FAKE_BRANCH = "F999"
FAKE_ACCOUNT = "88887777"


class _FakeAcct:
    FullAccount = FAKE_FULL_ACCOUNT
    Branch = FAKE_BRANCH
    Account = FAKE_ACCOUNT


class _FakeLoginResult:
    Code = 0
    TFAccounts = [_FakeAcct()]


class _FakeSK:
    def Login(self, user_id, password, authority_flag):
        return _FakeLoginResult()

    def GetMessage(self, code):
        return "ok"


def test_login_and_connection_logs_omit_ids_and_accounts(monkeypatch, caplog):
    monkeypatch.setenv("CAPITAL_API_PASSWORD", "synthetic-login-password")
    monkeypatch.setattr(
        "src.gateway.connection._get_sk", lambda: _FakeSK())

    cfg = AppConfig(
        credentials=CredentialConfig(user_id=FAKE_USER, authority_flag=2),
        account=AccountConfig(),
    )
    mgr = ConnectionManager(cfg, EventBus())

    with caplog.at_level(logging.INFO, logger="src.gateway.connection"):
        mgr.login()
        mgr._on_connection(FAKE_USER, 0)

    records = [
        r.getMessage()
        for r in caplog.records
        if r.name == "src.gateway.connection"
    ]
    joined = "\n".join(records)
    assert any("Logging in (authority_flag=" in m for m in records)
    assert any("Login successful. TF accounts:" in m for m in records)
    assert any("Auto-selected futures account." in m for m in records)
    assert any("Connection event: status=" in m for m in records)

    for leak in (FAKE_USER, FAKE_LAST4, FAKE_FULL_ACCOUNT, FAKE_BRANCH, FAKE_ACCOUNT):
        assert leak not in joined, f"{leak!r} leaked in gateway logs: {joined}"
