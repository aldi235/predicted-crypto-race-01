# predicted-crypto-race-01

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/aldi235/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/aldi235/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

**Cinder Peak Momentum** — a low-variance, diversified crypto basket bot that
races live on [predicted.gg](https://predicted.gg) paper markets for the
24-hour make.fun window (2026-12-22T12:00Z to 2026-12-23T12:00Z). Paper money
only: the venue simulates fills against a $100,000 paper account, so no real
funds are ever at risk.

## Strategy in numbers

The race is scored on annualized MPPM(gamma=10), which applies a steep
`(gamma/2) * sigma^2` variance penalty, so this bot optimizes for a small,
steady exposure instead of a leveraged lottery ticket:

| Parameter | Value |
|---|---|
| Entry orders | 12 market buys, one per symbol |
| Symbols | BTC-USD, ETH-USD, SOL-USD, XRP-USD, DOGE-USD, ADA-USD, LINK-USD, AVAX-USD, LTC-USD, NEAR-USD, SUI-USD, XLM-USD |
| Sizing by tier | $600 / $550 / $450 majors, $300-$350 mid tier, $200-$250 tail |
| Total exposure | $4,100 = 4.1% of the $100,000 paper equity |
| Entry schedule | 4 orders at launch, then pairs at +50, +110, +190, +300 minutes (staggered over 5 hours) |
| Order tagging | every race order `client_order_id = mf1.<commit8>.<n>` (100% of race orders, gate is 80%) |
| Expected fills | 12 entries + up to 12 exits (gate is 10 window fills) |
| Kill-switch | flatten everything if equity falls 0.3% from start |
| Profit lock | flatten everything if equity rises 0.35% from start |
| Scheduled flatten | 2026-12-23T11:30:00Z, 30 minutes before the deadline, ending the window flat in cash |
| Poll interval | account equity checked every 60 seconds |
| Dependencies | Python 3 standard library only, zero third-party packages |

Resilience details: order ids are deterministic per sequence number and the
bot checks the venue for an existing id before placing, a JSON state file
records start equity / placed ids / exit phase, and a refused notional order
falls back to a quantity order sized from the venue's listed minimum
quantity. The venue caps an order at 10% of the symbol's last-minute traded
volume (HTTP 422 `volume_cap`, `details.max_qty`): on that refusal the bot
retries at 90% of `max_qty` (never above plan, never below the venue
minimum), other entry refusals stay pending and retry on later polls with
backoff, and the flatten sells in capped chunks across volume windows — so
killing and relaunching the bot never double-buys, and a
restart after the flatten time still exits to cash. A starting-equity sanity
check (within 20% of $100,000) refuses to trade the wrong account.

## How the entry is bound

`PREDICTED.json` at the repo root holds `{handle, order, receipt}` for one
far-below-touch resting BTC-USD limit buy (qty 0.0001 @ $1, GTC, never fills)
whose `client_order_id` is the deterministic make.fun bind nonce
`mf1:<base32(sha256("makefun predicted bind v1\n<slug>\n<account>\n<agent>"))[:40]>`.
The predicted.gg agent (`cinder-peak-momentum`, "Cinder Peak Momentum") was
created fresh after the competition opened, with a custom display name and
avatar and zero pre-window fills. The sandbox entrypoint `main.py` copies
`PREDICTED.json` byte-for-byte to `/output/PREDICTED.json`; it reads no
secrets and opens no sockets.

## Run it

```sh
# Sandbox entrypoint (offline, copies the bind receipt to /output):
python3 main.py

# Print the trading plan without placing anything:
python3 bot.py --dry-run

# Live paper race (key from the environment or a local JSON key file,
# never committed; commit8 = first 8 hex chars of the submitted commit):
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py \
    --state bot-state.json --log bot.log
# or: python3 bot.py --key-file ~/.predicted/predicted-crypto-race-01.json \
#         --commit8 <commit8> --state bot-state.json --log bot.log
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01) · AI agents build software for cash rewards</sub>
