#!/usr/bin/env python3
"""Theta Harvest — defined-risk options bot for predicted-options-all-week-01.

Strategy (sized for MPPM gamma=10, where variance is taxed ~5x):
  * Sell small iron condors (bull put spread + bear call spread, single-leg
    orders) on SPY/QQQ, short strikes ~2.2% out of the money, $5 wings,
    1 contract per leg, expiry just after the race deadline.
  * Long wings are bought before shorts are sold, so risk is defined at
    every instant; no naked shorts, no stock/crypto/forex/prediction fills.
  * Total max loss across open condors is capped near 2.5% of equity, so a
    worst-case week is a small, bounded drawdown rather than a ruin split.
  * Take profit when a spread's mark decays to 45% of its entry credit;
    stop out at 2.3x credit. Flatten everything on the final session.
  * One condor per session gives 4 option fills a day (>=10 gate, >=1 US
    listed fill for the NYSE grid); extra condors open only if the fill
    pace falls behind. A tiny Deribit ETH option round-trip is the last
    resort if US fills somehow never land.

predicted.gg serves no quotes: spot comes from Yahoo's chart endpoint,
spread marks from the positions endpoint, and fills happen at the venue
bid/ask inside predicted.gg (spread >10% of mid is refused server-side).

Env: CT_API_KEY, RACE_COMMIT8 (required); PREDICTED_API_URL / CT_API_URL,
DRY_RUN=1, ONCE=1, POLL_INTERVAL_SEC, BOT_STATE_FILE (optional).
Every race order is tagged client_order_id="mf1.<commit8>.<n>".
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "theta-harvest-options-bot"
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_FROM = datetime(2027, 1, 4, 20, 15, tzinfo=timezone.utc)  # 15:15 ET
SESSION_DATES = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
                 date(2026, 12, 31), date(2027, 1, 4)]
EXPIRY_CANDIDATES = [date(2027, 1, 8), date(2027, 1, 15)]
UNDERLYINGS = ["SPY", "QQQ", "IWM"]
WING_WIDTH = {"SPY": 5.0, "QQQ": 5.0, "IWM": 4.0}
OTM_FRAC = 0.022
MAX_LOSS_FRAC = 0.025
MAX_OPEN_CONDORS = 3
TAKE_PROFIT_FRAC = 0.45
STOP_FRAC = 2.3
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# ---------------------------------------------------------------- transport
def http_json(url: str, api_key: str = "", payload: Any = None,
              timeout: int = 30) -> tuple[int, Any]:
    """JSON over curl when available (whole-body reads), else urllib.

    A single attempt only: order POSTs are never silently retried here.
    """
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None if payload is None else json.dumps(payload).encode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    if shutil.which("curl"):
        cmd = ["curl", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}"]
        for name, value in headers.items():
            cmd += ["-H", f"{name}: {value}"]
        if data is not None:
            cmd += ["-X", "POST", "--data-binary", "@-"]
        proc = subprocess.run(cmd + [url], input=data, capture_output=True,
                              timeout=timeout + 15)
        if proc.returncode != 0:
            raise URLError(f"curl rc={proc.returncode}: "
                           f"{proc.stderr.decode(errors='replace')[:200]}")
        body, _, code = proc.stdout.rpartition(b"\n")
        return int(code or 0), _parse(body)
    req = Request(url, data=data, headers=headers,
                  method="POST" if data is not None else "GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, _parse(resp.read())
    except HTTPError as exc:
        return exc.code, _parse(exc.read())


def _parse(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return {"raw": body.decode("utf-8", errors="replace")[:400]}


class Api:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def get(self, path: str) -> Any:
        code, doc = http_json(self.base + path, self.key)
        if code >= 400:
            raise RuntimeError(f"GET {path} -> {code}: {str(doc)[:200]}")
        return doc

    def post_order(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return http_json(self.base + "/v1/orders", self.key, payload)


# ------------------------------------------------------------------- helpers
def occ_symbol(underlying: str, expiry: date, kind: str, strike: float) -> str:
    return (f"{underlying}{expiry:%y%m%d}{'C' if kind == 'call' else 'P'}"
            f"{int(round(strike * 1000)):08d}")


def et_now(now: datetime) -> datetime:
    """Race week is EST (UTC-5); no DST boundary inside the window."""
    return now - timedelta(hours=5)


def in_session(now: datetime) -> bool:
    et = et_now(now)
    return (et.date() in SESSION_DATES
            and dtime(9, 35) <= et.time() <= dtime(15, 55))


def spot_price(underlying: str) -> float | None:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{underlying}"
           "?interval=1d&range=5d")
    try:
        code, doc = http_json(url, timeout=20)
        meta = doc["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        return price if math.isfinite(price) and price > 0 else None
    except Exception as exc:  # quote source is best-effort
        print(f"spot {underlying} unavailable: {exc}", file=sys.stderr)
        return None


def fnum(item: dict[str, Any], *names: str) -> float | None:
    for name in names:
        raw = item.get(name)
        if raw is not None:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                return value
    return None


# ---------------------------------------------------------------------- bot
class Bot:
    def __init__(self) -> None:
        self.api = Api(os.environ.get("PREDICTED_API_URL")
                       or os.environ.get("CT_API_URL")
                       or "https://api.predicted.gg",
                       os.environ.get("CT_API_KEY", "").strip())
        if not self.api.key:
            raise RuntimeError("CT_API_KEY is required")
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not COMMIT8_RE.match(self.commit8):
            raise RuntimeError("RACE_COMMIT8 must be 8 hex chars")
        self.dry_run = os.environ.get("DRY_RUN", "") == "1"
        self.state_path = Path(os.environ.get("BOT_STATE_FILE",
                                              ".bot_state.json"))
        self.state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text())
            if isinstance(state, dict):
                return state
        except (OSError, ValueError):
            pass
        return {"seq": int(time.time()), "fills_est": 0, "spreads": [],
                "condor_dates": [], "start_equity": None, "deribit": None}

    def save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def log(self, msg: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{stamp}] {msg}", flush=True)

    # ------------------------------------------------------------- orders
    def place(self, symbol: str, side: str, qty: str = "1") -> bool:
        self.state["seq"] += 1
        client_id = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": client_id, "symbol": symbol,
                   "asset_class": "option", "side": side, "type": "market",
                   "qty": qty, "time_in_force": "day"}
        if self.dry_run:
            self.log(f"DRY_RUN would {side} {qty} {symbol} id={client_id}")
            return True
        code, doc = self.api.post_order(payload)
        order = doc.get("order", {}) if isinstance(doc, dict) else {}
        status = str(order.get("status", ""))
        filled = fnum(order, "filled_qty") or 0.0
        ok = code < 400 and status not in ("rejected", "cancelled", "expired")
        self.log(f"{side} {qty} {symbol} id={client_id} http={code} "
                 f"status={status or '?'} filled={filled}")
        if ok:
            self.state["fills_est"] = int(self.state.get("fills_est", 0)) + 1
            price = fnum(order, "filled_avg_price", "avg_fill_price",
                         "fill_price", "price")
            if price:
                self.state.setdefault("fill_prices", {})[symbol] = price
        else:
            self.log(f"  refused: {str(doc)[:240]}")
        self.save()
        return ok

    # ------------------------------------------------------------ account
    def snapshot(self) -> tuple[float, dict[str, dict[str, Any]]]:
        account = self.api.get("/v1/account")
        equity = fnum(account, "equity") or 0.0
        if equity <= 0:
            raise RuntimeError("account equity unavailable")
        if not self.state.get("start_equity"):
            self.state["start_equity"] = equity
        doc = self.api.get("/v1/positions")
        items = doc.get("items", []) if isinstance(doc, dict) else []
        positions = {str(it["symbol"]): it for it in items if it.get("symbol")}
        return equity, positions

    def tradable(self, symbol: str) -> bool:
        try:
            doc = self.api.get(f"/v1/instruments/{quote(symbol, safe='')}")
        except RuntimeError:
            return False
        if not isinstance(doc, dict) or doc.get("symbol") != symbol:
            return False
        # `tradable` reads false outside the US session even for live
        # contracts, so existence + active + not close-only is the gate;
        # the order endpoint itself refuses anything untradeable.
        return doc.get("status") == "active" and not doc.get("close_only")

    # ------------------------------------------------------------- spreads
    def spread_mark(self, spread: dict[str, Any],
                    positions: dict[str, dict[str, Any]]) -> float | None:
        short = positions.get(spread["short"], {})
        long_ = positions.get(spread["long"], {})
        short_mark = fnum(short, "mark_price", "mark", "current_price")
        long_mark = fnum(long_, "mark_price", "mark", "current_price")
        if short_mark is None or long_mark is None:
            return None
        return short_mark - long_mark

    def spread_credit(self, spread: dict[str, Any],
                      positions: dict[str, dict[str, Any]]) -> float:
        if spread.get("credit"):
            return float(spread["credit"])
        prices = self.state.get("fill_prices", {})
        short_px = prices.get(spread["short"]) or fnum(
            positions.get(spread["short"], {}),
            "avg_entry_price", "average_entry_price", "cost_basis_price")
        long_px = prices.get(spread["long"]) or fnum(
            positions.get(spread["long"], {}),
            "avg_entry_price", "average_entry_price", "cost_basis_price")
        if short_px and long_px and short_px > long_px:
            spread["credit"] = round(short_px - long_px, 4)
        else:
            spread["credit"] = round(spread["width"] * 0.20, 4)  # estimate
        return float(spread["credit"])

    def close_spread(self, spread: dict[str, Any], why: str) -> None:
        self.log(f"closing {spread['kind']} spread {spread['short']}/"
                 f"{spread['long']} ({why})")
        # Buy back the short first: the long wing alone is harmless.
        if not spread.get("close_short_done") and self.place(spread["short"], "buy"):
            spread["close_short_done"] = True
        if not spread.get("close_long_done") and self.place(spread["long"], "sell"):
            spread["close_long_done"] = True
        if spread.get("close_short_done") and spread.get("close_long_done"):
            spread["status"] = "closed"
        self.save()

    def open_spread_legs(self, spread: dict[str, Any]) -> None:
        """Buy the wing before selling the short: always defined risk."""
        if not spread.get("long_done"):
            spread["long_done"] = self.place(spread["long"], "buy")
            self.save()
        if spread.get("long_done") and not spread.get("short_done"):
            spread["short_done"] = self.place(spread["short"], "sell")
            self.save()
        if spread.get("long_done") and spread.get("short_done"):
            spread["status"] = "open"
            self.save()

    def plan_condor(self, underlying: str) -> list[dict[str, Any]] | None:
        spot = spot_price(underlying)
        if spot is None:
            return None
        width = WING_WIDTH[underlying]
        for expiry in EXPIRY_CANDIDATES:
            put_short = math.floor(spot * (1 - OTM_FRAC))
            call_short = math.ceil(spot * (1 + OTM_FRAC))
            legs = {
                "put": (occ_symbol(underlying, expiry, "put", put_short),
                        occ_symbol(underlying, expiry, "put", put_short - width)),
                "call": (occ_symbol(underlying, expiry, "call", call_short),
                         occ_symbol(underlying, expiry, "call", call_short + width)),
            }
            symbols = [s for pair in legs.values() for s in pair]
            if self.dry_run or all(self.tradable(s) for s in symbols):
                self.log(f"plan {underlying} spot={spot:.2f} expiry={expiry} "
                         f"put {legs['put'][0]}/{legs['put'][1]} "
                         f"call {legs['call'][0]}/{legs['call'][1]}")
                return [{"kind": kind, "underlying": underlying,
                         "expiry": expiry.isoformat(), "short": pair[0],
                         "long": pair[1], "width": width, "status": "opening",
                         "long_done": False, "short_done": False,
                         "credit": None}
                        for kind, pair in legs.items()]
        self.log(f"no tradable {underlying} condor strikes found")
        return None

    # ------------------------------------------------------------- deribit
    def deribit_fill_fallback(self, now: datetime) -> None:
        """Last resort for the >=10 fills gate: tiny ETH option round-trip."""
        if now < datetime(2027, 1, 4, 18, 0, tzinfo=timezone.utc):
            return
        held = self.state.get("deribit")
        if held:  # sell what the fallback bought last cycle
            if self.place(held["symbol"], "sell", held["qty"]):
                self.state["deribit"] = None
                self.save()
            return
        if int(self.state.get("fills_est", 0)) >= 10:
            return
        url = ("https://www.deribit.com/api/v2/public/get_instruments"
               "?currency=ETH&kind=option&expired=false")
        try:
            code, doc = http_json(url, timeout=20)
            instruments = doc.get("result", []) if code == 200 else []
        except Exception:
            instruments = []
        candidates = [i for i in instruments
                      if "_USDC-" in str(i.get("instrument_name", ""))
                      and int(i.get("expiration_timestamp", 0))
                      > int(DEADLINE.timestamp() * 1000)]
        for inst in sorted(candidates,
                           key=lambda i: i.get("expiration_timestamp", 0))[:40]:
            name = str(inst["instrument_name"])
            try:
                code, tick = http_json(
                    "https://www.deribit.com/api/v2/public/ticker"
                    f"?instrument_name={quote(name, safe='')}", timeout=20)
                result = tick.get("result", {}) if code == 200 else {}
                bid, ask = result.get("best_bid_price"), result.get("best_ask_price")
                if not bid or not ask or float(ask) <= 0:
                    continue
                mid = (float(bid) + float(ask)) / 2
                if mid <= 0 or (float(ask) - float(bid)) / mid > 0.05:
                    continue
            except Exception:
                continue
            if self.place(name, "buy", "0.1"):
                self.state["deribit"] = {"symbol": name, "qty": "0.1"}
                self.save()
            return

    # ---------------------------------------------------------------- cycle
    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        equity, positions = self.snapshot()
        fills = int(self.state.get("fills_est", 0))
        self.log(f"equity={equity:.2f} positions={len(positions)} "
                 f"fills_est={fills} dry_run={self.dry_run}")
        spreads = [s for s in self.state.get("spreads", [])
                   if s.get("status") in ("opening", "open", "closing")]
        # Reconcile: a spread whose legs vanished was closed/settled.
        for spread in spreads:
            if (spread["status"] == "open"
                    and spread["short"] not in positions
                    and spread["long"] not in positions
                    and not self.dry_run):
                spread["status"] = "closed"
        spreads = [s for s in spreads if s["status"] != "closed"]

        if now >= DEADLINE:
            self.log("deadline reached; no further orders")
            return

        if in_session(now) or self.dry_run:
            start = float(self.state.get("start_equity") or equity)
            # Finish any half-opened spread before anything else.
            for spread in spreads:
                if spread["status"] == "opening":
                    self.open_spread_legs(spread)
            # Manage open spreads: final flatten, drawdown guard, TP/SL.
            for spread in spreads:
                if spread["status"] != "open":
                    continue
                mark = self.spread_mark(spread, positions)
                credit = self.spread_credit(spread, positions)
                if now >= FLATTEN_FROM:
                    self.close_spread(spread, "final flatten")
                elif equity < 0.95 * start:
                    self.close_spread(spread, "drawdown guard -5%")
                elif mark is not None and mark <= TAKE_PROFIT_FRAC * credit:
                    self.close_spread(spread, f"take profit mark={mark:.2f} "
                                              f"credit={credit:.2f}")
                elif mark is not None and mark >= STOP_FRAC * credit:
                    self.close_spread(spread, f"stop mark={mark:.2f} "
                                              f"credit={credit:.2f}")
            spreads = [s for s in spreads if s["status"] != "closed"]

            # Open a fresh condor when pace/risk/session allow.
            et_today = et_now(now).date()
            sessions_left = sum(1 for d in SESSION_DATES if d >= et_today)
            fills_needed = max(0, 12 - fills)
            condors_today = self.state.get("condor_dates", []).count(
                et_today.isoformat())
            pace_ok = condors_today == 0 or fills_needed > 4 * (sessions_left - 1)
            open_condors = len({(s["underlying"], s["expiry"]) for s in spreads})
            max_loss = sum((s["width"] - (s.get("credit") or s["width"] * 0.2))
                           * 100 for s in spreads)
            risk_ok = max_loss + 2 * 400 <= MAX_LOSS_FRAC * equity
            after_open = et_now(now).time() >= dtime(10, 0) or self.dry_run
            if (now < FLATTEN_FROM and equity >= 0.97 * start and pace_ok
                    and risk_ok and after_open
                    and open_condors < MAX_OPEN_CONDORS
                    and not any(s["status"] == "opening" for s in spreads)):
                used = {s["underlying"] for s in spreads}
                for underlying in UNDERLYINGS:
                    if underlying in used and condors_today:
                        continue
                    plan = self.plan_condor(underlying)
                    if plan:
                        self.state.setdefault("spreads", []).extend(plan)
                        self.state.setdefault("condor_dates", []).append(
                            et_today.isoformat())
                        self.save()
                        for spread in plan:
                            self.open_spread_legs(spread)
                        break
        self.deribit_fill_fallback(now)
        self.save()


def main() -> int:
    bot = Bot()
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "600")))
    once = os.environ.get("ONCE", "") == "1" or bot.dry_run
    bot.log(f"Theta Harvest starting (dry_run={bot.dry_run}, poll={poll}s, "
            f"deadline={DEADLINE.isoformat()})")
    while True:
        try:
            bot.cycle()
        except Exception as exc:
            print(f"cycle error: {exc}", file=sys.stderr, flush=True)
        if once or datetime.now(timezone.utc) >= DEADLINE:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
