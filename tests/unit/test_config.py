from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from arbmon.config import AppConfig, ChainConfig, ExchangeConfig, Secrets, load_config

REPO = Path(__file__).resolve().parents[2]


def test_default_yaml_loads_with_author_thresholds() -> None:
    cfg = load_config(REPO / "config" / "config.yaml")
    assert isinstance(cfg, AppConfig)
    assert cfg.thresholds.screen_gross_pct == Decimal("5.0")
    assert cfg.thresholds.min_net_pct == Decimal("3.0")
    assert cfg.thresholds.cooldown_s == 900
    assert [e.id for e in cfg.exchanges] == [
        "binance", "mexc", "gate", "bybit", "okx", "bitget", "kucoin", "htx",
    ]
    assert cfg.chain("ethereum") is not None
    assert cfg.chain("tron") is None
    assert cfg.exchange("mexc").withdraw_processing_min > 0


def test_secrets_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARBMON_OKX_KEY", "k")
    monkeypatch.setenv("ARBMON_OKX_SECRET", "s")
    monkeypatch.setenv("ARBMON_OKX_PASSWORD", "p")
    monkeypatch.setenv("ARBMON_TG_ALLOWED_USER_IDS", "[11, 22]")
    secrets = Secrets(_env_file=None)
    assert secrets.exchange_credentials("okx") == {"apiKey": "k", "secret": "s", "password": "p"}
    assert secrets.exchange_credentials("gate") == {}
    assert secrets.tg_allowed_user_ids == [11, 22]


def test_empty_env_values_mean_not_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # шаблон .env с незаполненными полями не должен ронять запуск
    env = tmp_path / "template.env"
    env.write_text("ARBMON_TG_ADMIN_CHAT=\nARBMON_BINANCE_KEY=\n", encoding="utf-8")
    monkeypatch.setenv("ARBMON_TG_ALERTS_CHAT", "")
    secrets = Secrets(_env_file=env)
    assert secrets.tg_admin_chat is None
    assert secrets.tg_alerts_chat is None
    assert secrets.exchange_credentials("binance") == {}


def test_secret_values_not_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARBMON_BINANCE_KEY", "super-secret-key")
    secrets = Secrets(_env_file=None)
    assert "super-secret-key" not in repr(secrets)


def test_unknown_exchange_raises(tmp_path: Path) -> None:
    cfg = load_config(REPO / "config" / "config.yaml")
    with pytest.raises(KeyError):
        cfg.exchange("nope")


def test_unit_overrides_zero_rejected() -> None:
    with pytest.raises(ValidationError):
        AppConfig(exchanges=[], chains=[], unit_overrides={"mexc": {"SATS": 0}})


def test_negative_withdraw_processing_min_rejected() -> None:
    with pytest.raises(ValidationError):
        ExchangeConfig(id="x", withdraw_processing_min=-1)


def test_zero_block_time_s_rejected() -> None:
    with pytest.raises(ValidationError):
        ChainConfig(id="x", block_time_s=0, default_confirmations=1)


def test_network_alias_override_must_name_a_known_chain_or_ignore() -> None:
    AppConfig(exchanges=[], chains=[],
              network_alias_overrides={"mexc": {"ERC20": "ethereum", "WEIRD": "ignore"}})
    with pytest.raises(ValidationError, match="etherium"):
        AppConfig(exchanges=[], chains=[], network_alias_overrides={"mexc": {"ERC20": "etherium"}})


def test_load_config_fails_on_an_override_typo(tmp_path: Path) -> None:
    import yaml

    data = yaml.safe_load((REPO / "config" / "config.yaml").read_text(encoding="utf-8"))
    data["network_alias_overrides"] = {"mexc": {"ERC20": "etherium"}}
    bad = tmp_path / "config.yaml"
    bad.write_text(yaml.safe_dump(data), encoding="utf-8")
    # опечатка должна остановить запуск сразу, а не ронять задачи кошельков по кругу
    with pytest.raises(ValidationError):
        load_config(bad)


@pytest.mark.parametrize("section, field, value", [
    ("poll", "verifier_workers", 0),
    ("poll", "tickers_s", 0),
    ("poll", "wallet_s", 0),
    ("poll", "markets_min", 0),
    ("poll", "screener_s", 0),
    ("poll", "labeler_s", -1),
    ("thresholds", "screen_gross_pct", 0),
    ("thresholds", "min_net_pct", -1),
    ("thresholds", "min_net_usd", -1),
    ("thresholds", "max_size_usd", -1),
    ("thresholds", "cex_min_volume_24h_usd", -1),
    ("thresholds", "max_age_cex_ticker_s", -1),
    ("thresholds", "max_age_wallet_status_s", -1),
    ("thresholds", "watch_min_gross_pct", -1),
    ("thresholds", "cooldown_s", -1),
    ("thresholds", "chronic_hours", -1),
    ("thresholds", "active_reverify_s", -1),
    ("thresholds", "negative_cache_s", -1),
    ("thresholds", "digest_every_h", 0),
    ("thresholds", "heartbeat_every_min", 0),
    ("thresholds", "telegram_max_msg_per_min", 0),
    ("recording", "tickers_every_s", -1),
    ("recording", "retention_days", -1),
])
def test_config_rejects_values_that_would_break_the_service(section: str, field: str,
                                                            value: int) -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"exchanges": [], "chains": [], section: {field: value}})


def test_zero_thresholds_that_switch_a_rule_off_are_allowed() -> None:
    cfg = AppConfig.model_validate({"exchanges": [], "chains": [], "thresholds": {
        "min_net_pct": 0, "cooldown_s": 0, "negative_cache_s": 0, "screen_gross_pct": "0.1"}})
    assert cfg.thresholds.cooldown_s == 0
