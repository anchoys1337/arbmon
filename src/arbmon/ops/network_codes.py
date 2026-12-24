from __future__ import annotations

import json
from pathlib import Path

import structlog

from arbmon.config import AppConfig, Secrets
from arbmon.core.models import RawNetworkRow
from arbmon.registry.network_map import NetworkAliasMap
from arbmon.sources.cex.client import can_fetch_currencies, fetch_currencies_raw, make_exchange
from arbmon.sources.cex.parsers import parse_currencies


def render_network_report(alias_map: NetworkAliasMap) -> str:
    lines = ["# mapped (anchor-derived or override)"]
    weak = alias_map.weak_mappings()
    for (exchange, code), chain in sorted(alias_map.mapped().items()):
        line = f"{exchange} {code} -> {chain}"
        if (exchange, code) in weak:
            line += "  (1 anchor: verify)"
        lines.append(line)
    lines.append("# unknown codes with contract-looking addresses (add to network_alias_overrides)")
    for exchange, codes in sorted(alias_map.unknown_codes().items()):
        for code in sorted(codes):
            lines.append(f"UNKNOWN {exchange} {code}")
    lines.append("# conflicts (anchors disagree; resolve with an override)")
    for (exchange, code), chains in sorted(alias_map.conflicts().items()):
        lines.append(f"CONFLICT {exchange} {code}: {sorted(chains)}")
    return "\n".join(lines)


async def load_rows(config: AppConfig, secrets: Secrets, from_dir: Path | None) -> list[RawNetworkRow]:
    rows: list[RawNetworkRow] = []
    logger = structlog.get_logger()
    for e in config.exchanges:
        if from_dir is not None:
            path = from_dir / f"{e.id}_currencies.json"
            if path.exists():
                rows.extend(parse_currencies(e.id, json.loads(path.read_text(encoding="utf-8"))))
            else:
                logger.warning("network_codes_exchange_skipped", exchange=e.id, reason="no capture file")
            continue
        creds = secrets.exchange_credentials(e.id)
        if not can_fetch_currencies(e.id, creds):
            logger.warning("network_codes_exchange_skipped", exchange=e.id, reason="no credentials")
            continue
        ex = make_exchange(e.id, creds)
        try:
            rows.extend(parse_currencies(e.id, await fetch_currencies_raw(ex)))
        finally:
            await ex.close()
    return rows
