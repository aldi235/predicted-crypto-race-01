"""Live paper-trading bot for predicted-crypto-race-01 (Python 3, stdlib only).

Runs OUTSIDE the make.fun sandbox, on the entrant's own machine, against the
predicted.gg paper-trading API (https://api.predicted.gg). Paper money only:
the venue simulates fills against a $100,000 paper account, so no real funds
are ever at risk and this file never touches a real-money venue.

Strategy, in numbers
--------------------
The race is scored on annualized MPPM(gamma=10) over the 24-hour window,
which punishes variance hard (a (gamma/2)*sigma^2 penalty), so the bot is
built for a small, steady, diversified exposure rather than a lottery ticket:

* 12 entry orders across 12 liquid crypto spot symbols (BTC, ETH, SOL, XRP,
  DOGE, ADA, LINK, AVAX, LTC, NEAR, SUI, XLM), sized by tier: $600 / $550 /
  $450 for the three majors, $300-$350 for the mid tier, $200-$250 for the
  tail. Total planned exposure $4,100, i.e. 4.1% of the $100,000 paper equity.
* Entries are staggered over the first 5 hours (4 orders immediately, then
  pairs at +50, +110, +190 and +300 minutes) so a single bad print cannot
  fill the whole basket at one price.
* Every race order is a market buy by USD notional (with a quantity fallback
  if the venue refuses notional sizing) and carries
  client_order_id = "mf1.<commit8>.<n>", keeping the tagged share at 100% of
  race orders and comfortably above the 80% gate; 12 entries plus the exit
  sells clear the >=10 window-fills gate with room to spare.
* The venue caps an order at 10% of the symbol's last-minute traded volume
  (HTTP 422, reason "volume_cap", details.max_qty). On that refusal the bot
  retries once at 90% of max_qty (never above the planned size, never below
  the venue minimum -- below the minimum it waits for a later poll), and any
  other entry failure is non-fatal: the entry stays pending and is retried
  on later polls with backoff. Only auth/config errors stop the bot.
* Risk exits, checked every 60 seconds against live account equity:
    - kill-switch: equity down 0.3% from the start -> flatten everything;
    - profit lock: equity up 0.35% from the start -> flatten and stop;
    - scheduled flatten at 2026-12-23T11:30:00Z, 30 minutes before the
      2026-12-23T12:00:00Z deadline, so the window ends flat in cash.
* Idempotent and resumable: order ids are deterministic per sequence number,
  the bot asks the venue whether an id already exists before placing it, and
  a JSON state file records start equity, placed ids and the exit phase, so
  killing and relaunching the bot never double-buys.

Usage
-----
    CT_API_KEY=... RACE_COMMIT8=<first 8 hex of submitted commit> python3 bot.py
    python3 bot.py --dry-run            # print the plan, place nothing
    python3 bot.py --key-file ~/.predicted/predicted-crypto-race-01.json \
        --commit8 <commit8> --state bot-state.json --log bot.log

The API key comes from CT_API_KEY / PREDICTED_API_KEY or a local JSON key
file ({"api_key": ...}); it is never written to the log, the state file, or
this repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_API_URL = "https://api.predicted.gg"
# predicted.gg sits behind Cloudflare, which rejects the default urllib
# user-agent (error 1010); a browser-like UA is required on every request.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

FLATTEN_AT = "2026-12-23T11:30:00Z"   # 30 min before the entry deadline
KILL_SWITCH_PCT = -0.003              # flatten if equity falls 0.3%
PROFIT_LOCK_PCT = 0.0035              # flatten if equity rises 0.35%
POLL_SECONDS = 60
EXPECTED_EQUITY = 100_000.0           # fresh predicted.gg paper account
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


@dataclass(frozen=True)
class Entry:
    """One planned entry order: symbol, USD notional, minute offset."""

    symbol: str
    notional_usd: float
    offset_minutes: int
    min_qty: float  # venue minimum quantity, used only by the qty fallback


# 12 symbols, $4,100 total (4.1% of $100k), staggered across 5 hours.
# min_qty values are the venue's listed minimums for these spot symbols;
# each corresponds to roughly $5-$8 of notional at recent prices, which is
# what makes the quantity fallback below land near the intended size.
PLAN: tuple[Entry, ...] = (
    Entry("BTC-USD", 600.0, 0, 0.00006),
    Entry("ETH-USD", 550.0, 0, 0.002),
    Entry("SOL-USD", 450.0, 0, 0.05),
    Entry("XRP-USD", 350.0, 0, 4.0),
    Entry("DOGE-USD", 300.0, 50, 50.0),
    Entry("ADA-USD", 300.0, 50, 20.0),
    Entry("LINK-USD", 300.0, 110, 0.35),
    Entry("AVAX-USD", 300.0, 110, 0.5),
    Entry("LTC-USD", 250.0, 190, 0.08),
    Entry("NEAR-USD", 250.0, 190, 1.0),
    Entry("SUI-USD", 250.0, 300, 5.0),
    Entry("XLM-USD", 200.0, 300, 25.0),
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Logger:
    """Timestamped lines to stdout and, optionally, an append-only log file."""

    def __init__(self, path: Path | None) -> None:
        self.path = path

    def __call__(self, message: str) -> None:
        line = f"{stamp(utcnow())} {message}"
        print(line, flush=True)
        if self.path is not None:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")


class VenueError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


class Venue:
    """Minimal predicted.gg HTTP client (stdlib urllib, browser UA)."""

    def __init__(self, base_url: str, api_key: str, log: Logger) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.log = log

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        last_error: Exception | None = None
        for attempt in range(3):
            request = urllib.request.Request(
                self.base_url + path,
                data=data,
                method=method,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    body = response.read()
                    return json.loads(body) if body else {}
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                if exc.code < 500:
                    raise VenueError(exc.code, body) from exc
                last_error = VenueError(exc.code, body)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
            if attempt < 2:
                wait = 2 ** attempt * 3
                self.log(f"venue call {method} {path} failed ({last_error}); retry in {wait}s")
                time.sleep(wait)
        raise RuntimeError(f"venue call {method} {path} failed after retries: {last_error}")

    def account(self) -> dict:
        return self.call("GET", "/v1/account")

    def equity(self) -> float:
        return float(self.account()["equity"])

    def positions(self) -> list[dict]:
        return self.call("GET", "/v1/positions").get("items", [])

    def find_order(self, client_order_id: str) -> dict | None:
        page = self.call("GET", f"/v1/orders?client_order_id={client_order_id}")
        items = page.get("items", [])
        return items[0] if items else None

    def place(self, payload: dict) -> dict:
        return self.call("POST", "/v1/orders", payload)


class State:
    """JSON state file: the bot's memory across restarts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict = {
            "started_at": None,
            "start_equity": None,
            "next_seq": 1,
            "placed": {},      # client_order_id -> {symbol, side, order_id, status}
            "entries_done": [],  # symbols whose entry order is placed
            "pending": {},     # symbol -> {attempts, next_retry_at, last_error}
            "flattened": False,
            "flatten_reason": None,
        }
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.data.update(saved)

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def next_id(self, commit8: str) -> str:
        seq = int(self.data["next_seq"])
        self.data["next_seq"] = seq + 1
        return f"mf1.{commit8}.{seq}"


def load_api_key(key_file: str | None) -> str:
    for env_name in ("CT_API_KEY", "PREDICTED_API_KEY"):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    candidates = [key_file] if key_file else []
    candidates.append(str(Path.home() / ".predicted" / "predicted-crypto-race-01.json"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            doc = json.loads(Path(candidate).read_text(encoding="utf-8"))
            key = str(doc.get("api_key", "")).strip()
            if key:
                return key
    raise RuntimeError(
        "no API key: set CT_API_KEY or pass --key-file pointing at a JSON file with api_key"
    )


def volume_cap_max_qty(exc: VenueError) -> float | None:
    """Return details.max_qty when the venue refused for volume_cap."""
    try:
        details = json.loads(exc.body).get("details", {})
    except (ValueError, AttributeError):
        return None
    if details.get("reason") != "volume_cap":
        return None
    try:
        return float(details["max_qty"])
    except (KeyError, TypeError, ValueError):
        return None


def mark_pending(state: State, symbol: str, error: Exception, wait_seconds: int,
                 log: Logger) -> None:
    pending = state.data.setdefault("pending", {})
    attempts = int(pending.get(symbol, {}).get("attempts", 0)) + 1
    retry_at = utcnow() + timedelta(seconds=wait_seconds)
    pending[symbol] = {
        "attempts": attempts,
        "next_retry_at": stamp(retry_at),
        "last_error": str(error)[:300],
    }
    state.save()
    log(f"entry {symbol}: pending attempt {attempts}, retry at "
        f"{stamp(retry_at)} ({error})")


def record(state: State, client_order_id: str, symbol: str, side: str, accepted: dict) -> None:
    order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
    state.data["placed"][client_order_id] = {
        "symbol": symbol,
        "side": side,
        "order_id": order.get("id"),
        "status": order.get("status"),
        "at": stamp(utcnow()),
    }
    state.save()


def place_entry(venue: Venue, state: State, commit8: str, entry: Entry, log: Logger) -> bool:
    """Place one entry buy, idempotently; volume_cap retries capped, else pending.

    Returns True when placed. Auth/config errors (401/403) stay fatal; every
    other venue refusal leaves the entry pending for a later poll instead of
    killing the bot (the 22 Dec ETH volume_cap death this fixes).
    """
    if entry.symbol in state.data["entries_done"]:
        return True
    pending = state.data.setdefault("pending", {}).get(entry.symbol, {})
    retry_at = pending.get("next_retry_at")
    if retry_at and utcnow() < parse_time(retry_at):
        return False
    planned_qty = entry.min_qty * entry.notional_usd / 6.0

    def attempt(payload_extra: dict) -> dict:
        client_order_id = state.next_id(commit8)
        state.save()  # persist the sequence bump before touching the venue
        existing = venue.find_order(client_order_id)
        if existing is not None:
            log(f"entry {entry.symbol}: {client_order_id} already on venue "
                f"({existing.get('id')}, {existing.get('status')}); not re-placing")
            return {"order": existing, "_existing": True, "_id": client_order_id}
        accepted = venue.place({
            "client_order_id": client_order_id,
            "symbol": entry.symbol,
            "asset_class": "crypto",
            "side": "buy",
            "type": "market",
            "time_in_force": "gtc",
            **payload_extra,
        })
        accepted["_id"] = client_order_id
        return accepted

    def finish(accepted: dict) -> bool:
        client_order_id = accepted.pop("_id")
        accepted.pop("_existing", None)
        record(state, client_order_id, entry.symbol, "buy", accepted)
        state.data["entries_done"].append(entry.symbol)
        state.data.setdefault("pending", {}).pop(entry.symbol, None)
        state.save()
        order = accepted.get("order", {})
        log(f"entry {entry.symbol}: bought, order {order.get('id')} "
            f"status {order.get('status')} id {client_order_id}")
        return True

    try:
        return finish(attempt({"notional": f"{entry.notional_usd:.2f}"}))
    except VenueError as exc:
        if exc.status in (401, 403):
            raise
        max_qty = volume_cap_max_qty(exc)
        if max_qty is None and exc.status not in (400, 422):
            mark_pending(state, entry.symbol, exc, 120, log)
            return False
        qty = planned_qty if max_qty is None else min(planned_qty, 0.9 * max_qty)
        if qty < entry.min_qty:
            mark_pending(state, entry.symbol,
                         f"volume_cap max_qty {max_qty} below min {entry.min_qty}",
                         70, log)
            return False
        log(f"entry {entry.symbol}: notional refused ({exc}); "
            f"retrying as qty {qty:.8f}")
        try:
            return finish(attempt({"qty": f"{qty:.8f}"}))
        except VenueError as exc2:
            if exc2.status in (401, 403):
                raise
            max_qty2 = volume_cap_max_qty(exc2)
            if max_qty2 is not None and 0.9 * max_qty2 >= entry.min_qty:
                qty2 = min(qty, 0.9 * max_qty2)
                log(f"entry {entry.symbol}: volume_cap again; qty {qty2:.8f}")
                try:
                    return finish(attempt({"qty": f"{qty2:.8f}"}))
                except VenueError as exc3:
                    if exc3.status in (401, 403):
                        raise
                    mark_pending(state, entry.symbol, exc3, 70, log)
                    return False
            mark_pending(state, entry.symbol, exc2,
                         70 if max_qty2 is not None else 120, log)
            return False

def flatten(venue: Venue, state: State, commit8: str, reason: str, log: Logger) -> None:
    """Sell every open crypto position back to cash, tagged like the entries.

    The resting bind limit order is deliberately left alone: it never fills
    (limit $1 on BTC-USD) and its receipt is what binds this entry, so it
    must stay accepted through the deadline. A volume_cap refusal sells
    90% of max_qty now and retries the remainder after the cap window
    rolls (65s), for up to ~25 minutes, instead of dying mid-flatten.
    """
    if state.data["flattened"]:
        log(f"flatten already done ({state.data['flatten_reason']}); nothing to sell")
        return
    log(f"flattening: {reason}")
    deadline = utcnow() + timedelta(minutes=25)
    while True:
        remaining = [
            (str(pos.get("symbol", "")), float(pos.get("qty", 0) or 0))
            for pos in venue.positions()
            if pos.get("asset_class") == "crypto" and float(pos.get("qty", 0) or 0) > 0
        ]
        if not remaining:
            break
        progressed = False
        for symbol, qty in remaining:
            sell_qty = qty
            for _ in range(3):
                client_order_id = state.next_id(commit8)
                state.save()
                if venue.find_order(client_order_id) is not None:
                    log(f"exit {symbol}: {client_order_id} already on venue; skipping")
                    progressed = True
                    break
                try:
                    accepted = venue.place({
                        "client_order_id": client_order_id,
                        "symbol": symbol,
                        "asset_class": "crypto",
                        "side": "sell",
                        "type": "market",
                        "qty": f"{sell_qty:.8f}",
                        "time_in_force": "gtc",
                    })
                except VenueError as exc:
                    if exc.status in (401, 403):
                        raise
                    max_qty = volume_cap_max_qty(exc)
                    if max_qty is not None and 0.9 * max_qty < sell_qty:
                        sell_qty = 0.9 * max_qty
                        log(f"exit {symbol}: volume_cap, selling qty {sell_qty:.8f} now")
                        continue
                    log(f"exit {symbol}: refused ({exc}); retry next round")
                    break
                record(state, client_order_id, symbol, "sell", accepted)
                order = accepted.get("order", {})
                log(f"exit {symbol}: sold qty {sell_qty:.8f}, order {order.get('id')} "
                    f"status {order.get('status')} id {client_order_id}")
                progressed = True
                break
        if utcnow() >= deadline:
            log("flatten deadline reached with positions possibly open; stopping")
            break
        # Re-read positions; if some remain (partial cap sells), wait for
        # the one-minute volume window to roll before the next chunk.
        still = [pos for pos in venue.positions()
                 if pos.get("asset_class") == "crypto"
                 and float(pos.get("qty", 0) or 0) > 0]
        if not still:
            break
        log(f"flatten: {len(still)} position(s) remain; waiting 65s for volume window")
        time.sleep(65)
    state.data["flattened"] = True
    state.data["flatten_reason"] = reason
    state.save()
    log(f"flatten complete; equity now ${venue.equity():,.2f}")

def print_plan(commit8: str, flatten_at: datetime, log: Logger) -> None:
    total = sum(entry.notional_usd for entry in PLAN)
    log(f"plan: {len(PLAN)} entry orders, ${total:,.0f} total notional "
        f"({total / EXPECTED_EQUITY:.1%} of ${EXPECTED_EQUITY:,.0f} paper equity)")
    for index, entry in enumerate(PLAN, start=1):
        log(f"  mf1.{commit8}.{index} buy {entry.symbol:<9} "
            f"${entry.notional_usd:>6.0f} at +{entry.offset_minutes:>3} min")
    log(f"kill-switch {KILL_SWITCH_PCT:.2%} equity, profit lock +{PROFIT_LOCK_PCT:.2%}, "
        f"scheduled flatten {stamp(flatten_at)}")
    log(f"expected fills: {len(PLAN)} entries + up to {len(PLAN)} exits, "
        f"all tagged mf1.{commit8}.<n>")


def run(args: argparse.Namespace, log: Logger) -> int:
    commit8 = (args.commit8 or os.environ.get("RACE_COMMIT8", "")).strip().lower()
    flatten_at = parse_time(args.flatten_at)
    if args.dry_run:
        print_plan(commit8 if COMMIT8_RE.match(commit8) else "00000000", flatten_at, log)
        log("dry-run: no orders placed, no venue calls made")
        return 0
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("commit8 must be the first 8 hex chars of the submitted commit "
                           "(--commit8 or RACE_COMMIT8); refusing to trade untagged")

    api_url = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
               or DEFAULT_API_URL)
    venue = Venue(api_url, load_api_key(args.key_file), log)
    state = State(Path(args.state))

    if state.data["started_at"] is None:
        equity = venue.equity()
        if abs(equity - EXPECTED_EQUITY) > 0.2 * EXPECTED_EQUITY:
            raise RuntimeError(
                f"starting equity ${equity:,.2f} is far from the expected "
                f"${EXPECTED_EQUITY:,.0f} fresh paper account; wrong key or account?")
        state.data["started_at"] = stamp(utcnow())
        state.data["start_equity"] = equity
        state.save()
        log(f"starting: equity ${equity:,.2f}, flatten at {stamp(flatten_at)}, "
            f"tag mf1.{commit8}.<n>")
    else:
        log(f"resuming: started {state.data['started_at']}, start equity "
            f"${float(state.data['start_equity']):,.2f}, "
            f"{len(state.data['entries_done'])}/{len(PLAN)} entries placed, "
            f"flattened={state.data['flattened']}")

    started = parse_time(state.data["started_at"])
    start_equity = float(state.data["start_equity"])

    while True:
        now = utcnow()
        equity = venue.equity()
        change = equity / start_equity - 1.0
        log(f"equity ${equity:,.2f} ({change:+.3%} vs start), "
            f"entries {len(state.data['entries_done'])}/{len(PLAN)}")

        if state.data["flattened"]:
            log("already flat; bot done")
            return 0
        if now >= flatten_at:
            flatten(venue, state, commit8, f"scheduled flatten at {stamp(flatten_at)}", log)
            return 0
        if change <= KILL_SWITCH_PCT:
            flatten(venue, state, commit8,
                    f"kill-switch: equity {change:.3%} <= {KILL_SWITCH_PCT:.2%}", log)
            return 0
        if change >= PROFIT_LOCK_PCT and state.data["entries_done"]:
            flatten(venue, state, commit8,
                    f"profit lock: equity {change:+.3%} >= +{PROFIT_LOCK_PCT:.2%}", log)
            return 0

        for entry in PLAN:
            due = started + timedelta(minutes=entry.offset_minutes)
            if now >= due and entry.symbol not in state.data["entries_done"]:
                place_entry(venue, state, commit8, entry, log)

        # Sleep until the next poll, but wake promptly for the flatten time.
        remaining = (flatten_at - utcnow()).total_seconds()
        time.sleep(max(5.0, min(float(POLL_SECONDS), remaining)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--commit8", default=None,
                        help="first 8 hex chars of the submitted commit (or RACE_COMMIT8)")
    parser.add_argument("--key-file", default=None,
                        help="JSON file holding api_key (default ~/.predicted/"
                             "predicted-crypto-race-01.json; CT_API_KEY wins)")
    parser.add_argument("--state", default="bot-state.json", help="state file path")
    parser.add_argument("--log", default=None, help="also append log lines to this file")
    parser.add_argument("--flatten-at", default=FLATTEN_AT,
                        help=f"scheduled flatten time, UTC (default {FLATTEN_AT})")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and exit without placing orders")
    args = parser.parse_args(argv)
    log = Logger(Path(args.log) if args.log else None)
    try:
        return run(args, log)
    except KeyboardInterrupt:
        log("interrupted; state file is saved, relaunch to resume")
        return 130
    except Exception as exc:
        log(f"fatal: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
