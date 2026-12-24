# Security checklist before the first start with real keys

Complete the whole list before `systemctl enable --now arbmon`. Any "no" means do not start.

On the VPS, run `uv run arbmon …` commands as `sudo -u arbmon sh -c 'cd /opt/arbmon && .venv/bin/arbmon …'`
(the code belongs to root and `.venv` is built without dev dependencies, see `deploy/SHADOW_RUN.md` §1).

## 1. Exchange API keys
- [ ] Every exchange has a **separate** key used only by arbmon.
- [ ] Permissions: **read-only**. Trading, withdrawals, internal transfers and sub-accounts are off.
      Exchanges rename these checkboxes: look at them yourself when you create the key.
- [ ] The IP whitelist contains only this VPS's IP.
- [ ] OKX: the passphrase is stored only in `.env` (`ARBMON_OKX_PASSWORD`).
- [ ] `uv run arbmon key-check` → `✅ только чтение` (read-only) for binance, okx and bybit; for MEXC
      (`❓ права не проверены`, permissions not checked) the permissions were checked by hand in the key
      settings on the MEXC website.
- [ ] Check: `uv run arbmon smoke-regions` → `currencies=OK` for binance/mexc/bybit/okx.

## 2. Secrets on the server
- [ ] `sudo ls -l /opt/arbmon/.env` → `-rw------- arbmon arbmon`.
- [ ] `git check-ignore .env` prints `.env`; `git log --all --oneline -- .env` is empty.
- [ ] `.env.example` in the repository contains only placeholders: no real key, token or id.
- [ ] The keys and the bot token were never pasted into chats, tickets or screenshots.

## 3. Logs and recordings contain no secrets or balances
- [ ] `journalctl -u arbmon --since today | grep -ciE 'apikey|secret|password|passphrase'` → `0`.
- [ ] Searching `journalctl -u arbmon` for the first 8 characters of every key and of the bot token finds
      nothing. For the token, take the part after `:`; before the colon is the bot's public id.
- [ ] The real key and token values appear neither in the journal nor in the recordings. Run as root
      (`sudo -i`) from `/opt/arbmon`; empty values are skipped, because an empty pattern in `grep -f`
      would match every line:

      ```bash
      { journalctl -u arbmon; zcat data/recordings/*/*.jsonl.gz; } | grep -cFf <(sed -nE 's/^ARBMON_[A-Z]+_(KEY|SECRET|PASSWORD)="?([^"]+)"?$/\2/p; s/^ARBMON_TELEGRAM_TOKEN="?[0-9]+:([^"]+)"?$/\1/p' .env)
      ```

      → `0`.
- [ ] `sudo -u arbmon sh -c 'cd /opt/arbmon && zcat data/recordings/*/*.jsonl.gz | grep -cE "\"(free|locked|remainAmount|wdQuota|usedWdQuota)\""'`
      → `0` (all exchanges at once).
- [ ] `git ls-files tests/fixtures` contains neither `real/` nor `replay/`.

## 4. Telegram
- [ ] `ARBMON_TG_ALLOWED_USER_IDS` contains only your user id.
- [ ] `/status` sent to the bot from another account → no reply; a button under an alert →
      `⛔ нет доступа` (no access).
- [ ] The bot is not an administrator with the right to add members in any chat.
- [ ] Once the bot is in your chats: BotFather `/setjoingroups` → Disable, so strangers cannot add it to
      their groups.

## 5. Server
- [ ] SSH by key only: `PasswordAuthentication no`, `PermitRootLogin no`.
- [ ] `ufw default deny incoming`, only OpenSSH is open (the bot uses long polling and needs no inbound ports).
- [ ] `unattended-upgrades` is enabled.
- [ ] The service runs as the `arbmon` user with the restrictions from `deploy/arbmon.service`.
- [ ] The clock is synchronized: `timedatectl` → `System clock synchronized: yes` (chrony).
- [ ] Only root and the adm group can read the journal: `getent group adm systemd-journal` → server
      administrators only (members can read `journalctl` for every service, arbmon included).

## 6. Dependencies and code
- [ ] Locally, in the repository root:
      `uv export --frozen --no-hashes --no-emit-project --format requirements.txt > req.txt`,
      then `uvx pip-audit -r req.txt` → no known vulnerabilities (or each one reviewed);
      delete `req.txt`.
- [ ] On the VPS, dependencies were installed with `--no-dev` (`deploy/SHADOW_RUN.md` §1):
      `sudo -u arbmon /opt/arbmon/.venv/bin/python -c 'import pytest'` → `ModuleNotFoundError`.
- [ ] A security audit of the code was done; CRITICAL/HIGH findings are fixed.
- [ ] Every USDT/USDC anchor contract in `src/arbmon/registry/chains.py` (`ANCHORS`) was compared with
      the official Tether and Circle pages (the network and the whole address).
- [ ] `uv run arbmon network-codes` on the VPS: for every exchange with keys, the codes
      ERC20/BEP20/SOL/ARBITRUM… map to the expected chains; lines marked "(1 anchor: verify)" were
      checked by hand.
