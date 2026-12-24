#!/usr/bin/env python3
"""
luxalgo_upstox_multi_tf_commodity.py  (3m + 5m + 15m in one process)
===================================================================
Commodity (MCX) Production Engine for Futures:
- Strategy 1: Trendline Breakouts (LuxAlgo "B" labels)
- Strategy 2: Support & Resistance Bounces (Mean Reversion)

Each timeframe holds its own independent position with its own risk settings.
Supports LONG and SHORT symmetrically.

Run one process per commodity:
    python luxalgo_upstox_multi_tf_commodity.py --commodity GOLD
    python luxalgo_upstox_multi_tf_commodity.py --commodity SILVER
    python luxalgo_upstox_multi_tf_commodity.py --commodity NATURALGAS
    python luxalgo_upstox_multi_tf_commodity.py --commodity CRUDEOIL
"""
from __future__ import annotations
import argparse
import csv
import gzip
import io
import json
import logging
import os
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo
import requests

IST = ZoneInfo("Asia/Kolkata")

MARKET_OPEN = dtime(9, 0)
MARKET_CLOSE = dtime(23, 30)
FORCE_EXIT_TIME = dtime(23, 15)
ENTRY_CUTOFF = dtime(23, 0)

BASE_URL = "https://api.upstox.com/v2"
V3_BASE = "https://api.upstox.com/v3"
MCX_CSV_URL = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.csv.gz"

STALE_GAP_SEC = 30
STALE_SAME_PX = 15

# Token is read only from the environment (UPSTOX_TOKEN). Never hardcode it.
UPSTOX_ACCESS_TOKEN = os.environ.get("UPSTOX_TOKEN", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("luxalgo_live_production_multi_commodity.log", encoding="utf-8")
    ]
)
logger = logging.getLogger("LuxMultiCommodity")


# ==========================================================================
# 1. LUXALGO INDICATOR ENGINE  (unchanged — verified correct)
# ==========================================================================
def evaluate_trendlines(candles: list[dict], length: int = 14, mult: float = 1.0) -> dict:
    """Signals are evaluated on the LAST candle of `candles`, which must be a CLOSED bar."""
    n = len(candles)
    empty = {
        "upper": None, "lower": None,
        "up_break": False, "dn_break": False,
        "support_bounce": False, "resistance_reject": False,
        "new_upper": False, "new_lower": False,
        "upper_origin": None, "lower_origin": None,
    }
    if n < (length * 2 + 1):
        return empty

    tr = [0.0] * n
    for i in range(n):
        c = candles[i]
        tr[i] = c["high"] - c["low"] if i == 0 else max(
            c["high"] - c["low"],
            abs(c["high"] - candles[i - 1]["close"]),
            abs(c["low"] - candles[i - 1]["close"]),
        )
    atr = [None] * n
    if n >= length:
        a = sum(tr[:length]) / length
        atr[length - 1] = a
        for i in range(length, n):
            a = (a * (length - 1) + tr[i]) / length
            atr[i] = a

    upper = lower = None
    slope_ph = slope_pl = 0.0
    upos = dnos = 0
    up_break = dn_break = False
    support_bounce = resistance_reject = False
    new_upper = new_lower = False
    upper_origin = lower_origin = None
    upper_now = lower_now = None

    for i in range(n):
        p = i - length
        ph = candles[p]["high"] if (p >= length and
            all(candles[k]["high"] <= candles[p]["high"] for k in range(p - length, p)) and
            all(candles[k]["high"] < candles[p]["high"] for k in range(p + 1, p + length + 1))) else None
        pl = candles[p]["low"] if (p >= length and
            all(candles[k]["low"] >= candles[p]["low"] for k in range(p - length, p)) and
            all(candles[k]["low"] > candles[p]["low"] for k in range(p + 1, p + length + 1))) else None

        s = (atr[i] / length * mult) if atr[i] is not None else None
        pivot_hi = ph is not None and s is not None
        pivot_lo = pl is not None and s is not None

        if pivot_hi:
            slope_ph, upper = s, ph
            if i == n - 1:
                new_upper = True
                upper_origin = {"time": candles[p]["time"], "price": ph, "slope": slope_ph}
        elif upper is not None:
            upper -= slope_ph

        if pivot_lo:
            slope_pl, lower = s, pl
            if i == n - 1:
                new_lower = True
                lower_origin = {"time": candles[p]["time"], "price": pl, "slope": slope_pl}
        elif lower is not None:
            lower += slope_pl

        upper_now = upper - slope_ph * length if upper is not None else None
        lower_now = lower + slope_pl * length if lower is not None else None

        c_open = candles[i]["open"]
        c_high = candles[i]["high"]
        c_low = candles[i]["low"]
        c_close = candles[i]["close"]

        up_prev, dn_prev = upos, dnos
        if pivot_hi:
            upos = 0
        elif upper_now is not None and c_close > upper_now:
            upos = 1
        if pivot_lo:
            dnos = 0
        elif lower_now is not None and c_close < lower_now:
            dnos = 1

        if i == n - 1:
            up_break = upos > up_prev
            dn_break = dnos > dn_prev
            current_atr = atr[i] if atr[i] is not None else 15.0
            tol = max(4.0, current_atr * 0.20)

            if lower_now is not None and dnos == 0:
                tested_support = c_low <= (lower_now + tol)
                closed_green_above = (c_close > lower_now) and (c_close > c_open)
                if tested_support and closed_green_above:
                    support_bounce = True

            if upper_now is not None and upos == 0:
                tested_resistance = c_high >= (upper_now - tol)
                closed_red_below = (c_close < upper_now) and (c_close < c_open)
                if tested_resistance and closed_red_below:
                    resistance_reject = True

    return {
        "upper": upper_now, "lower": lower_now,
        "up_break": up_break, "dn_break": dn_break,
        "support_bounce": support_bounce, "resistance_reject": resistance_reject,
        "new_upper": new_upper, "new_lower": new_lower,
        "upper_origin": upper_origin, "lower_origin": lower_origin,
    }


# ==========================================================================
# 2. UPSTOX API ADAPTER
# ==========================================================================
class UpstoxClient:
    def __init__(self, token: str, mode: str = "paper",
                 fill_timeout: int = 8, paper_slippage: float = 1.0):
        self.token = token
        self.mode = mode
        self.fill_timeout = fill_timeout
        self.paper_slippage = paper_slippage
        self.headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        self._spot_fail_count = 0

    # ---- V3 candle parsing ----
    def _fetch_candles_v3(self, url: str, label: str) -> dict:
        out: dict[datetime, dict] = {}
        try:
            r = requests.get(url, headers=self.headers, timeout=10)
            if r.status_code == 200:
                for c in r.json().get("data", {}).get("candles", []):
                    dt = datetime.fromisoformat(c[0])
                    if dt.tzinfo:
                        dt = dt.astimezone(IST).replace(tzinfo=None)
                    out[dt] = {
                        "time": dt, "open": float(c[1]), "high": float(c[2]),
                        "low": float(c[3]), "close": float(c[4]),
                    }
            else:
                logger.error(f"V3 fetch ({label}) HTTP {r.status_code}: {r.text[:200]}")
        except Exception as e:
            logger.error(f"V3 fetch ({label}) failed: {e}")
        return out

    def fetch_intraday_candles(self, instrument_key: str) -> dict:
        key = quote(instrument_key, safe="")
        return self._fetch_candles_v3(
            f"{V3_BASE}/historical-candle/intraday/{key}/minutes/1", "intraday-sync"
        )

    def fetch_warmup_candles(self, instrument_key: str, days_back: int = 8) -> list[dict]:
        key = quote(instrument_key, safe="")
        now = datetime.now(IST)
        to_date = now.strftime("%Y-%m-%d")
        from_date = (now - timedelta(days=days_back)).strftime("%Y-%m-%d")

        hist = self._fetch_candles_v3(
            f"{V3_BASE}/historical-candle/{key}/minutes/1/{to_date}/{from_date}", "historical"
        )
        intra = self._fetch_candles_v3(
            f"{V3_BASE}/historical-candle/intraday/{key}/minutes/1", "intraday"
        )

        merged = dict(hist)
        merged.update(intra)
        candles = [merged[k] for k in sorted(merged)]

        if candles:
            today_count = sum(1 for c in candles if c["time"].date() == now.date())
            logger.info(
                f"Loaded {len(candles)} 1-minute bars for pre-warming "
                f"(historical {len(hist)}, intraday {len(intra)}, today {today_count}). "
                f"Last bar: {candles[-1]['time'].strftime('%Y-%m-%d %H:%M')}"
            )
        return candles

    # ---- futures contract discovery ----
    def find_futures_contract(self, commodity: str) -> dict | None:
        """Return nearest-expiry MCX futures contract for `commodity`.
        Tries /v2/instruments/search first, falls back to the MCX CSV master."""
        result = self._find_via_search(commodity)
        if result:
            return result
        logger.warning("Search endpoint failed; falling back to MCX instruments CSV master…")
        return self._find_via_csv(commodity)

    def _find_via_search(self, commodity: str) -> dict | None:
        try:
            r = requests.get(
                f"{BASE_URL}/instruments/search",
                headers=self.headers,
                params={"query": commodity, "exchanges": "MCX", "segments": "COMM",
                        "instrument_types": "FUT", "records": 30},
                timeout=8,
            )
            if r.status_code != 200:
                logger.warning(f"Instrument search HTTP {r.status_code}: {r.text[:200]}")
                return None
            items = r.json().get("data", []) or []
            today = datetime.now(IST).strftime("%Y-%m-%d")
            candidates = []
            for it in items:
                if str(it.get("instrument_type", "")).upper() != "FUT":
                    continue
                name = (it.get("underlying_symbol") or it.get("name") or "").upper()
                if name != commodity.upper():
                    continue
                if str(it.get("expiry", "")) < today:
                    continue
                candidates.append(it)
            if not candidates:
                return None
            candidates.sort(key=lambda x: str(x.get("expiry")))
            c = candidates[0]
            return {
                "instrument_key": c["instrument_key"],
                "trading_symbol": c.get("trading_symbol") or c.get("tradingsymbol") or commodity,
                "expiry": c.get("expiry"),
                "lot_size": int(float(c.get("lot_size") or 1)),
                "tick_size": float(c.get("tick_size") or 1.0),
                "underlying_symbol": c.get("underlying_symbol") or name,
            }
        except Exception as e:
            logger.error(f"Instrument search error: {type(e).__name__}: {str(e)[:150]}")
            return None

    def _find_via_csv(self, commodity: str) -> dict | None:
        try:
            r = requests.get(MCX_CSV_URL, headers={"Accept": "*/*"}, timeout=20)
            if r.status_code != 200:
                logger.error(f"CSV fetch HTTP {r.status_code}")
                return None
            text = gzip.decompress(r.content).decode("utf-8")
            reader = csv.DictReader(io.StringIO(text))
            today = datetime.now(IST).strftime("%Y-%m-%d")
            candidates = []
            for row in reader:
                it = (row.get("instrument_type") or "").upper()
                if it != "FUT":
                    continue
                name = (row.get("underlying_symbol") or row.get("name") or "").upper()
                if name != commodity.upper():
                    continue
                exp = row.get("expiry") or ""
                if exp < today:
                    continue
                candidates.append(row)
            if not candidates:
                logger.error(f"No futures in CSV for '{commodity}'.")
                return None
            candidates.sort(key=lambda x: x["expiry"])
            c = candidates[0]
            return {
                "instrument_key": c["instrument_key"],
                "trading_symbol": c.get("trading_symbol") or c.get("tradingsymbol") or commodity,
                "expiry": c.get("expiry"),
                "lot_size": int(float(c.get("lot_size") or 1)),
                "tick_size": float(c.get("tick_size") or 1.0),
                "underlying_symbol": c.get("underlying_symbol") or c.get("name"),
            }
        except Exception as e:
            logger.error(f"CSV fallback error: {type(e).__name__}: {str(e)[:150]}")
            return None

    # ---- quote helpers ----
    def _spot_ok(self):
        if self._spot_fail_count > 0:
            logger.info(f"✅ Connection restored after {self._spot_fail_count} failed spot polls.")
            self._spot_fail_count = 0

    def _spot_failed(self, msg: str):
        self._spot_fail_count += 1
        if self._spot_fail_count == 1 or self._spot_fail_count % 10 == 0:
            logger.warning(f"{msg} (failed polls so far: {self._spot_fail_count})")

    def get_ltp(self, instrument_key: str) -> float | None:
        try:
            r = requests.get(f"{BASE_URL}/market-quote/ltp", headers=self.headers,
                             params={"instrument_key": instrument_key}, timeout=5)
            if r.status_code == 200:
                data = r.json().get("data", {})
                for v in data.values():
                    self._spot_ok()
                    return float(v["last_price"])
                self._spot_failed("LTP returned empty data")
            elif r.status_code == 401:
                self._spot_failed("LTP HTTP 401: access token invalid or expired")
            else:
                self._spot_failed(f"LTP HTTP {r.status_code}: {r.text[:200]}")
        except Exception as e:
            self._spot_failed(f"Network error in get_ltp: {type(e).__name__}: {str(e)[:150]}")
        return None

    def _order_details(self, order_id: str) -> dict | None:
        try:
            r = requests.get(f"{BASE_URL}/order/details", headers=self.headers,
                             params={"order_id": order_id}, timeout=5)
            if r.status_code == 200:
                return r.json().get("data") or None
            logger.warning(f"Order details HTTP {r.status_code}: {r.text[:200]}")
        except Exception as e:
            logger.warning(f"Order details error: {type(e).__name__}: {str(e)[:150]}")
        return None

    def _cancel_order(self, order_id: str):
        try:
            r = requests.delete(f"{BASE_URL}/order/cancel", headers=self.headers,
                                params={"order_id": order_id}, timeout=5)
            logger.info(f"Cancel order {order_id} -> HTTP {r.status_code}")
        except Exception as e:
            logger.warning(f"Cancel order error: {type(e).__name__}: {str(e)[:150]}")

    def _result_from_details(self, d: dict, qty: int, order_id: str) -> dict:
        filled = int(float(d.get("filled_quantity") or 0))
        avg = float(d.get("average_price") or 0.0)
        if filled >= qty:
            status = "SUCCESS"
        elif filled > 0:
            status = "PARTIAL"
        else:
            status = "FAILED"
        return {"status": status, "fill_price": avg, "filled_qty": min(filled, qty), "order_id": order_id}

    def _await_fill(self, order_id: str, qty: int) -> dict:
        deadline = time.time() + self.fill_timeout
        last = None
        terminal = False
        while time.time() < deadline:
            d = self._order_details(order_id)
            if d:
                last = d
                st = str(d.get("status", "")).lower()
                if st == "complete":
                    terminal = True
                    break
                if st in ("rejected", "cancelled"):
                    terminal = True
                    logger.error(f"❌ Order {order_id} {st}: {d.get('status_message')}")
                    break
            time.sleep(1.0)

        if last is None:
            logger.critical(f"Could not read status of order {order_id} at all.")
            return {"status": "UNKNOWN", "fill_price": 0.0, "filled_qty": 0, "order_id": order_id}

        if not terminal:
            logger.warning(f"Order {order_id} not filled within {self.fill_timeout}s "
                           f"(status: {last.get('status')}). Cancelling.")
            self._cancel_order(order_id)
            time.sleep(1.0)
            d = self._order_details(order_id)
            if d:
                last = d

        return self._result_from_details(last, qty, order_id)

    def place_order(self, instrument_key: str, side: str, qty: int,
                    tick_size: float, slippage_pct: float = 3.0, tag: str = "luxcomm") -> dict:
        """Limit order with slippage on the futures LTP, rounded to the contract tick."""
        if self.mode == "paper":
            ltp = self.get_ltp(instrument_key)
            if not ltp or ltp <= 0:
                logger.error(f"[PAPER] Cannot fill {side}: no LTP for {instrument_key}")
                return {"status": "FAILED", "fill_price": 0.0, "filled_qty": 0, "order_id": None}
            adj = (1 + self.paper_slippage / 100.0) if side == "BUY" else (1 - self.paper_slippage / 100.0)
            raw = ltp * adj
            fill = round(round(raw / tick_size) * tick_size, 2)
            fill = max(tick_size, fill)
            logger.info(f"[PAPER] {side} {qty} of {instrument_key} @ ~₹{fill:.2f} (LTP {ltp:.2f})")
            return {"status": "SUCCESS", "fill_price": fill, "filled_qty": qty, "order_id": "PAPER_ORDER"}

        ltp = self.get_ltp(instrument_key)
        if not ltp or ltp <= 0:
            logger.error(f"Cannot place order: no LTP for {instrument_key}")
            return {"status": "FAILED", "fill_price": 0.0, "filled_qty": 0, "order_id": None}

        factor = (1 + slippage_pct / 100.0) if side == "BUY" else (1 - slippage_pct / 100.0)
        raw_px = ltp * factor
        limit_price = round(round(raw_px / tick_size) * tick_size, 2)
        limit_price = max(tick_size, limit_price)

        payload = {
            "quantity": qty, "product": "D", "validity": "DAY",
            "price": limit_price, "tag": tag, "instrument_token": instrument_key,
            "order_type": "LIMIT", "transaction_type": side,
            "disclosed_quantity": 0, "trigger_price": 0.0, "is_amo": False,
        }
        try:
            r = requests.post(f"{BASE_URL}/order/place", headers=self.headers,
                              json=payload, timeout=8)
            res = r.json()
            logger.info(f"Upstox Order API Response [{r.status_code}]: {res}")

            if r.status_code == 200 and res.get("status") == "success":
                order_id = res.get("data", {}).get("order_id")
                if not order_id:
                    logger.critical("Order accepted but no order_id returned.")
                    return {"status": "UNKNOWN", "fill_price": 0.0, "filled_qty": 0, "order_id": None}
                out = self._await_fill(order_id, qty)
                if out["status"] in ("SUCCESS", "PARTIAL") and out["fill_price"] <= 0:
                    out["fill_price"] = self.get_ltp(instrument_key) or limit_price
                return out

            errors = res.get("errors", [])
            err_msg = errors[0].get("message") if errors else res.get("message", "Unknown error")
            logger.error(f"❌ Order Rejected by Upstox: {err_msg}")
        except requests.exceptions.ReadTimeout:
            logger.critical("Order request timed out after sending: order state UNKNOWN.")
            return {"status": "UNKNOWN", "fill_price": 0.0, "filled_qty": 0, "order_id": None}
        except Exception as e:
            logger.error(f"❌ Live order exception: {e}")

        return {"status": "FAILED", "fill_price": 0.0, "filled_qty": 0, "order_id": None}


# ==========================================================================
# 3. RESAMPLER
# ==========================================================================
class Resampler:
    def __init__(self, interval_sec: int, raw_candles: list[dict]):
        self.interval_sec = interval_sec
        self.last_tick: datetime | None = None
        self.bar_max_gap = 0.0
        self.bar_bad_feed = False
        self.candles: list[dict] = self._group(raw_candles)

    def _group(self, raw: list[dict]) -> list[dict]:
        step = self.interval_sec
        grouped: dict = {}
        for c in raw:
            dt = c["time"]
            anchor = dt.replace(hour=9, minute=0, second=0, microsecond=0)
            if dt < anchor:
                continue
            slot = int((dt - anchor).total_seconds() // step)
            grouped.setdefault((dt.date(), slot),
                               (anchor + timedelta(seconds=slot * step), []))[1].append(c)

        out = []
        for _, (slot_start, grp) in sorted(grouped.items(), key=lambda x: x[0]):
            grp.sort(key=lambda x: x["time"])
            out.append({
                "time": slot_start,
                "open": grp[0]["open"],
                "high": max(x["high"] for x in grp),
                "low": min(x["low"] for x in grp),
                "close": grp[-1]["close"],
            })
        return out

    @staticmethod
    def _new_bar(slot_start: datetime, price: float) -> dict:
        return {"time": slot_start, "open": price, "high": price, "low": price, "close": price}

    def replace_closed(self, raw: list[dict], completed: dict, official_last: bool):
        # FIX #4: explicit guard
        if not self.candles:
            return
        forming = self.candles[-1]
        closed = [b for b in self._group(raw) if b["time"] < forming["time"]]
        if not official_last:
            closed = [b for b in closed if b["time"] != completed["time"]]
            closed.append(completed)
            closed.sort(key=lambda b: b["time"])
        self.candles = closed + [forming]

    def on_tick(self, dt: datetime, price: float | None, feed_ok: bool = True) -> dict | None:
        dt = dt.replace(tzinfo=None)
        anchor = dt.replace(hour=9, minute=0, second=0, microsecond=0)
        slot = int((dt - anchor).total_seconds() // self.interval_sec)
        slot_start = anchor + timedelta(seconds=slot * self.interval_sec)

        if price is None:
            if not self.candles:
                return None
            price = self.candles[-1]["close"]

        gap = (dt - self.last_tick).total_seconds() if self.last_tick else 0.0
        self.last_tick = dt
        if not feed_ok:
            self.bar_bad_feed = True

        if not self.candles:
            self.candles.append(self._new_bar(slot_start, price))
            self.bar_max_gap = 0.0
            self.bar_bad_feed = not feed_ok
            return None

        last = self.candles[-1]
        if slot_start != last["time"]:
            completed = dict(last)
            completed["stale"] = max(self.bar_max_gap, gap) > STALE_GAP_SEC or self.bar_bad_feed
            self.candles.append(self._new_bar(slot_start, price))
            self.bar_max_gap = 0.0
            self.bar_bad_feed = not feed_ok
            return completed

        self.bar_max_gap = max(self.bar_max_gap, gap)
        if feed_ok:
            last["high"] = max(last["high"], price)
            last["low"] = min(last["low"], price)
            last["close"] = price
        return None


# ==========================================================================
# 4. MULTI-TIMEFRAME ENGINE
# ==========================================================================
DEFAULT_CFG = {
    3:  {"sl": 0.6, "be_at": 0.3, "trail_at": 0.4, "giveback": 20.0},
    5:  {"sl": 0.8, "be_at": 0.4, "trail_at": 0.6, "giveback": 22.0},
    15: {"sl": 1.0, "be_at": 0.5, "trail_at": 0.7, "giveback": 25.0},
}
# % SLs above are calibrated for futures price levels. Override:
#   --sl 3=0.5,5=0.8,15=1.2 --be-at 3=0.25,5=0.4,15=0.6 --trail-at ... --giveback ...


def parse_map(text: str | None, name: str) -> dict[int, float]:
    out: dict[int, float] = {}
    if not text:
        return out
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            k, v = part.split("=")
            out[int(k)] = float(v)
        except ValueError:
            raise SystemExit(f"Bad value for --{name}: '{part}' (use e.g. 3=0.5,5=0.8)")
    return out


class MultiEngine:
    def __init__(self, args):
        self.args = args
        self.tfs: list[int] = args.intervals
        self.cfg = {tf: dict(DEFAULT_CFG.get(tf, DEFAULT_CFG[5])) for tf in self.tfs}
        for flag, key in (("sl", "sl"), ("be_at", "be_at"),
                          ("trail_at", "trail_at"), ("giveback", "giveback")):
            for tf, val in parse_map(getattr(args, flag), flag.replace("_", "-")).items():
                if tf in self.cfg:
                    self.cfg[tf][key] = val

        self.client = UpstoxClient(token=args.token, mode=args.mode,
                                   fill_timeout=args.fill_timeout,
                                   paper_slippage=args.paper_slippage)

        # FIX #8: per-commodity state files so multiple instances don't collide
        self.state_file = Path(f"bot_state_{args.commodity.lower()}.json")
        self.signal_log = Path(f"signal_log_{args.commodity.lower()}.csv")

        contract = self.client.find_futures_contract(args.commodity)
        if not contract:
            raise SystemExit(
                f"Could not resolve an MCX futures contract for '{args.commodity}'. "
                f"Try: GOLD, SILVER, CRUDEOIL, NATURALGAS, COPPER, ZINC, ALUMINIUM, LEAD, NICKEL."
            )
        self.instrument_key = contract["instrument_key"]
        self.symbol = contract["trading_symbol"]
        self.lot_size = contract["lot_size"]
        self.tick_size = contract["tick_size"]
        logger.info(f"Resolved contract: {self.symbol} | key {self.instrument_key} | "
                    f"expiry {contract['expiry']} | lot {self.lot_size} | tick {self.tick_size}")

        raw_warmup = self._load_warmup()
        self.base_raw = {c["time"]: c for c in raw_warmup}
        self._last_spot: float | None = None
        self._same_px = 0
        self.quote_stale = False
        self.resamplers = {tf: Resampler(tf * 60, raw_warmup) for tf in self.tfs}
        self.state = self._load_state()
        self.next_exit_try = {tf: 0.0 for tf in self.tfs}

    def _load_warmup(self) -> list[dict]:
        for attempt in range(1, 4):
            raw = self.client.fetch_warmup_candles(self.instrument_key, days_back=8)
            if raw:
                return raw
            logger.warning(f"Warm-up attempt {attempt}/3 returned no data.")
            time.sleep(3)
        logger.error("Warm-up failed: indicators need live bars before they can signal.")
        return []

    def _fresh_state(self, today: str) -> dict:
        return {
            "date": today,
            "commodity": self.args.commodity,
            "instrument_key": self.instrument_key,
            "positions": {str(tf): None for tf in self.tfs},
            "trades_today": {str(tf): 0 for tf in self.tfs},
        }

    def _load_state(self) -> dict:
        today = str(datetime.now(IST).date())
        state = None
        if self.state_file.exists():
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    state = json.load(f)
            except Exception:
                state = None
        if not isinstance(state, dict):
            return self._fresh_state(today)

        state.setdefault("positions", {})
        state.setdefault("trades_today", {})
        for tf in self.tfs:
            state["positions"].setdefault(str(tf), None)
            state["trades_today"].setdefault(str(tf), 0)
        if state.get("date") != today or state.get("commodity") != self.args.commodity:
            state["trades_today"] = {str(tf): 0 for tf in self.tfs}
            state["date"] = today
            state["commodity"] = self.args.commodity

        # FIX #6: validate restored positions
        for tf in self.tfs:
            p = state["positions"].get(str(tf))
            if not p:
                continue
            logger.warning(
                f"⚠️ [{tf}m] Resuming OPEN position: {p.get('symbol')} {p.get('side')} "
                f"qty {p.get('qty')} entry ₹{p.get('entry')} SL ₹{p.get('current_sl')}. "
                f"Verify against your broker."
            )
            entry, sl, side = p.get("entry", 0), p.get("current_sl", 0), p.get("side")
            if side == "BUY" and sl > entry:
                logger.critical(f"⚠️ [{tf}m] Resumed LONG but SL ({sl}) > entry ({entry}). Invalid SL.")
            elif side == "SELL" and sl < entry:
                logger.critical(f"⚠️ [{tf}m] Resumed SHORT but SL ({sl}) < entry ({entry}). Invalid SL.")
        return state

    def _save_state(self):
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2)

    def _log_signal_row(self, row: dict):
        try:
            new = not self.signal_log.exists()
            with open(self.signal_log, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=list(row.keys()))
                if new:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            logger.warning(f"Signal log write failed: {e}")

    def _roll_date(self, now: datetime):
        today = str(now.date())
        if self.state.get("date") != today:
            logger.info(f"New trading day {today}: resetting trades_today.")
            self.state["date"] = today
            self.state["trades_today"] = {str(tf): 0 for tf in self.tfs}
            self._save_state()

    def _halt(self, msg: str):
        logger.critical(f"🛑 HALTING BOT: {msg}")
        logger.critical("Check your Upstox app (orders + positions) before restarting. "
                        "State file keeps every recorded position.")
        self._save_state()
        sys.exit(2)

    def _pos(self, tf: int) -> dict | None:
        return self.state["positions"].get(str(tf))

    def _open_tfs(self) -> list[int]:
        return [tf for tf in self.tfs if self._pos(tf)]

    # ------------------------------------------------------------------
    def run(self):
        logger.info(f"=== COMMODITY MULTI-TIMEFRAME BOT STARTED [{self.args.mode.upper()}] ===")
        logger.info(f"Commodity: {self.args.commodity} | Contract: {self.symbol} | "
                    f"Lots per TF: {self.args.lots} (contract lot size {self.lot_size})")
        logger.info("Strategies: BREAKOUTS + SUPPORT/RESISTANCE BOUNCES (LONG & SHORT)")
        for tf in self.tfs:
            c = self.cfg[tf]
            logger.info(f"[{tf}m] SL {c['sl']}% | BE +{c['be_at']}% | Trail +{c['trail_at']}% "
                        f"(giveback {c['giveback']}%) | Lookback {self.args.length}")
        logger.info("Each timeframe holds its own position independently.")

        last_heartbeat = time.time()

        while True:
            try:
                now = datetime.now(IST)
                t_now = now.time()

                if not (MARKET_OPEN <= t_now <= MARKET_CLOSE):
                    time.sleep(5)
                    continue

                self._roll_date(now)

                if t_now >= FORCE_EXIT_TIME and self._open_tfs():
                    for tf in self._open_tfs():
                        self.exit_trade(tf, "Market Close Force Exit")
                    time.sleep(2.0)
                    continue

                spot = self.client.get_ltp(self.instrument_key)
                if spot is None:
                    if self._open_tfs():
                        self.manage_positions()
                    time.sleep(2)
                    continue

                if self._last_spot is not None and spot == self._last_spot:
                    self._same_px += 1
                else:
                    self._same_px = 0
                self._last_spot = spot
                stale_now = self._same_px >= STALE_SAME_PX
                if stale_now and not self.quote_stale:
                    logger.warning(f"⚠️ Quote frozen at ₹{spot:.2f} for {self._same_px} polls: "
                                   f"ignoring for bar building and blocking new entries.")
                elif self.quote_stale and not stale_now:
                    logger.info("✅ Quote moving again.")
                self.quote_stale = stale_now

                if time.time() - last_heartbeat >= 30:
                    parts = []
                    for tf in self.tfs:
                        p = self._pos(tf)
                        parts.append(
                            f"{tf}m: {p['side']} {p['symbol']} x{p['qty']} SL ₹{p['current_sl']:.2f}"
                            if p else f"{tf}m: flat"
                        )
                    logger.info(f"💓 [HEARTBEAT] {self.symbol}: ₹{spot:.2f}"
                                f"{' (STALE)' if self.quote_stale else ''} | "
                                f"{now.strftime('%H:%M:%S')} | " + " | ".join(parts))
                    last_heartbeat = time.time()

                if self._open_tfs():
                    self.manage_positions()

                completions: dict[int, dict] = {}
                for tf in self.tfs:
                    completed = self.resamplers[tf].on_tick(
                        now, None if self.quote_stale else spot, feed_ok=not self.quote_stale)
                    if completed and completed["time"].date() == now.date():
                        completions[tf] = completed

                if completions:
                    self.sync_official(completions)
                    for tf, polled in completions.items():
                        rs = self.resamplers[tf]
                        bar = rs.candles[-2] if len(rs.candles) >= 2 else polled
                        if bar["time"] != polled["time"]:
                            bar = polled
                        logger.info(
                            f"[{tf}m] Closed bar [{bar['time'].strftime('%H:%M')}]: "
                            f"O: {bar['open']:.2f} H: {bar['high']:.2f} "
                            f"L: {bar['low']:.2f} C: {bar['close']:.2f}"
                            f"{' (polled)' if bar is polled else ''}"
                        )
                        self.process_signal(tf, bar, now)

                time.sleep(3.0)

            except KeyboardInterrupt:
                logger.info("Bot stopped by user.")
                break
            except SystemExit:
                raise
            except Exception as e:
                logger.error(f"Runtime loop error: {e}")
                time.sleep(2)

    def sync_official(self, completions: dict[int, dict]):
        needed = {
            tf: c["time"] + timedelta(seconds=self.resamplers[tf].interval_sec) - timedelta(minutes=1)
            for tf, c in completions.items()
        }
        deadline = time.time() + self.args.sync_wait
        official: dict = {}
        while True:
            intra = self.client.fetch_intraday_candles(self.instrument_key)
            if intra:
                official = intra
            if official and all(n in official for n in needed.values()):
                break
            if time.time() >= deadline:
                break
            if self._open_tfs():
                self.manage_positions()
            time.sleep(1.0)

        if not official:
            logger.warning("Official candle sync failed; using polled bars this round.")
            return
        merged = dict(self.base_raw)
        merged.update(official)
        raw = [merged[k] for k in sorted(merged)]
        for tf, polled in completions.items():
            ok = needed[tf] in official
            if not ok:
                logger.warning(f"[{tf}m] Official candle for [{polled['time'].strftime('%H:%M')}] not published yet; "
                               f"using polled bar for it.")
            self.resamplers[tf].replace_closed(raw, polled, official_last=ok)

    def manage_positions(self):
        px = self.client.get_ltp(self.instrument_key)
        for tf in list(self._open_tfs()):
            self.manage_position(tf, px)

    # FIX #2: side-aware SL/BE/trail/exit
    def manage_position(self, tf: int, px: float | None):
        pos = self._pos(tf)
        if not pos or not px:
            return
        cfg = self.cfg[tf]
        is_long = pos["side"] == "BUY"

        if is_long:
            if px > pos["peak"]:
                pos["peak"] = px
            gain = (pos["peak"] / pos["entry"]) - 1.0
        else:
            if px < pos["peak"]:
                pos["peak"] = px           # peak = trough for shorts
            gain = 1.0 - (pos["peak"] / pos["entry"])

        # Breakeven
        if gain >= cfg["be_at"] / 100.0:
            if is_long and pos["current_sl"] < pos["entry"]:
                pos["current_sl"] = pos["entry"]
                logger.info(f"🛡️ [{tf}m] Stop moved to Breakeven @ ₹{pos['entry']:.2f}")
            elif (not is_long) and pos["current_sl"] > pos["entry"]:
                pos["current_sl"] = pos["entry"]
                logger.info(f"🛡️ [{tf}m] Stop moved to Breakeven @ ₹{pos['entry']:.2f}")

        # Trailing
        if gain >= cfg["trail_at"] / 100.0:
            profit = abs(pos["peak"] - pos["entry"])
            if is_long:
                trail = pos["peak"] - profit * cfg["giveback"] / 100.0
                if trail > pos["current_sl"]:
                    pos["current_sl"] = trail
                    logger.info(f"📈 [{tf}m] Trailing SL raised to ₹{pos['current_sl']:.2f}")
            else:
                trail = pos["peak"] + profit * cfg["giveback"] / 100.0
                if trail < pos["current_sl"]:
                    pos["current_sl"] = trail
                    logger.info(f"📉 [{tf}m] Trailing SL lowered to ₹{pos['current_sl']:.2f}")

        # Exit trigger
        hit = (px <= pos["current_sl"]) if is_long else (px >= pos["current_sl"])
        if hit:
            self.exit_trade(
                tf,
                f"Stop-Loss Hit ({pos['side']} px ₹{px:.2f} vs SL ₹{pos['current_sl']:.2f})"
            )
            return

        self._save_state()

    def process_signal(self, tf: int, candle: dict, now: datetime):
        resampler = self.resamplers[tf]
        closed = resampler.candles[:-1]
        if not closed or closed[-1]["time"] != candle["time"]:
            logger.error(f"[{tf}m] Closed-bar mismatch; skipping signal evaluation for this bar.")
            return

        res = evaluate_trendlines(closed, length=self.args.length, mult=1.0)

        if res["new_upper"]:
            orig = res["upper_origin"]
            logger.info(f"🟦 [{tf}m] NEW UPPER RESISTANCE from {orig['time'].strftime('%H:%M')} "
                        f"@ ₹{orig['price']:.2f} | Current: ₹{res['upper']:.2f}")
        if res["new_lower"]:
            orig = res["lower_origin"]
            logger.info(f"🟥 [{tf}m] NEW LOWER SUPPORT from {orig['time'].strftime('%H:%M')} "
                        f"@ ₹{orig['price']:.2f} | Current: ₹{res['lower']:.2f}")

        if self._pos(tf) is not None:
            return

        side = None
        trigger_type = None
        if res["up_break"]:
            side, trigger_type = "BUY", "RESISTANCE BREAKOUT ('B')"
        elif res["support_bounce"]:
            side, trigger_type = "BUY", "SUPPORT BOUNCE (GREEN LINE)"
        elif res["dn_break"]:
            side, trigger_type = "SELL", "SUPPORT BREAKDOWN ('B')"
        elif res["resistance_reject"]:
            side, trigger_type = "SELL", "RESISTANCE REJECTION (RED LINE)"

        if not side:
            return

        if self.quote_stale:
            logger.warning(f"[{tf}m] {side} via {trigger_type} ignored: quote is frozen.")
            return
        if candle.get("stale"):
            logger.warning(f"[{tf}m] {side} via {trigger_type} ignored: bar was built across a data gap.")
            return
        if not (MARKET_OPEN <= now.time() < ENTRY_CUTOFF):
            logger.info(f"[{tf}m] {side} via {trigger_type} ignored: outside entry window ({now.time()})")
            return

        qty = self.args.lots  # Upstox commodity quantity = number of lots
        logger.info(f"🚀 [{tf}m] SIGNAL: {side} via {trigger_type} | {self.symbol} | qty {qty}")
        order = self.client.place_order(
            self.instrument_key, side, qty, self.tick_size,
            slippage_pct=3.0, tag=f"lux{tf}m"
        )

        if order["status"] == "UNKNOWN":
            self._halt(f"[{tf}m] {side} order state unknown for {self.symbol} "
                       f"(order_id={order.get('order_id')}).")

        if order["status"] in ("SUCCESS", "PARTIAL"):
            fill_px = order["fill_price"]
            filled_qty = int(order.get("filled_qty") or qty)
            if order["status"] == "PARTIAL":
                logger.warning(f"[{tf}m] Partial entry fill: {filled_qty}/{qty}. "
                               f"Managing filled qty only.")

            # FIX #3: side-aware initial SL
            sl_pct = self.cfg[tf]["sl"] / 100.0
            init_sl = fill_px * (1.0 - sl_pct) if side == "BUY" else fill_px * (1.0 + sl_pct)

            self.state["positions"][str(tf)] = {
                "timeframe": tf,
                "instrument_key": self.instrument_key,
                "symbol": self.symbol,
                "side": side,
                "trigger_type": trigger_type,
                "entry": fill_px,
                "qty": filled_qty,
                "current_sl": init_sl,
                "peak": fill_px,
            }
            self.state["trades_today"][str(tf)] += 1
            self._save_state()
            logger.info(f"🎯 [{tf}m] OPENED {side} {self.symbol} x{filled_qty} @ ₹{fill_px:.2f} | "
                        f"SL ₹{init_sl:.2f}")

            self._log_signal_row({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "commodity": self.args.commodity,
                "symbol": self.symbol,
                "timeframe": tf,
                "side": side,
                "trigger": trigger_type,
                "entry": fill_px,
                "initial_sl": init_sl,
                "qty": filled_qty,
                "status": order["status"],
            })
        else:
            logger.error(f"❌ [{tf}m] Entry failed for {self.symbol}.")

    # FIX #1, #5: correct exit side + clear on full partial
    def exit_trade(self, tf: int, reason: str):
        pos = self._pos(tf)
        if not pos:
            return
        if pos["qty"] <= 0:
            self.state["positions"][str(tf)] = None
            self._save_state()
            return
        if time.time() < self.next_exit_try[tf]:
            return

        exit_side = "BUY" if pos["side"] == "SELL" else "SELL"
        logger.info(f"<== [{tf}m] EXITING: {pos['symbol']} | {exit_side} {pos['qty']} | {reason}")

        for attempt, slip in enumerate((3.0, 6.0, 10.0), start=1):
            res = self.client.place_order(
                pos["instrument_key"], exit_side, pos["qty"],
                self.tick_size, slippage_pct=slip, tag=f"lux{tf}m"
            )
            status = res["status"]

            if status == "UNKNOWN":
                self._halt(f"[{tf}m] {exit_side} order state unknown for {pos['symbol']} "
                           f"(order_id={res.get('order_id')}).")

            if status == "SUCCESS":
                logger.info(f"[{tf}m] Closed {pos['symbol']} @ ₹{res['fill_price']:.2f} "
                            f"(was {pos['side']} x{pos['qty']} @ ₹{pos['entry']:.2f})")
                self.state["positions"][str(tf)] = None
                self._save_state()
                return

            if status == "PARTIAL":
                filled = int(res.get("filled_qty") or 0)
                pos["qty"] -= filled
                if pos["qty"] <= 0:
                    logger.info(f"[{tf}m] Fully closed via partial fills.")
                    self.state["positions"][str(tf)] = None
                    self._save_state()
                    return
                self._save_state()
                logger.warning(f"[{tf}m] Partial exit ({filled}); {pos['qty']} remaining.")
                continue

            logger.error(f"[{tf}m] Exit attempt {attempt}/3 for {pos['symbol']} not filled.")

        self.next_exit_try[tf] = time.time() + 5
        logger.error(f"❌ [{tf}m] EXIT NOT CONFIRMED for {pos['symbol']} (qty {pos['qty']}). "
                     f"Position kept in state, will retry. CHECK YOUR BROKER APP.")


# ==========================================================================
# 5. CLI
# ==========================================================================
def main():
    parser = argparse.ArgumentParser(
        description="LuxAlgo Multi-Timeframe Commodity (MCX Futures): Breaks & Bounces (LONG + SHORT)"
    )
    parser.add_argument("--commodity", default="GOLD",
                        help="MCX commodity symbol (GOLD, SILVER, CRUDEOIL, NATURALGAS, COPPER, ...)")
    parser.add_argument("--lots", type=int, default=1,
                        help="Lots per timeframe position (multiplied by contract lot_size)")
    parser.add_argument("--intervals", default="3,5,15",
                        help="Comma-separated candle intervals in minutes (default 3,5,15)")
    parser.add_argument("--length", type=int, default=14, help="Pivot lookback (14)")
    parser.add_argument("--mode", default="paper", choices=["paper", "live"],
                        help="paper (default) or live")
    parser.add_argument("--sl", default=None,
                        help="Initial SL %% per TF, e.g. 3=0.6,5=0.8,15=1.0")
    parser.add_argument("--be-at", dest="be_at", default=None,
                        help="Breakeven trigger %% per TF")
    parser.add_argument("--trail-at", dest="trail_at", default=None,
                        help="Trail start %% per TF")
    parser.add_argument("--giveback", default=None,
                        help="Trail giveback %% per TF")
    parser.add_argument("--fill-timeout", type=int, default=8,
                        help="Seconds to wait for an order fill")
    parser.add_argument("--sync-wait", dest="sync_wait", type=float, default=20.0,
                        help="Max seconds to wait for the official 1-min candle after bar close")
    parser.add_argument("--paper-slippage", dest="paper_slippage", type=float, default=1.0,
                        help="Adverse slippage %% applied to paper fills")
    parser.add_argument("--token",
                        default=UPSTOX_ACCESS_TOKEN,
                        help="Upstox access token (env: UPSTOX_TOKEN)")

    args = parser.parse_args()
    try:
        args.intervals = sorted({int(x) for x in args.intervals.split(",") if x.strip()})
    except ValueError:
        parser.error("--intervals must look like 3,5,15")
    if not args.intervals:
        parser.error("No intervals given.")
    if not args.token:
        parser.error("No Upstox token. Set UPSTOX_TOKEN env var or pass --token.")

    engine = MultiEngine(args)
    engine.run()


if __name__ == "__main__":
    main()