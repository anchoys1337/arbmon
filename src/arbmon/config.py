from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from arbmon.registry.chains import CHAINS
from arbmon.registry.network_map import IGNORE


class Secrets(BaseSettings):
    # пустое значение (шаблон .env, где чат или ключ ещё не заполнен) = «не задано», а не падение запуска
    model_config = SettingsConfigDict(
        env_prefix="ARBMON_", env_file=".env", env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,
    )

    telegram_token: SecretStr | None = None
    tg_alerts_chat: int | None = None
    tg_events_chat: int | None = None
    tg_admin_chat: int | None = None
    tg_allowed_user_ids: list[int] = Field(default_factory=list)

    binance_key: SecretStr | None = None
    binance_secret: SecretStr | None = None
    mexc_key: SecretStr | None = None
    mexc_secret: SecretStr | None = None
    bybit_key: SecretStr | None = None
    bybit_secret: SecretStr | None = None
    okx_key: SecretStr | None = None
    okx_secret: SecretStr | None = None
    okx_password: SecretStr | None = None

    db_path: Path = Path("data/arbmon.sqlite3")
    recordings_dir: Path = Path("data/recordings")

    def exchange_credentials(self, exchange_id: str) -> dict[str, str]:
        # пустой dict — "ключей нет": такую биржу опрашиваем только публичными методами
        key = getattr(self, f"{exchange_id}_key", None)
        secret = getattr(self, f"{exchange_id}_secret", None)
        if key is None or secret is None:
            return {}
        creds = {"apiKey": key.get_secret_value(), "secret": secret.get_secret_value()}
        password = getattr(self, f"{exchange_id}_password", None)
        if password is not None:
            creds["password"] = password.get_secret_value()
        return creds


# Отрицательный процент, сумма или длительность в config.yaml — всегда опечатка: такой конфиг
# должен падать в load_config, а не тихо ломать гейты посреди работы.
class Thresholds(BaseModel):
    # gate допускает только если gross > этого (строго); 0 пропустил бы любой шум котировок
    screen_gross_pct: Decimal = Field(default=Decimal("5.0"), gt=0)
    min_net_pct: Decimal = Field(default=Decimal("3.0"), ge=0)
    min_net_usd: Decimal = Field(default=Decimal("15"), ge=0)
    max_size_usd: Decimal = Field(default=Decimal("10000"), ge=0)
    vol_k: Decimal = Field(default=Decimal("2.0"), ge=0)
    vol_default_sigma_1m_pct: Decimal = Field(default=Decimal("1.0"), ge=0)
    cex_min_volume_24h_usd: Decimal = Field(default=Decimal("10000"), ge=0)
    max_age_cex_ticker_s: float = Field(default=15, ge=0)
    max_age_wallet_status_s: float = Field(default=300, ge=0)
    anomaly_net_pct: Decimal = Field(default=Decimal("100"), ge=0)
    watch_min_gross_pct: Decimal = Field(default=Decimal("10"), ge=0)
    flap_confirm_polls: int = 2
    mass_flip_pct: Decimal = Field(default=Decimal("20"), ge=0)
    mass_flip_min_keys: int = 50
    unreliable_flag_pct: Decimal = Field(default=Decimal("98"), ge=0)
    negative_cache_s: float = Field(default=300, ge=0)
    negative_cache_rearm_pp: Decimal = Field(default=Decimal("2"), ge=0)
    realert_delta_pp: Decimal = Field(default=Decimal("5"), ge=0)
    cooldown_s: float = Field(default=900, ge=0)
    chronic_hours: float = Field(default=6, ge=0)
    active_reverify_s: float = Field(default=30, ge=0)
    # 0 сообщений в минуту TokenBucket не примет: падение уже при создании App
    telegram_max_msg_per_min: int = Field(default=18, ge=1)
    # интервалы циклов every(): 0 превратил бы дайджест и heartbeat в бесконечный поток сообщений
    digest_every_h: float = Field(default=6, gt=0)
    heartbeat_every_min: float = Field(default=30, gt=0)
    source_silent_alert_s: float = Field(default=120, ge=0)
    unit_ratio_tolerance: Decimal = Field(default=Decimal("0.15"), ge=0)
    unit_min_power: int = 2
    unit_quarantine_s: float = Field(default=3600, ge=0)


class PollConfig(BaseModel):
    # интервал 0 — горячий цикл опросов, который выест лимиты бирж за минуты
    tickers_s: float = Field(default=5, gt=0)
    wallet_s: float = Field(default=30, gt=0)
    markets_min: float = Field(default=30, gt=0)
    screener_s: float = Field(default=2, gt=0)
    verifier_workers: int = Field(default=4, ge=1)  # Semaphore(0) навсегда остановил бы верификацию
    labeler_s: float = Field(default=30, gt=0)


class RecordingPolicy(BaseModel):
    enabled: bool = True
    tickers_every_s: float = Field(default=300, ge=0)
    retention_days: int = Field(default=7, ge=0)


class ExchangeConfig(BaseModel):
    id: str
    # Примерное время обработки вывода средств биржей (в минутах); используется только для ETA
    withdraw_processing_min: float = Field(10.0, ge=0)


class ChainConfig(BaseModel):
    id: str
    block_time_s: float = Field(gt=0)
    default_confirmations: int = Field(ge=0)


class AppConfig(BaseModel):
    exchanges: list[ExchangeConfig]
    chains: list[ChainConfig]
    thresholds: Thresholds = Field(default_factory=Thresholds)
    poll: PollConfig = Field(default_factory=PollConfig)
    recording: RecordingPolicy = Field(default_factory=RecordingPolicy)
    # биржа -> код сети -> ID цепи, или "ignore" чтобы скрыть неизвестный код
    network_alias_overrides: dict[str, dict[str, str]] = Field(default_factory=dict)
    # биржа -> ID валюты -> единиц токена на единицу листинга; 0 или отрицательное значение уронит скан DivisionByZero
    unit_overrides: dict[str, dict[str, PositiveInt]] = Field(default_factory=dict)

    @field_validator("network_alias_overrides")
    @classmethod
    def _known_chain_ids(cls, value: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        # иначе опечатка всплыла бы только в NetworkAliasMap.derive на первом опросе кошельков
        # и роняла бы задачи кошельков по кругу вместо одной понятной ошибки при запуске
        for exchange, codes in value.items():
            for code, chain in codes.items():
                if chain != IGNORE and chain not in CHAINS:
                    raise ValueError(f"{exchange}/{code} -> unknown chain id {chain!r}")
        return value

    def exchange(self, exchange_id: str) -> ExchangeConfig:
        for e in self.exchanges:
            if e.id == exchange_id:
                return e
        raise KeyError(exchange_id)

    def chain(self, chain_id: str) -> ChainConfig | None:
        for c in self.chains:
            if c.id == chain_id:
                return c
        return None


def load_config(path: Path) -> AppConfig:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return AppConfig.model_validate(data)
