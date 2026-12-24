# arbmon

Telegram monitor for cross-exchange crypto arbitrage. It finds coins that are cheaper on one centralized exchange than on another, checks that they can actually be moved between the two, and tells you where to buy, which network to withdraw through, where to sell and how much is left after fees. Alerts only: it never buys, sells or withdraws anything.

## What it does

- Watches prices and deposit/withdrawal statuses on 8 exchanges: Binance, MEXC, Gate, Bybit, OKX, Bitget, KuCoin, HTX.
- Covers 8 networks: Ethereum, BNB Chain, Solana, Arbitrum, Base, Polygon, Optimism, Avalanche.
- Matches coins by contract address, not by ticker, so different coins with the same name are not mixed up.
- Takes price gaps above 5%, walks both order books and calculates the net profit after fees. An alert goes out only if at least 3% and $15 are left, and volatile coins or slow transfers need more.
- If the gap is there but deposits or withdrawals are closed, keeps watching the route and tells you when the network opens.
- After the estimated transfer time, checks whether the route would still have been profitable and tracks the accuracy of its own alerts.

Bot messages are in Russian.

## Quick start

You need [uv](https://docs.astral.sh/uv/); it installs Python 3.13 on its own.

```bash
git clone https://github.com/anchoys1337/arbmon.git
cd arbmon
uv sync
cp .env.example .env
uv run arbmon run
```

Everything in `.env` is optional:

- Without a Telegram token, messages are printed to the log.
- Without exchange keys, Gate, KuCoin, HTX and Bitget still work. Binance, MEXC, Bybit and OKX share wallet statuses only with an API key.
- Keys must be **read-only**. The monitor refuses to start if a Binance, OKX or Bybit key can trade or withdraw. For MEXC, check the key's permissions on the exchange's website.

Profit thresholds, the exchange list and polling intervals are in `config/config.yaml`.

## Commands

| Command | What it does |
|---|---|
| `uv run arbmon run` | starts the monitor |
| `uv run arbmon check ONE` | shows exchanges, statuses, routes and profit for one coin |
| `uv run arbmon key-check` | checks that the exchange keys are read-only |
| `uv run arbmon smoke-regions` | checks whether the exchange APIs are reachable from this IP |
| `uv run arbmon network-codes` | shows which blockchain each exchange network code maps to |

Telegram bot commands: `/status`, `/check ONE`, `/digest`, `/mute ONE 6` (no alerts for this coin for 6 hours).

To install it on a server, see [deploy/SHADOW_RUN.md](deploy/SHADOW_RUN.md) and [deploy/SECURITY_CHECKLIST.md](deploy/SECURITY_CHECKLIST.md).

## Limitations

- Transfers between centralized exchanges only. DEXes and bridges are not supported.
- Gate does not report its withdrawal fee, so the profit on coins bought there may be overstated. The alert says so.
- If the alerts chat is misconfigured or the bot is removed from it, the alert repeats about every 30 seconds and the admin chat fills up with delivery failure notices.
- Exchanges update network statuses with a delay. Check the contract, the network and the deposit status yourself before trading. This is not financial advice.

References like "спека §…" ("spec §…") in the code comments point to an internal document that is not in this repository.
