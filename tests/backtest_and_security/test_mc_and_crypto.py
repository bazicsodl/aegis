# tests/backtest_and_security/test_mc_and_crypto.py
from decimal import Decimal
import pytest

from aegis.backtest.research import run_monte_carlo_trade_resample
from aegis.security.authz import CredentialCipher, Principal, Role, require_role


def test_monte_carlo_deterministic_summary():
    pnls = [Decimal("150"), Decimal("-100"), Decimal("250"), Decimal("-100"), Decimal("200")]
    summary = run_monte_carlo_trade_resample(pnls, initial_equity=Decimal("10000"), simulations=100, seed=7)
    assert summary.simulations == 100
    assert summary.p05_final_equity <= summary.median_final_equity <= summary.p95_final_equity
    assert summary.median_max_drawdown_pct >= Decimal("0")


def test_credential_encryption_roundtrip_and_rbac():
    cipher = CredentialCipher("super-secret-master-key-for-testing")
    enc = cipher.encrypt_secret("bybit_api_secret_xyz")
    assert "bybit_api_secret_xyz" not in enc
    assert cipher.decrypt_secret(enc) == "bybit_api_secret_xyz"

    sub = Principal(user_id="u-sub", role=Role.SUBSCRIBER)
    admin = Principal(user_id="u-adm", role=Role.ADMIN)

    with pytest.raises(PermissionError):
        require_role(sub, {Role.ADMIN, Role.OPERATOR})
    require_role(admin, {Role.ADMIN, Role.OPERATOR})