#!/usr/bin/env python3
"""
Undercurrent Radar — the "buyer resource" ranker. Runs on the Pi (own
timer), reads what the other scanners already publish, and produces one
ranked shortlist of names where MULTIPLE independent bullish signals
converge — the thing no single existing tab does.

WHY THESE SIGNALS (grounded in the research)
  * Insider CLUSTER buying — 3+ distinct insiders buying on the open
    market in a compressed window — has repeatedly beaten solitary
    insider buys (~2x the excess return) and the market by ~5-6%/yr
    (Lakonishok-Lee; Cohen-Malloy-Pomorski). No existing tab detects
    clusters; this is the core new edge.
  * Proximity to the 52-week high is a dominant forward-return predictor
    (George & Hwang) that subsumes plain momentum.
  * Convergence — a name lit up by several INDEPENDENT signals at once
    (insider + value + congress + momentum + analysts) — is stronger
    than any one factor alone.

WHAT IT DOES
  1. Loads stocks.json (value signal/score/analysts), universe.json
     (price/discount for the full market), insider_trades.json, and
     congress.json — all already published by the other scanners.
  2. Detects insider clusters (distinct open-market buyers per ticker in
     a recent window) and recent congressional buys.
  3. Scores every candidate by how many independent signals converge,
     ranks them, and for the top N fetches real 1-day / 1-week / 1-month
     returns from Yahoo Finance via price_feed.py (same source the sector and
     backtest scanners already use).
  4. Publishes radar.json via the shared, self-healing scanner_git
     publisher.

HONEST LIMITATIONS
  - It ranks by convergence of signals, NOT by any proven alpha model —
    it's a research shortlist, not advice. Insider/congress filings lag
    the actual trade (up to ~45 days), so "recent" means recently
    disclosed, not necessarily recently traded.
  - Returns are point-to-point price changes (no dividends), from
    Yahoo daily closes — a quick read, not a backtest.
"""

import os
import sys
import json
import time
import tempfile
import logging
from datetime import datetime, timezone, timedelta

import requests

import price_feed
import scanner_git

REPO_DIR = os.environ.get("REPO_DIR", "").strip()

INSIDER_WINDOW_DAYS = 45   # Form 4 filings lag the trade; window for a "recent" cluster
CONGRESS_WINDOW_DAYS = 60  # STOCK Act allows up to 45 days to file; a bit more slack
TOP_N = 40                 # how many top picks to fetch returns for + publish

FINNHUB_KEY = os.environ.get("FINNHUB_API_KEY", "").strip()  # for the earnings calendar
EARNINGS_WINDOW_DAYS = 21  # look this far ahead for an upcoming earnings catalyst
MAX_TECHNICALS_AGE_DAYS = 3  # older than this and Early Movers would be stale
EM_TOP_N = 30              # how many Early Movers to publish

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("radar_scanner")


def _load(name):
    path = os.path.join(REPO_DIR, name) if REPO_DIR else os.path.join("output", name)
    try:
        with open(path) as f:
            return json.load(f)
    except Exception as e:
        log.warning(f"Couldn't load {name} ({e}) — its signals will be skipped this run")
        return {}


def _parse_date(s):
    """Handles both the insider ISO dates (2026-07-29) and the congress
    US dates (07/29/2026)."""
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def build_insider_clusters(insider, today):
    """ticker -> {distinct open-market buyers, names, lastDate, buyShares,
    sellShares, sellers} within the recent window.

    Share totals let the ranker DOLLAR-WEIGHT the signal (shares x current
    price) instead of merely counting buyers — so a handful of token lots
    (CHCO: 4 buyers, 444 shares, ~$64k) no longer scores like a genuine
    multi-million-dollar conviction cluster (CLBK: ~$5.2M). Concurrent
    selling in the same window is captured too, so it can be netted out.
    The insider feed rarely reports a reliable per-share price, so the
    ranker approximates dollars from shares x the current market price."""
    cutoff = today - timedelta(days=INSIDER_WINDOW_DAYS)
    by = {}
    for t in insider.get("trades", []):
        if (t.get("type") or "").lower() != "purchase":
            continue
        d = _parse_date(t.get("transactionDate"))
        if not d or d < cutoff:
            continue
        tk = t.get("ticker")
        if not tk:
            continue
        e = by.setdefault(tk, {"buyers": set(), "last": None,
                               "buyShares": 0.0, "sellShares": 0.0, "sellers": set()})
        e["buyers"].add(t.get("insiderName") or "?")
        e["buyShares"] += t.get("shares") or 0
        if e["last"] is None or d > e["last"]:
            e["last"] = d
    # Second pass: attach sells ONLY for tickers that already have a buy, so
    # sell-only names never become radar candidates but a net seller among the
    # buyers can still be detected and penalized.
    for t in insider.get("trades", []):
        ty = (t.get("type") or "").lower()
        if "sale" not in ty and "sell" not in ty:
            continue
        d = _parse_date(t.get("transactionDate"))
        if not d or d < cutoff:
            continue
        e = by.get(t.get("ticker"))
        if e is None:
            continue
        e["sellShares"] += t.get("shares") or 0
        e["sellers"].add(t.get("insiderName") or "?")
    return {tk: {"count": len(v["buyers"]), "names": sorted(v["buyers"])[:6],
                 "lastDate": v["last"].isoformat() if v["last"] else None,
                 "buyShares": round(v["buyShares"]), "sellShares": round(v["sellShares"]),
                 "sellers": len(v["sellers"])}
            for tk, v in by.items()}


def build_congress_buys(congress, today):
    cutoff = today - timedelta(days=CONGRESS_WINDOW_DAYS)
    by = {}
    for t in congress.get("trades", []):
        if "purchase" not in (t.get("type") or "").lower():
            continue
        d = _parse_date(t.get("transactionDate")) or _parse_date(t.get("filedDate"))
        if not d or d < cutoff:
            continue
        tk = t.get("ticker")
        if not tk:
            continue
        e = by.setdefault(tk, {"pols": set(), "last": None})
        e["pols"].add(t.get("politician") or "?")
        if e["last"] is None or d > e["last"]:
            e["last"] = d
    return {tk: {"count": len(v["pols"]),
                 "lastDate": v["last"].isoformat() if v["last"] else None}
            for tk, v in by.items()}


def fetch_returns(ticker):
    """1-day / 1-week / 1-month price returns from daily closes.
    Returns None on failure rather than guessing."""
    try:
        bars = price_feed.fetch_daily(ticker, 45, max_stale_days=10).bars
    except price_feed.PriceFeedDown:
        raise
    except Exception as e:
        log.warning(f"Returns fetch failed for {ticker} ({e})")
        return None
    closes = [b[1] for b in bars]
    if len(closes) < 2:
        return None

    def ret(n):
        if len(closes) > n:
            return round((closes[-1] / closes[-1 - n] - 1) * 100, 2)
        return None

    return {"ret1d": ret(1), "ret1w": ret(5), "ret1m": ret(21), "returnsAsOf": bars[-1][0]}


def score_and_rank(stocks, universe, clusters, congress_buys):
    """Convergence score per candidate. Weights are simple and auditable;
    the app shows which signals fired, so the ranking is explainable."""
    sidx = {s["ticker"]: s for s in stocks.get("stocks", []) if s.get("ticker")}
    uidx = {s["ticker"]: s for s in universe.get("stocks", []) if s.get("ticker")}

    # Candidate pool: any name with a real conviction signal (insider buy,
    # value Buy/Accumulate, or congressional buy). Momentum & analysts are
    # scoring boosts, not pool sources, so the list stays conviction-driven.
    pool = set(clusters) | set(congress_buys)
    pool |= {t for t, s in sidx.items() if s.get("signal") in ("BUY", "ACCUMULATE")}

    picks = []
    for tk in pool:
        s = sidx.get(tk) or uidx.get(tk) or {}
        score = 0.0
        signals = []

        # Each signal contributes a BOUNDED amount, so no single one can
        # crown a pick on its own. The real driver is BREADTH — a name lit
        # up by several INDEPENDENT signals ranks far above one big signal.
        cl = clusters.get(tk)
        if cl:
            n = cl["count"]
            # Breadth tier: a cluster (3+) is the strongest single signal,
            # still capped ~30 so even a 16-buyer cluster can't outweigh broad
            # convergence.
            base = (20 + min(n - 3, 10)) if n >= 3 else 14 if n == 2 else 8
            # Dollar-weight it. Approximate the money committed as
            # shares x current price. Token lots get heavily discounted; a real
            # multi-million-dollar commitment keeps the full tier. Concurrent
            # selling is netted out, and a net seller guts the signal to ~zero.
            price = s.get("price") or 0
            net_usd = (cl.get("buyShares", 0) - cl.get("sellShares", 0)) * price
            if price <= 0:
                factor = 1.0            # no price to weight against — don't penalize
            elif net_usd <= 0:
                factor = 0.1            # insiders were net sellers this window
            else:
                factor = min(max(net_usd / 1_000_000, 0.2), 1.0)  # $1M+ -> full tier
            score += base * factor
            usd_txt = ("" if price <= 0 or net_usd <= 0
                       else f" · ~${net_usd / 1e6:.1f}M" if net_usd >= 1e6
                       else f" · ~${round(net_usd / 1e3)}k")
            net_txt = " (net selling)" if price > 0 and net_usd <= 0 and cl.get("sellShares") else ""
            label = (f"{n} insider buyer{'s' if n != 1 else ''}"
                     + (" — cluster" if n >= 3 else "") + usd_txt + net_txt)
            signals.append({"kind": "insider", "label": label})

        vsig = s.get("signal") if s.get("signal") in ("BUY", "ACCUMULATE") else None
        if vsig == "BUY":
            score += 20
            signals.append({"kind": "value", "label": "Buy signal"})
        elif vsig == "ACCUMULATE":
            score += 12
            signals.append({"kind": "value", "label": "Accumulate"})

        conv = s.get("score")
        if isinstance(conv, (int, float)):
            score += conv / 100 * 10  # a modifier on the value thesis, not its own signal

        cg = congress_buys.get(tk)
        if cg:
            score += min(12 + 3 * (cg["count"] - 1), 18)
            signals.append({"kind": "congress",
                            "label": f"{cg['count']} congress buy{'s' if cg['count'] != 1 else ''}"})

        disc = (uidx.get(tk) or s).get("discount")
        if isinstance(disc, (int, float)):
            offpct = round(disc * 100)
            if disc <= 0.05:
                score += 12
                signals.append({"kind": "momentum", "label": f"{offpct}% below 52-wk high"})
            elif disc <= 0.15:
                score += 7
                signals.append({"kind": "momentum", "label": f"{offpct}% below 52-wk high"})

        # Analyst lean only counts as an INDEPENDENT signal when there's no
        # value Buy/Accumulate — that signal is itself computed from positive
        # analyst sentiment, so counting both would double-count and inflate
        # every value name's breadth.
        if not vsig:
            rec = s.get("recTotal") or 0
            if rec:
                buys = (s.get("strongBuy") or 0) + (s.get("buy") or 0)
                sells = (s.get("sell") or 0) + (s.get("strongSell") or 0)
                if buys - sells > 0:
                    score += 8
                    signals.append({"kind": "analyst", "label": f"{buys} buy / {sells} sell"})

        # Breadth bonus: the more DISTINCT signals converge, the bigger the
        # boost. This is what makes a 4-signal name beat a lone big cluster.
        score += max(0, len(signals) - 1) * 18

        picks.append({
            "ticker": tk,
            "sector": s.get("sector"),
            "price": s.get("price"),
            "pe": s.get("pe"),
            "cap": s.get("cap"),
            "radarScore": round(score, 1),
            "signalCount": len(signals),
            "signals": signals,
            "insiderCluster": cl,
            "congress": cg,
            "valueSignal": vsig,
            "convictionScore": conv if isinstance(conv, (int, float)) else None,
            "discount": disc if isinstance(disc, (int, float)) else None,
        })

    picks.sort(key=lambda p: (p["radarScore"], p["signalCount"]), reverse=True)
    return picks


def _atomic_dump(path, payload, **json_kwargs):
    """Write JSON atomically (temp file in the same dir + fsync + os.replace),
    so a crash or SIGTERM mid-write can never leave a truncated radar.json for
    the app to choke on — the same hardening applied to the market scanner."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, **json_kwargs)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fetch_earnings_days(today):
    """{ticker: days_until_earnings} for the next EARNINGS_WINDOW_DAYS, from
    Finnhub's bulk earnings calendar (one call covers the whole market)."""
    if not FINNHUB_KEY:
        log.warning("FINNHUB_API_KEY not set — Early Movers will skip the earnings catalyst")
        return {}
    to = today + timedelta(days=EARNINGS_WINDOW_DAYS)
    try:
        r = requests.get("https://finnhub.io/api/v1/calendar/earnings",
                         params={"from": today.isoformat(), "to": to.isoformat(), "token": FINNHUB_KEY},
                         timeout=25)
        r.raise_for_status()
        cal = (r.json() or {}).get("earningsCalendar") or []
    except Exception as e:
        log.warning(f"Earnings calendar fetch failed ({e})")
        return {}
    out = {}
    for e in cal:
        tk = e.get("symbol")
        d = _parse_date(e.get("date"))
        if not tk or not d:
            continue
        days = (d - today).days
        if days < 0:
            continue
        if tk not in out or days < out[tk]:
            out[tk] = days
    return out


def compute_early_movers(technicals, universe, stocks, clusters, congress_buys, earnings_days):
    """Rank names that are STARTING to move: emerging technical momentum, an
    imminent catalyst, and standing conviction, converging on one name.

    This is NOT a predictor — it can't know an earnings surprise's direction. It
    surfaces coiled setups with better-than-average odds; it will miss moves and
    fire false positives. Scores are bounded and the firing signals are shown so
    the ranking stays auditable. Candidates must already be moving up (price
    above a 50-day MA with momentum) to qualify — a downtrend with insider buys
    is a value idea for the Radar, not an early mover.
    """
    tech = technicals.get("byTicker") or {}
    uidx = {s["ticker"]: s for s in universe.get("stocks", []) if s.get("ticker")}
    sidx = {s["ticker"]: s for s in stocks.get("stocks", []) if s.get("ticker")}
    movers = []
    for tk, t in tech.items():
        price = t.get("price") or (uidx.get(tk) or {}).get("price")
        sma50, sma200, rsi = t.get("sma50"), t.get("sma200"), t.get("rsi")
        rs, macd_bull, vol_up = t.get("rsRank"), t.get("macdBull"), t.get("volTrendUp")
        if not price or not sma50:
            continue
        uptrend = bool(sma200 and sma50 > sma200)
        above50 = price >= sma50
        has_rs = isinstance(rs, (int, float))
        # GATE: must actually be moving up to be an "early mover".
        if not (above50 and (macd_bull or (has_rs and rs >= 70))):
            continue
        disc = (uidx.get(tk) or {}).get("discount")
        score, signals = 0.0, []

        # --- A. Momentum emerging (the core) ---
        if uptrend:
            score += 10
        if above50:
            score += 6
        if macd_bull:
            score += 8
            signals.append("MACD bullish")
        if isinstance(rsi, (int, float)):
            if 50 <= rsi <= 68:
                score += 8
                signals.append(f"RSI {round(rsi)} building")
            elif rsi > 72:
                score -= 8
                signals.append(f"RSI {round(rsi)} overbought")
        if vol_up:
            score += 6
            signals.append("volume expanding")
        if has_rs:
            if rs >= 80:
                score += 12
                signals.append(f"RS {rs}")
            elif rs >= 65:
                score += 6
                signals.append(f"RS {rs}")
        if isinstance(disc, (int, float)):
            if 0.02 <= disc <= 0.15 and (not isinstance(rsi, (int, float)) or rsi < 70):
                score += 10
                signals.append(f"{round(disc * 100)}% below high — coiled")
            elif disc < 0.005:
                score -= 4  # right at the high; may already be extended
        if (uptrend and above50 and macd_bull and isinstance(rsi, (int, float)) and 50 <= rsi <= 68
                and isinstance(disc, (int, float)) and disc <= 0.15):
            score += 15
            signals.append("emerging leadership")

        # --- B. Catalyst proximity ---
        days = earnings_days.get(tk)
        if days is not None:
            if days <= 7:
                score += 10
                signals.append(f"earnings in {days}d")
            elif days <= 14:
                score += 6
                signals.append(f"earnings in {days}d")
            elif days <= 21:
                score += 3

        # --- C. Conviction convergence ---
        cl = clusters.get(tk)
        if cl:
            net_usd = (cl.get("buyShares", 0) - cl.get("sellShares", 0)) * price
            if net_usd > 0:
                score += min(6 + net_usd / 1_000_000 * 6, 14)
                signals.append(f"{cl['count']} insider buyer{'s' if cl['count'] != 1 else ''}")
        cg = congress_buys.get(tk)
        if cg:
            score += 6
            signals.append(f"{cg['count']} congress buy{'s' if cg['count'] != 1 else ''}")
        s = sidx.get(tk)
        if s and s.get("signal") == "BUY":
            score += 8
            signals.append("value Buy")
        elif s and s.get("signal") == "ACCUMULATE":
            score += 4
            signals.append("Accumulate")

        movers.append({
            "ticker": tk, "sector": (uidx.get(tk) or {}).get("sector"), "price": price,
            "emScore": round(score, 1), "rsRank": rs if has_rs else None, "rsi": rsi,
            "uptrend": uptrend, "earningsInDays": days,
            "signalCount": len(signals), "signals": signals,
        })
    movers.sort(key=lambda m: (m["emScore"], m["signalCount"]), reverse=True)
    return movers[:EM_TOP_N]


def technicals_fresh(technicals):
    """True if technicals has names in it and was computed in the last few days."""
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(technicals["generatedAt"])
    except (KeyError, TypeError, ValueError):
        return False
    return bool(technicals.get("byTicker")) and age <= timedelta(days=MAX_TECHNICALS_AGE_DAYS)


def main():
    if not REPO_DIR:
        log.warning("REPO_DIR not set — reading/writing ./output")

    today = datetime.now(timezone.utc).date()
    stocks = _load("stocks.json")
    universe = _load("universe.json")
    insider = _load("insider_trades.json")
    congress = _load("congress.json")

    clusters = build_insider_clusters(insider, today)
    congress_buys = build_congress_buys(congress, today)
    log.info(f"Insider clusters: {sum(1 for c in clusters.values() if c['count'] >= 3)} names with 3+ buyers, "
             f"{len(clusters)} with any recent buy; congress buys on {len(congress_buys)} names")

    picks = score_and_rank(stocks, universe, clusters, congress_buys)
    top = picks[:TOP_N]
    log.info(f"Radar: {len(picks)} candidates; fetching returns for top {len(top)}")
    for p in top:
        try:
            r = fetch_returns(p["ticker"])
        except price_feed.PriceFeedDown as e:
            log.error(f"Price feed is down ({e}) — publishing picks without the remaining returns")
            break
        if r:
            p.update(r)
        time.sleep(0.4)  # be polite to the free endpoint

    payload = {"generatedAt": datetime.now(timezone.utc).isoformat(), "count": len(top), "picks": top}
    out_dir = REPO_DIR if REPO_DIR else "output"
    if not REPO_DIR:
        os.makedirs("output", exist_ok=True)
    _atomic_dump(os.path.join(out_dir, "radar.json"), payload, separators=(",", ":"))
    log.info(f"Wrote radar.json — {len(top)} picks")

    # --- Early Movers: momentum-emergence + catalyst + conviction ---
    # Needs fresh technicals. Without them, leave the published list alone.
    files = ["radar.json"]
    technicals = _load("technicals.json")
    if not technicals_fresh(technicals):
        log.error("technicals.json is empty or stale — keeping the previous early_movers.json")
    else:
        earnings_days = fetch_earnings_days(today)
        movers = compute_early_movers(technicals, universe, stocks, clusters, congress_buys, earnings_days)
        em_payload = {"generatedAt": datetime.now(timezone.utc).isoformat(),
                      "count": len(movers), "earningsCatalog": len(earnings_days), "movers": movers}
        _atomic_dump(os.path.join(out_dir, "early_movers.json"), em_payload, separators=(",", ":"))
        log.info(f"Wrote early_movers.json — {len(movers)} early movers "
                 f"({sum(1 for m in movers if m['earningsInDays'] is not None)} with an upcoming earnings catalyst)")
        files.append("early_movers.json")

    if REPO_DIR:
        scanner_git.commit_and_push(REPO_DIR, files,
                                    f"radar + early movers update {datetime.now(timezone.utc).isoformat()}")


if __name__ == "__main__":
    main()
