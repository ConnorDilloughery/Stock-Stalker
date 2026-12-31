#!/usr/bin/env python3
"""
Shared list of actively traded US common stocks for the Undercurrent scanners.

Uses Nasdaq Trader's public symbol file, which covers every US exchange and is
refreshed through the day. It replaces the api.nasdaq.com screener, which
stopped answering in December 2026.

Keeps common shares, ADRs, partnerships and closed-end funds. Drops ETFs, ETNs,
test symbols, warrants, rights, blank-check units, preferreds and debt.
"""

import csv
import re

import requests

URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
MIN_TICKERS = 4000      # the real list is about 6,000; fewer means a bad download

_ADR = re.compile(r"\b(american|global) depositary\b|\bADRs?\b", re.I)
_OTHER_SECURITY = re.compile(
    r"%|\bwarrants?\b|\brights\b|- right$|\bnotes?\b|\bdebentures?\b|\bETNs?\b|\bdue \d{4}\b|- units?\b(?! of beneficial)", re.I)
_PREFERRED_OR_BOND = re.compile(r"\bpreferred\b|\bpreference\b|\bbonds?\b|\bdepositary shares?\b", re.I)
_COMMON_OR_FUND = re.compile(
    r"\b(common|ordinary) (stock|shares?)\b|\bfunds?\b|\bbond trust\b|\bbeneficial interest\b", re.I)


def is_common(symbol, name):
    """Judge by the security name, since symbols alone can't tell a preferred
    share from a common one. A fund that holds preferreds or bonds is kept."""
    if len(symbol) == 5 and symbol.endswith("U") and re.search(r"\bunits?\b", name, re.I):
        return False
    if _ADR.search(name) and "%" not in name:
        return True             # may say "right to receive" or "preferred shares"
    if _OTHER_SECURITY.search(name):
        return False
    return not _PREFERRED_OR_BOND.search(name) or bool(_COMMON_OR_FUND.search(name))


def parse(text):
    lines = text.splitlines()
    if not lines or not lines[-1].startswith("File Creation Time"):
        raise ValueError("symbol file is incomplete")
    out = set()
    for r in csv.DictReader(lines[:-1], delimiter="|", quoting=csv.QUOTE_NONE):
        t = (r["Symbol"] or "").strip()
        if (r["Nasdaq Traded"] == "Y" and r["ETF"] != "Y" and r["Test Issue"] != "Y"
                and t.isalpha() and t.isupper() and len(t) <= 5
                and is_common(t, (r["Security Name"] or "").strip())):
            out.add(t)
    if len(out) < MIN_TICKERS:
        raise ValueError(f"only {len(out)} tickers parsed")
    return out


def fetch():
    """Set of tickers. Raises if the download fails or looks wrong."""
    resp = requests.get(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    return parse(resp.text)
