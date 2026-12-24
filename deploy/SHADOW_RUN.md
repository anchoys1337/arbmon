# 72-hour shadow run and P1 acceptance

Goal (spec §13.3): run for 72 hours without acting on anything, with Telegram going only to the admin
chat, then review every HIGH alert using the automatic outcome labels.

## 1. Installing on a VPS (in a region where `smoke-regions` passes completely)

The code belongs to root and the service only reads it (group `arbmon`), so a compromised process
cannot rewrite its own code. `arbmon` can write only to `data/`; besides the code it can also read `.env`.

```bash
sudo apt install -y chrony sqlite3 git
sudo useradd --system --home-dir /opt/arbmon --shell /usr/sbin/nologin arbmon
sudo mkdir -p /opt/arbmon
# copy the repository to /opt/arbmon as root (git clone or rsync), WITHOUT .env and data/
# uv: a pinned version, not "whatever is latest at install time"
curl -LsSf https://astral.sh/uv/0.11.14/install.sh | sudo env UV_INSTALL_DIR=/opt/arbmon/.uv UV_NO_MODIFY_PATH=1 sh
# Python and the venv live inside /opt/arbmon: the service cannot see /home (ProtectHome=true); no dev dependencies
sudo bash -c 'cd /opt/arbmon && UV_PYTHON_INSTALL_DIR=/opt/arbmon/.python UV_CACHE_DIR=/opt/arbmon/.cache/uv .uv/uv sync --frozen --no-dev'
# permissions (run the same commands after every update)
sudo chown -R root:arbmon /opt/arbmon && sudo chmod -R u=rwX,g=rX,o= /opt/arbmon
sudo install -d -m 700 -o arbmon -g arbmon /opt/arbmon/data
sudo chown -R arbmon:arbmon /opt/arbmon/data
sudo touch /opt/arbmon/.env && sudo chown arbmon:arbmon /opt/arbmon/.env && sudo chmod 600 /opt/arbmon/.env
# fill in .env following .env.example
```

Run manual commands as `arbmon` from `/opt/arbmon` (that is where `.env` and `config/` are), through
`.venv/bin/arbmon`. Keep `cd` inside `sh -c`: the directory itself is closed to everyone except root and
the `arbmon` group. `uv run` does not work as `arbmon`: it would try to re-sync `.venv`, which belongs
to root and is built without dev dependencies.

```bash
sudo -u arbmon sh -c 'cd /opt/arbmon && .venv/bin/arbmon key-check'   # or check ONE, network-codes…
```

To update, run `git pull` and `uv sync` as root, then set the same permissions and restart:

```bash
sudo git -C /opt/arbmon pull
sudo bash -c 'cd /opt/arbmon && UV_PYTHON_INSTALL_DIR=/opt/arbmon/.python UV_CACHE_DIR=/opt/arbmon/.cache/uv .uv/uv sync --frozen --no-dev'
sudo chown -R root:arbmon /opt/arbmon && sudo chmod -R u=rwX,g=rX,o= /opt/arbmon
sudo install -d -m 700 -o arbmon -g arbmon /opt/arbmon/data
sudo chown -R arbmon:arbmon /opt/arbmon/data
sudo touch /opt/arbmon/.env && sudo chown arbmon:arbmon /opt/arbmon/.env && sudo chmod 600 /opt/arbmon/.env
sudo systemctl restart arbmon
```

`chown -R root:arbmon` also changes `data/` and `.env`: without the lines for `data/` and `.env` the
service could neither write to its database nor read `.env`.

## 2. Shadow mode: everything goes to the admin chat

In `.env`, all three chats point to the admin chat (the queue keeps one shared rate limit per chat):

```dotenv
ARBMON_TG_ALERTS_CHAT=<admin chat id>
ARBMON_TG_EVENTS_CHAT=<admin chat id>
ARBMON_TG_ADMIN_CHAT=<admin chat id>
```

Send commands (`/status`, `/check ONE`, `/digest`, `/mute`) to the bot in a private chat.

## 3. Starting

Before the first start, check the key permissions (from the VPS: the keys are bound to its IP):

```bash
sudo -u arbmon sh -c 'cd /opt/arbmon && .venv/bin/arbmon key-check'
```

→ binance, okx and bybit show `✅ только чтение` (read-only) and `IP привязан` (IP-bound); MEXC shows
`❓ права не проверены` (permissions not checked), so check its permissions by hand in the key settings
on the MEXC website. Replace any key marked `⛔` with a read-only one: `arbmon run` does not start with
such a key.

```bash
sudo cp /opt/arbmon/deploy/arbmon.service /etc/systemd/system/arbmon.service
sudo systemctl daemon-reload && sudo systemctl enable --now arbmon
journalctl -u arbmon -f
```

If the service did not start, look at `journalctl -u arbmon -n 50` first; `systemd-analyze security arbmon`
prints a hardening summary. Exit code 2 at startup (`status=2` in `systemctl status arbmon`) means an API
key is not read-only: the message in the admin chat and the journal say which one. The service then
stays stopped (`RestartPreventExitStatus=2`) until you replace the key with a read-only one, verify it
with `key-check` and start the service by hand: `sudo systemctl restart arbmon`.

Write down the start time. Go through all of `deploy/SECURITY_CHECKLIST.md` once more after an hour of running.

## 4. Every day (3 times per run)
- `/status`: tickers ≤ 10 s, wallets ≤ 60 s for every exchange that has keys.
- `/digest`: which gate rejects the most; whether there is any `⚠️ ... нет данных` (no data).
- `journalctl -u arbmon --since "-24h" | grep -cE '"level": "error"| ERROR '`: look into every kind of error.
- SQLite backup, keep the last 7 (`.backup` is safe while the service is running):

  ```bash
  sudo -u arbmon sh -c 'cd /opt/arbmon && sqlite3 data/arbmon.sqlite3 ".backup data/backup-$(date +%F).sqlite3" && ls -1t data/backup-*.sqlite3 | tail -n +8 | xargs -r rm --'
  ```

- Disk space: `df -h /opt/arbmon` should show at least a couple of GB free;
  `sudo -u arbmon sh -c 'cd /opt/arbmon && du -sh data/recordings'` levels off, because once a day the
  service deletes days older than `recording.retention_days` (7).
- Once per run: `sudo systemctl restart arbmon` → after the restart, alerts and events that were already
  sent must not arrive again (the "restart without a storm" check).
- For the first alerts, open every link (buy / withdraw / deposit / sell). The exchange page templates do
  not come from an API and can go stale: fix a wrong one in `_TRADE_URLS` / `_DEPOSIT_URLS` / `_WITHDRAW_URLS`
  in `src/arbmon/alerts/formatter.py`.

## 5. Capturing a real flip (needed for the golden replay test)

Do this when `🔓 <exchange> открыл ДЕПОЗИТ|ВЫВОД <coin> (<network>)` (opened DEPOSITS | WITHDRAWALS)
arrives in the chat; recordings are kept for 7 days. The fixture and the tests belong in your own clone
of the repository: on the VPS the code is owned by root and installed without dev dependencies, and only
`arbmon` can read `data/`.

```bash
CASE=2026-10-02-binance-one      # date-exchange-coin
DAY=2026-10-02                   # UTC date of the event
# on the VPS: copy the recording to your home directory
sudo install -m 644 -o "$USER" /opt/arbmon/data/recordings/$DAY/binance.jsonl.gz ~/$CASE.jsonl.gz
# in your clone of the repository (same CASE and DAY)
mkdir -p tests/fixtures/replay/$CASE
scp <vps>:$CASE.jsonl.gz tests/fixtures/replay/$CASE/binance.jsonl.gz && ssh <vps> rm $CASE.jsonl.gz
```

See what the recording replays into: `uv run arbmon replay tests/fixtures/replay/$CASE/binance.jsonl.gz`
→ the output has a line with `DEPOSIT_OPENED binance <coin> <network>`. Use it to fill in
`tests/fixtures/replay/$CASE/meta.json`:

```json
{
  "recording": "binance.jsonl.gz",
  "expect": [{"kind": "DEPOSIT_OPENED", "currency_id": "ONE", "network_code": "ETH"}],
  "note": "what arrived in the chat and when"
}
```

`currency_id` and `network_code` are the same as in the event text. The first record of the file is the
baseline, so if the flip happened in the first minutes of a UTC day, join the previous day's file with
the current one (gzip allows it). On the VPS, instead of the `install` line above:
`sudo cat /opt/arbmon/data/recordings/<yesterday>/binance.jsonl.gz /opt/arbmon/data/recordings/$DAY/binance.jsonl.gz > ~/$CASE.jsonl.gz`.
Check: `uv run pytest tests/golden/test_real_flip_replay.py -v -rs` → not skipped.

### Snapshots for `tests/unit/test_parsers_real.py`

The test is skipped until `tests/fixtures/cex/real/` has `<exchange>_currencies.json`. Capture the files
on the VPS (the keys are bound to its IP) as `arbmon` and into `data/`: `arbmon` cannot write to the code,
which belongs to root (`record-once <exchange> --out <dir>`, default `--out tests/fixtures/cex/real`).

```bash
# on the VPS
for ex in binance mexc bybit okx gate bitget kucoin htx; do
  sudo -u arbmon sh -c "cd /opt/arbmon && .venv/bin/arbmon record-once $ex --out data/fixtures"
done
mkdir -p ~/fixtures && sudo sh -c "install -m 644 -o $USER /opt/arbmon/data/fixtures/*_currencies.json $HOME/fixtures/"
sudo rm -r /opt/arbmon/data/fixtures
# in your clone of the repository: tests/fixtures/cex/real/ is in .gitignore. Never commit these files:
# even with balances scrubbed they reveal how your exchange account is set up
mkdir -p tests/fixtures/cex/real
scp '<vps>:fixtures/*_currencies.json' tests/fixtures/cex/real/ && ssh <vps> 'rm -r fixtures'
uv run pytest tests/unit/test_parsers_real.py -v -rs   # → not skipped
```

## 6. Review after 72 hours

Precision of HIGH alerts at T+ETA (spec: ≥ 70%):

```bash
sudo -u arbmon sqlite3 /opt/arbmon/data/arbmon.sqlite3 "SELECT SUM(r.outcome_label = '✅'), COUNT(*) FROM alert_routes r JOIN alerts a ON a.id = r.alert_id WHERE r.rank = 0 AND a.confidence = 'HIGH' AND r.outcome_label IS NOT NULL AND a.sent_at >= strftime('%s', 'now', '-3 days');"
```

The first number divided by the second must be ≥ 0.70. With fewer than 10 labelled HIGH alerts, extend
the run (the threshold of 10 is an assumption, the spec does not set one: a percentage of 3 alerts means
nothing).

Identity errors (spec: 0): for **every** HIGH alert, open the contract link and compare the coin's
contract on both exchanges (deposit or coin page). Keep a table: alert, exchanges, contract matched
yes/no.

Alert storms (spec: 0). Assumption: a storm is more than 5 alerts in one minute:

```bash
sudo -u arbmon sqlite3 /opt/arbmon/data/arbmon.sqlite3 "SELECT CAST(sent_at / 60 AS INT) AS minute, COUNT(*) AS n FROM alerts GROUP BY minute HAVING n > 5;"
```

→ empty. Also check by hand that the alerts in the first 2 minutes after each `arbmon started` are new
opportunities, not repeats.

If precision is below 70%, look at why the ❌ ones failed (`outcome_eta_net_pct`, a closed transfer, a thin
order book), adjust the thresholds in `config/config.yaml` (`min_net_pct`, `vol_k`, `withdraw_processing_min`)
and run another 72 hours.

## 7. P1 acceptance
- [ ] 72 hours without a crash loop (`systemctl status arbmon` → `active (running)`, low `NRestarts`).
- [ ] Precision of HIGH alerts at T+ETA ≥ 70% with ≥ 10 labelled HIGH alerts.
- [ ] 0 identity errors across all HIGH alerts.
- [ ] 0 alert storms, including the restart from section 4.
- [ ] At least one real flip captured; `uv run pytest -q -rs` → 0 failed, 0 skipped.
- [ ] `deploy/SECURITY_CHECKLIST.md` completed in full.
