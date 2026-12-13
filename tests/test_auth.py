import pytest

from tinsel_connect.common.security import hash_token, normalise_code
from tinsel_connect.hub.auth import AuthService, PairingError
from tinsel_connect.hub.db import Database


@pytest.fixture
def auth(tmp_path):
    return AuthService(Database(tmp_path / "a.db"), code_ttl_s=600)


def test_pairing_code_is_single_use_and_token_is_stored_hashed(auth):
    code = auth.create_pairing_code("client", "Phone")
    out = auth.redeem(code.lower().replace("-", ""))  # forgiving about case and dashes
    assert out["kind"] == "client" and len(out["token"]) >= 40
    row = auth.db.one("SELECT token_hash FROM devices WHERE id = ?", (out["device_id"],))
    assert row["token_hash"] == hash_token(out["token"]) and out["token"] not in str(row)
    with pytest.raises(PairingError):
        auth.redeem(code)


def test_expired_code_rejected(auth):
    auth.code_ttl_s = -1
    code = auth.create_pairing_code("agent", "Laptop")
    with pytest.raises(PairingError):
        auth.redeem(code)


def test_rate_limit_after_repeated_failures(auth):
    for _ in range(10):
        with pytest.raises(PairingError):
            auth.redeem("AAAA-BBBB")
    good = auth.create_pairing_code("client", "Phone")
    with pytest.raises(PairingError, match="Too many"):
        auth.redeem(good)


def test_verify_checks_kind_and_revocation(auth):
    out = auth.redeem(auth.create_pairing_code("client", "Phone"))
    assert auth.verify(out["token"], "client")
    assert auth.verify(out["token"], "agent") is None
    assert auth.verify("not-a-token") is None
    auth.revoke(out["device_id"], "test")
    assert auth.verify(out["token"]) is None


def test_normalise_code():
    assert normalise_code(" abcd efgh ") == "ABCD-EFGH"
