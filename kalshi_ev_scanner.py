#!/usr/bin/env python3
"""
Kalshi EV Scanner — MLB & NBA
Compares Kalshi prices against a weighted consensus of Pinnacle, DraftKings,
and FanDuel no-vig probabilities to find +EV bets.

Key design decisions:
  • Pinnacle-only fair value (DK/FD used for confirmation only)
  • 25% EV haircut applied to raw edge (accounts for model uncertainty)
  • Minimum adjusted EV ≥ 3% to flag a bet (logged to paper portfolio)
  • Live display (UI cards) shows only ≥5% edges for clean, high-confidence view
  • Hard ceiling of 20% — larger edges are almost certainly data mismatches
  • Top 25 bets per scan cycle (all qualifying edges logged to paper portfolio)
  • Max 2 bets per (matchup × market-type) group to control correlation
  • Supports spreads, totals, and moneylines for all three sports
  • recheck_ev() available for pre-execution validation

Usage:
    python kalshi_ev_scanner.py              # single scan
    python kalshi_ev_scanner.py --loop 300  # repeat every 300 seconds
"""

import argparse
import base64
import json
import math
import os
import re
import time
import unicodedata
from functools import lru_cache
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

# ── Portable base directory ──────────────────────────────────────────────────
_SCANNER_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Config ─────────────────────────────────────────────────────────────────
KALSHI_API_KEY      = os.environ.get("KALSHI_API_KEY", "d09478eb-4f1d-4d1a-b12a-02893bd02738")
KALSHI_PRIVKEY_PATH = os.path.join(_SCANNER_DIR, "mannyxolo.txt")
ODDS_API_KEY        = os.environ.get("ODDS_API_KEY", "85de0453dbc95b70936e6c1b5aeba6ca")

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ODDS_BASE   = "https://api.the-odds-api.com/v4"

# ── Odds API credit tracking ──────────────────────────────────────────────────
# The Odds API returns cumulative usage counters on EVERY response
# (x-requests-used / x-requests-remaining) for the current billing period, so a
# single recent call gives the authoritative month-to-date total — we don't have
# to count calls ourselves. _record_odds_usage() stashes the latest into
# LAST_ODDS_USAGE; the UI reads it for the credit-usage panel and daily-spend
# baseline. used + remaining = the plan cap.
LAST_ODDS_USAGE: Dict[str, object] = {"remaining": None, "used": None, "at": None, "last_cost": None}

def _record_odds_usage(resp) -> None:
    try:
        rem  = resp.headers.get("x-requests-remaining")
        used = resp.headers.get("x-requests-used")
        # x-requests-last: the Odds API's own direct report of what THIS call
        # cost (confirmed live 2026-09-11), vs. remaining/used which are
        # month-to-date cumulative counters that need diffing to attribute
        # spend to a moment in time. This is what the per-component credit
        # tracker (kalshi_ev_ui.py's _record_component_credit) reads --
        # added 2026-09-21 after a credit report couldn't be reconciled
        # against the aggregate month-to-date numbers from log archaeology
        # alone.
        last = resp.headers.get("x-requests-last")
        if rem is not None:
            LAST_ODDS_USAGE["remaining"] = int(float(rem))
        if used is not None:
            LAST_ODDS_USAGE["used"] = int(float(used))
        if last is not None:
            LAST_ODDS_USAGE["last_cost"] = int(float(last))
        LAST_ODDS_USAGE["at"] = datetime.now(timezone.utc).isoformat()
    except (ValueError, TypeError, AttributeError):
        pass

# ── EV / filtering constants ────────────────────────────────────────────────
# All thresholds apply to the POST-fee, POST-haircut adjusted edge.
#
# Edge pipeline (applied in order):
#   1. raw_edge   = fair_prob − kalshi_ask          (gross probability gap)
#   2. fee_adj    = raw_edge − KALSHI_FEE_RATE × fair_prob × (1 − kalshi_ask)
#                                                   (subtract Kalshi profit fee)
#   3. adj_edge   = fee_adj × (1 − EV_HAIRCUT)     (model-uncertainty discount)
#
# Kalshi charges ~7% of profits on winning trades (verify at kalshi.com/fees).
# For a typical 52% fair / 45¢ entry, this costs ~2pp of the apparent edge.
# A raw gap of 3% becomes ~0.9% true EV — still positive but thin.
KALSHI_FEE_RATE    = 0.07    # Kalshi profit fee (7% of winnings) — update if tier changes
EDGE_THRESHOLD     = 0.020   # ≥2.0% fee+haircut-adjusted EV to flag
# TB NO-side experiment (2026-07-20): Total Bases is fully shadowed ($0 stake),
# so flag the UNDER (NO) side at this lower threshold to build a risk-free sample
# and test whether NO/under bets beat their price. Data-only; global threshold
# and all other markets are unchanged. Tune up if it flags too much noise.
TB_NO_EXPERIMENT_THRESHOLD = 0.005
MAX_EDGE           = 0.20    # reject edges >20% — almost certainly a stale line
EV_HAIRCUT         = 0.05    # model-uncertainty discount (5%)
TOP_BETS_PER_CYCLE = 50      # surface up to 50 qualifying bets per scan
MAX_BETS_PER_GROUP = 2       # max bets per (matchup, mkt_type) group

# Minimum Kalshi price for any side we'll consider betting.
# Data shows 0/18 wins on markets priced below 15¢ — these are almost always
# either threshold-mismatch ghost edges (Kalshi ">2.5 runs" matched to Pinnacle
# ">8.5 runs") or rare-event props where model error is amplified.
MIN_KALSHI_PRICE   = 0.15

MAX_PROP_EVENTS = 15         # prop scan credit budget — MLB only (15 events × 1 credit each)

# ── Prop lambda sanity check ─────────────────────────────────────────────────
# After computing fair_over from Pinnacle's lambda, also compute what retail
# books (DK/FanDuel) imply at the *same* Kalshi threshold using their own
# Poisson lambdas. If Pinnacle diverges from retail by more than this gap,
# the Pinnacle line is likely stale (e.g. pre-lineup early morning price).
# The bet is shadowed (tracked, not flagged) until the lines converge.
PROP_LAMBDA_SANITY_GAP = 0.12  # 12pp divergence at Kalshi threshold → shadow

# When NO retail book posted this player yet (Pinnacle-only), a large edge is
# indistinguishable from a stale/soft early Pinnacle line (4 of 5 such edges
# historically lost). Rather than fund or shadow, DEFER edges at/above this size
# and wait for DK/FanDuel to post — a real early Pinnacle edge survives and funds
# once retail confirms; a stale one never does. Pinnacle still drives everything
# below this threshold on its own.
PROP_PIN_ONLY_MAX_EDGE = 0.05  # 5% adj edge — defer above this until retail posts

# ── Book weights for consensus probability ───────────────────────────────────
# Fair value is Pinnacle ONLY — the sharpest closing-line book.
# DK and FD are still fetched and used as CONFIRMATION signals in
# _validate_book_consensus() but do NOT influence the fair-value price.
# Including soft books in fair value adds public-money noise to the model.
BOOK_WEIGHTS: Dict[str, float] = {
    "pinnacle":   1.00,   # sharp book — sole fair-value anchor
    "draftkings": 0.00,   # confirmation only — excluded from fair-value calc
    "fanduel":    0.00,   # confirmation only — excluded from fair-value calc
    # Added 2026-09-11 for the NFL retail-consensus fallback (see
    # NFL_RETAIL_FALLBACK_BOOKS below) — mainstream licensed US books only,
    # deliberately excluding offshore ones (Bovada, BetOnlineAG, MyBookieAG,
    # BetUS) even though they showed up in the live scoping check, since this
    # is already a lower-trust fallback and stacking a second layer of lower-
    # trust books on top isn't worth it for a first pass. Same as DK/FanDuel:
    # zero weight in the normal Pinnacle-anchored consensus (confirmation
    # only there) -- adding a bookmaker to this dict costs nothing extra
    # (Odds API bills per market key returned, not per book, confirmed live)
    # but is required for fetch_player_prop_odds_event to even collect its
    # data at all (see the `if bkey not in BOOK_WEIGHTS: continue` gate in
    # build_all_player_props).
    "betmgm":     0.00,
    "betrivers":  0.00,
    "fanatics":   0.00,
}

# Books allowed to form a retail-consensus fair value when Pinnacle has no
# line at all for a given rung (see build_all_player_props's
# retail_fallback_books param). Scoped to NFL only for now, passed explicitly
# from the NFL props scan call -- MLB/WNBA/other sports are unaffected
# (retail_fallback_books defaults to None, preserving their exact existing
# behavior of dropping any line without Pinnacle + 2 weighted books).
NFL_RETAIL_FALLBACK_BOOKS = {"draftkings", "fanduel", "betmgm", "betrivers", "fanatics"}

# ── Normal-distribution standard deviations (empirical) ─────────────────────
# Used for Gaussian extrapolation: given Pinnacle's spread cover prob at their
# line, compute P(margin > X) at a different threshold (the Kalshi line).
NBA_SPREAD_STD = 12.0   # points
NBA_TOTAL_STD  = 15.0   # points
MLB_SPREAD_STD =  3.2   # runs (margin)
MLB_TOTAL_STD  =  4.5   # runs (total)
# WNBA: rough estimate scaled from NBA by average score ratio (~80/115 team
# points) — not yet calibrated against settled bets. Revisit once WNBA has
# enough resolved bets to check against, same caveat as MLB_SPREAD_STD being
# static (see project memory on known gaps).
WNBA_SPREAD_STD =  8.5   # points
WNBA_TOTAL_STD  = 10.5   # points
# NFL/NHL/NCAAF: not empirical, not calibrated against any settled bet.
# Standard textbook approximations (margin/total std; NHL treated as
# ~Poisson goals). NFL and NCAAF are in the live shadow scan (2026-09) --
# fine for "does this look interesting," not yet a basis to trust blindly;
# NHL remains freshness-watcher-only (kalshi_freshness_watcher.py), unused
# by the live scan. Calibrate for real once each has a settled record.
NFL_SPREAD_STD = 13.5   # points
NFL_TOTAL_STD  = 10.0   # points
NHL_SPREAD_STD =  1.8   # goals
NHL_TOTAL_STD  =  2.0   # goals
# NCAAF margins/totals run hotter and fatter-tailed than NFL's -- huge
# talent-gap blowouts (Power-5 vs FCS cupcakes) are routine, unlike the NFL's
# comparatively even matchups. Textbook-approximation bump over NFL's values,
# not derived from real CFB margin/total data.
NCAAF_SPREAD_STD = 17.0   # points
NCAAF_TOTAL_STD  = 14.0   # points


# ── Ticker date parser ───────────────────────────────────────────────────────
_MONTH_MAP = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
              "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}

def _parse_ticker_date(ticker: str) -> Optional[str]:
    """Extract YYYY-MM-DD from a Kalshi ticker like KXMLBTOTAL-26APR121410CWSKC-9.
    Returns None if the date can't be parsed."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})\d{4}", ticker)
    if not m:
        # Try without time component
        m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", ticker)
    if not m:
        return None
    yy, mon, dd = m.group(1), m.group(2), m.group(3)
    month_num = _MONTH_MAP.get(mon)
    if not month_num:
        return None
    return f"20{yy}-{month_num:02d}-{dd}"


def _parse_ticker_start_time(ticker: str) -> Optional[datetime]:
    """Extract the game start datetime (UTC) from a Kalshi ticker.
    e.g. KXMLBTOTAL-26APR131840LAANYY-10 → 2026-04-13 22:40 UTC (18:40 ET → UTC)

    Kalshi encodes all times in US Eastern Time (ET).
    MLB season (Apr–Oct) and NBA playoffs (Apr–Jun) are always EDT = UTC−4.
    Nov–Mar uses EST = UTC−5; we detect this from the month.
    Returns None if no time component found."""
    from datetime import timedelta as _td2
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})", ticker)
    if not m:
        return None
    yy, mon, dd, hh, mm = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
    month_num = _MONTH_MAP.get(mon)
    if not month_num:
        return None
    try:
        # Kalshi times are Eastern Time.  EDT (UTC−4) covers Apr 1 – Oct 31;
        # EST (UTC−5) covers Nov 1 – Mar 31.  Convert to UTC by adding the offset.
        et_offset_hours = 4 if 4 <= month_num <= 10 else 5
        dt_et = datetime(2000 + int(yy), month_num, int(dd), int(hh), int(mm))
        return (dt_et + _td2(hours=et_offset_hours)).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ── Gaussian helpers (pure math, no scipy) ───────────────────────────────────
def _norm_cdf(x: float) -> float:
    """Standard normal CDF — P(Z ≤ x)."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _norm_ppf(p: float) -> float:
    """Inverse standard normal CDF (percent-point function).
    Uses rational approximation (Abramowitz & Stegun 26.2.23), accurate to ~4.5e-4.
    """
    if p <= 0:
        return -10.0
    if p >= 1:
        return 10.0
    if p == 0.5:
        return 0.0
    if p > 0.5:
        return -_norm_ppf(1.0 - p)
    # Rational approx for 0 < p < 0.5
    t = math.sqrt(-2.0 * math.log(p))
    c0, c1, c2 = 2.515517, 0.802853, 0.010328
    d1, d2, d3 = 1.432788, 0.189269, 0.001308
    return -(t - (c0 + c1 * t + c2 * t * t) / (1 + d1 * t + d2 * t * t + d3 * t * t * t))


def _push_correction(no_vig_prob: float, integer_line: float, std: float) -> float:
    """
    Correction factor for Pinnacle integer lines vs Kalshi binary markets.

    When Pinnacle posts an integer line (e.g. total 8.0 or spread -2.0), their
    no-vig probability includes push redistribution:
        no_vig = P(win) / (P(win) + P(lose))     [push excluded from denominator]

    Kalshi is a binary market — what would be a push on Pinnacle is a LOSS on Kalshi.
    So the correct Kalshi fair value is:
        fair_kalshi = P(win) = no_vig × (1 − P(push))

    Uses a Gaussian to estimate P(push) ≈ P(line − 0.5 < score < line + 0.5).

    Returns the multiplier (1 − push_prob) to apply to the Pinnacle no-vig probability.
    Only call this when the matched Pinnacle line is a whole number.
    """
    # Derive implied mean: no_vig ≈ P(score > line), so mean ≈ line + std × Φ⁻¹(no_vig)
    # First-order approximation — push_prob is small so iteration is unnecessary.
    mean = integer_line + std * _norm_ppf(no_vig_prob)
    # Integrate normal density across the ±0.5 band around the integer line
    push_prob = (
        _norm_cdf((integer_line + 0.5 - mean) / std) -
        _norm_cdf((integer_line - 0.5 - mean) / std)
    )
    push_prob = max(0.0, min(push_prob, 0.15))   # safety cap at 15%
    return 1.0 - push_prob


def _gaussian_total_fair(
    pin_over_prob: float,
    pin_line: float,
    kalshi_threshold: float,
    std: float,
) -> float:
    """
    Compute P(total > kalshi_threshold) using Gaussian extrapolation.

    Pinnacle gives us P(total > pin_line) = pin_over_prob at their posted line.
    We derive the implied mean total, then compute P(total > kalshi_threshold).

    Used when Pinnacle's line doesn't exactly match the Kalshi threshold (e.g.
    Pinnacle posts O/U 8.0 but Kalshi markets are at >7.5, >8.5, >9.5).

    Args:
        pin_over_prob:     Pinnacle no-vig prob that total goes OVER their line
        pin_line:          Pinnacle's total line (e.g. 8.0, 8.5, 9.0)
        kalshi_threshold:  Kalshi market threshold (e.g. 7.5, 8.5, 9.5)
        std:               Sport total std dev (e.g. 4.5 for MLB, 15.0 for NBA)

    Returns:
        P(total > kalshi_threshold)
    """
    # Derive implied mean total from Pinnacle's over prob:
    #   pin_over_prob = P(total > pin_line) = 1 - Φ((pin_line - mean) / std)
    #   → mean = pin_line + std × Φ⁻¹(pin_over_prob)
    mean_total = pin_line + std * _norm_ppf(pin_over_prob)
    z = (kalshi_threshold - mean_total) / std
    return 1.0 - _norm_cdf(z)


def _gaussian_spread_fair(
    pin_cover_prob: float,
    pin_spread_pt: float,
    kalshi_threshold: float,
    std: float,
    team_is_fav: bool,
) -> float:
    """
    Compute P(team margin > kalshi_threshold) using Gaussian extrapolation.

    Pinnacle gives us P(fav margin > |pin_spread_pt|) = pin_cover_prob.
    From that we derive the implied mean margin, then compute P(team margin > threshold).

    Kalshi "Team wins by over X" = P(team margin > X).
    This is fundamentally different from sportsbook cover probabilities.

    Args:
        pin_cover_prob: Pinnacle no-vig prob that the FAVORITE covers their spread
        pin_spread_pt:  Pinnacle spread for the FAVORITE (negative, e.g. -1.5)
        kalshi_threshold: The Kalshi "over X" threshold (always positive, e.g. 1.5)
        std:            Sport-specific margin std dev (e.g. 3.2 for MLB)
        team_is_fav:    Whether the Kalshi market's team IS the favorite

    Returns:
        P(team margin > kalshi_threshold)
    """
    # Pinnacle spread is negative for favorites.  |pin_spread_pt| = expected margin anchor
    pin_abs = abs(pin_spread_pt)

    # Derive implied mean margin for the favorite from the cover prob:
    #   pin_cover_prob = P(fav_margin > pin_abs) = 1 - Φ((pin_abs - mean) / std)
    #   → Φ⁻¹(pin_cover_prob) = (mean - pin_abs) / std
    #   → mean = pin_abs + std * Φ⁻¹(pin_cover_prob)
    fav_mean_margin = pin_abs + std * _norm_ppf(pin_cover_prob)

    if team_is_fav:
        # P(fav margin > threshold) = 1 - Φ((threshold - fav_mean) / std)
        z = (kalshi_threshold - fav_mean_margin) / std
        return 1.0 - _norm_cdf(z)
    else:
        # Underdog margin = -fav_margin, so underdog_mean = -fav_mean_margin
        # P(underdog margin > threshold) = P(fav margin < -threshold)
        #   = Φ((-threshold - fav_mean_margin) / std)
        z = (-kalshi_threshold - fav_mean_margin) / std
        return _norm_cdf(z)

# ── Team abbreviation → Pinnacle full name ──────────────────────────────────
NBA_ABBR: Dict[str, str] = {
    "ATL": "Atlanta Hawks",          "BOS": "Boston Celtics",
    "BKN": "Brooklyn Nets",          "CHA": "Charlotte Hornets",
    "CHI": "Chicago Bulls",          "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks",       "DEN": "Denver Nuggets",
    "DET": "Detroit Pistons",        "GSW": "Golden State Warriors",
    "HOU": "Houston Rockets",        "IND": "Indiana Pacers",
    "LAC": "Los Angeles Clippers",   "LAL": "Los Angeles Lakers",
    "MEM": "Memphis Grizzlies",      "MIA": "Miami Heat",
    "MIL": "Milwaukee Bucks",        "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans",   "NYK": "New York Knicks",
    "OKC": "Oklahoma City Thunder",  "ORL": "Orlando Magic",
    "PHI": "Philadelphia 76ers",     "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers", "SAC": "Sacramento Kings",
    "SAS": "San Antonio Spurs",      "TOR": "Toronto Raptors",
    "UTA": "Utah Jazz",              "WAS": "Washington Wizards",
}

# Verified 2026-07-10 against live Kalshi tickers (KXWNBASPREAD/KXWNBATOTAL,
# open + settled events) and live Odds API basketball_wnba event list — all
# 15 abbreviations below are Kalshi's own team codes, cross-checked one by one.
WNBA_ABBR: Dict[str, str] = {
    "ATL":  "Atlanta Dream",         "CHI":  "Chicago Sky",
    "CONN": "Connecticut Sun",       "DAL":  "Dallas Wings",
    "GS":   "Golden State Valkyries","IND":  "Indiana Fever",
    "LV":   "Las Vegas Aces",        "LA":   "Los Angeles Sparks",
    "MIN":  "Minnesota Lynx",        "NY":   "New York Liberty",
    "PHX":  "Phoenix Mercury",       "PDX":  "Portland Fire",
    "SEA":  "Seattle Storm",         "TOR":  "Toronto Tempo",
    "WSH":  "Washington Mystics",
}

MLB_ABBR: Dict[str, str] = {
    "ARI": "Arizona Diamondbacks",   "ATL": "Atlanta Braves",
    "BAL": "Baltimore Orioles",      "BOS": "Boston Red Sox",
    "CHC": "Chicago Cubs",           "CWS": "Chicago White Sox",
    "CIN": "Cincinnati Reds",        "CLE": "Cleveland Guardians",
    "COL": "Colorado Rockies",       "DET": "Detroit Tigers",
    "HOU": "Houston Astros",         "KC":  "Kansas City Royals",
    "LAA": "Los Angeles Angels",     "LAD": "Los Angeles Dodgers",
    "MIA": "Miami Marlins",          "MIL": "Milwaukee Brewers",
    "MIN": "Minnesota Twins",        "NYM": "New York Mets",
    "NYY": "New York Yankees",       "OAK": "Athletics",
    "PHI": "Philadelphia Phillies",  "PIT": "Pittsburgh Pirates",
    "SD":  "San Diego Padres",       "SF":  "San Francisco Giants",
    "SEA": "Seattle Mariners",       "STL": "St. Louis Cardinals",
    "TB":  "Tampa Bay Rays",         "TEX": "Texas Rangers",
    "TOR": "Toronto Blue Jays",      "WSH": "Washington Nationals",
    # Kalshi-ticker aliases — Kalshi abbreviates Arizona as "AZ" (not "ARI") and
    # the Athletics as "ATH" (not "OAK") in its game/player tickers. Without these,
    # _parse_mlb_event (all-or-nothing on BOTH teams) returns (None, None) for any
    # SD@AZ / …ATH… game, which silently disables the game-match collision guard
    # for exactly those games — the Eduardo-Rodriguez/AZ phantom lived here.
    #
    # 2026-08-10: "Oakland Athletics" was WRONG post-relocation — the Odds API
    # returns the bare string "Athletics" (verified live), so every Athletics
    # game's game_teams key normalized to "oaklandathletics" on the Kalshi side
    # vs "athletics" on the Pinnacle side. Never intersected -> every Athletics
    # strikeout prop was silently rejected as a false collision by the guard
    # this exact key was added for. Fixed both ATH and the original OAK entry
    # to the real current name.
    "AZ":  "Arizona Diamondbacks",   "ATH": "Athletics",
}

# Built 2026-08-19 for the market-freshness watcher (not used by any funded
# scan). Every code verified against real Kalshi tickers, not guessed: NFL
# from all 46 currently-listed KXNFLGAME events (all 32 teams appear directly,
# no ambiguity); NHL from 1,538 settled KXNHLGAME events across a full season,
# cross-referencing each city's ticker-code prefix/suffix across many
# different opponents to resolve the New York I/R and Los Angeles K
# disambiguation Kalshi encodes in the title, not the ticker.
# Kalshi NHL ticker codes (verified 2026-10-20: all 32 split unambiguously across
# 385 live/settled KXNHLGAME + KXNHLSAVE events) -> The Odds API team names.
NHL_ABBR: Dict[str, str] = {
    "ANA": "Anaheim Ducks",          "BOS": "Boston Bruins",
    "BUF": "Buffalo Sabres",         "CGY": "Calgary Flames",
    "CAR": "Carolina Hurricanes",    "CHI": "Chicago Blackhawks",
    "COL": "Colorado Avalanche",     "CBJ": "Columbus Blue Jackets",
    "DAL": "Dallas Stars",           "DET": "Detroit Red Wings",
    "EDM": "Edmonton Oilers",        "FLA": "Florida Panthers",
    "LA":  "Los Angeles Kings",      "MIN": "Minnesota Wild",
    "MTL": "Montreal Canadiens",     "NSH": "Nashville Predators",
    "NJ":  "New Jersey Devils",      "NYI": "New York Islanders",
    "NYR": "New York Rangers",       "OTT": "Ottawa Senators",
    "PHI": "Philadelphia Flyers",    "PIT": "Pittsburgh Penguins",
    "SJ":  "San Jose Sharks",        "SEA": "Seattle Kraken",
    "STL": "St Louis Blues",         "TB":  "Tampa Bay Lightning",
    "TOR": "Toronto Maple Leafs",    "UTA": "Utah Mammoth",
    "VAN": "Vancouver Canucks",      "VGK": "Vegas Golden Knights",
    "WPG": "Winnipeg Jets",          "WSH": "Washington Capitals",
}

NFL_ABBR: Dict[str, str] = {
    "ARI": "Arizona Cardinals",      "ATL": "Atlanta Falcons",
    "BAL": "Baltimore Ravens",       "BUF": "Buffalo Bills",
    "CAR": "Carolina Panthers",      "CHI": "Chicago Bears",
    "CIN": "Cincinnati Bengals",     "CLE": "Cleveland Browns",
    "DAL": "Dallas Cowboys",         "DEN": "Denver Broncos",
    "DET": "Detroit Lions",          "GB":  "Green Bay Packers",
    "HOU": "Houston Texans",         "IND": "Indianapolis Colts",
    "JAC": "Jacksonville Jaguars",   "KC":  "Kansas City Chiefs",
    "LV":  "Las Vegas Raiders",      "LAC": "Los Angeles Chargers",
    "LAR": "Los Angeles Rams",       "MIA": "Miami Dolphins",
    "MIN": "Minnesota Vikings",      "NE":  "New England Patriots",
    "NO":  "New Orleans Saints",     "NYG": "New York Giants",
    "NYJ": "New York Jets",          "PHI": "Philadelphia Eagles",
    "PIT": "Pittsburgh Steelers",    "SF":  "San Francisco 49ers",
    "SEA": "Seattle Seahawks",       "TB":  "Tampa Bay Buccaneers",
    "TEN": "Tennessee Titans",       "WAS": "Washington Commanders",
}

NHL_ABBR: Dict[str, str] = {
    "ANA": "Anaheim Ducks",          "BOS": "Boston Bruins",
    "BUF": "Buffalo Sabres",         "CGY": "Calgary Flames",
    "CAR": "Carolina Hurricanes",    "CHI": "Chicago Blackhawks",
    "COL": "Colorado Avalanche",     "CBJ": "Columbus Blue Jackets",
    "DAL": "Dallas Stars",           "DET": "Detroit Red Wings",
    "EDM": "Edmonton Oilers",        "FLA": "Florida Panthers",
    "LA":  "Los Angeles Kings",      "MIN": "Minnesota Wild",
    "MTL": "Montréal Canadiens",     "NSH": "Nashville Predators",
    "NJ":  "New Jersey Devils",      "NYI": "New York Islanders",
    "NYR": "New York Rangers",       "OTT": "Ottawa Senators",
    "PHI": "Philadelphia Flyers",    "PIT": "Pittsburgh Penguins",
    "SJ":  "San Jose Sharks",        "SEA": "Seattle Kraken",
    "STL": "St Louis Blues",         "TB":  "Tampa Bay Lightning",
    "TOR": "Toronto Maple Leafs",    "UTA": "Utah Mammoth",
    "VAN": "Vancouver Canucks",      "VGK": "Vegas Golden Knights",
    "WSH": "Washington Capitals",    "WPG": "Winnipeg Jets",
}

# NCAAF team codes -> the SAME team-name string the Odds API's own game data
# uses (e.g. "Kansas Jayhawks", not Kalshi's own short display label "Kansas").
# This matters and isn't cosmetic: unlike NFL/MLB where the abbr_map's value
# already equals the string Pinnacle's data will contain, Kalshi's NCAAF
# short names ("Ole Miss", "NC St.", "Miami (FL)") don't match
# build_consensus_game_index's keys (built from the Odds API's own
# School+Mascot names) via the exact-normalized-string lookup _find_game()
# does -- passing Kalshi's own labels here would silently match almost
# nothing. Confirmed live 2026-09-09 by resolving each Kalshi code against a
# real pull of the Odds API's current NCAAF event list (171 team names) using
# a core_match name-matcher (same idea as _soccer_name_match), then hand-
# auditing every collision where two different Kalshi codes resolved to the
# same target name -- caught and fixed two real ones this way: MISS (Ole
# Miss) had matched "Mississippi State Bulldogs" on a substring fluke, and
# PENN (Ivy League Penn, not covered by Pinnacle this week) had matched
# "Penn State Nittany Lions". Codes not resolved against real data (mostly
# FCS/small schools outside this week's Odds API window) are omitted rather
# than guessed -- those games simply have no Pinnacle line to compare
# against yet anyway. Codes run 2-5 letters (UTRGV is the one 5-letter code
# in the full registry), unlike NFL/MLB's clean 2-3 -- _parse_ncaaf_event's
# split loop accounts for this.
NCAAF_ABBR: Dict[str, str] = {
    "AFA": "Air Force Falcons",  "AKR": "Akron Zips",
    "ALA": "Alabama Crimson Tide",  "ALST": "Alabama State Hornets",
    "APP": "Appalachian State Mountaineers",  "ARIZ": "Arizona Wildcats",
    "ARK": "Arkansas Razorbacks",  "ARMY": "Army Black Knights",
    "ASU": "Arizona State Sun Devils",  "AUB": "Auburn Tigers",
    "BALL": "Ball State Cardinals",  "BAY": "Baylor Bears",
    "BC": "Boston College Eagles",  "BGSU": "Bowling Green Falcons",
    "BSU": "Boise State Broncos",  "BUFF": "Buffalo Bulls",
    "CAL": "California Golden Bears",  "CAMP": "Campbell Fighting Camels",
    "CCAR": "Coastal Carolina Chanticleers",  "CHAR": "Charlotte 49ers",
    "CIN": "Cincinnati Bearcats",  "CLEM": "Clemson Tigers",
    "CMU": "Central Michigan Chippewas",  "COLG": "Colgate Raiders",
    "COLO": "Colorado Buffaloes",  "CP": "Cal Poly Mustangs",
    "CSU": "Colorado State Rams",  "DEL": "Delaware Blue Hens",
    "DUKE": "Duke Blue Devils",  "ECU": "East Carolina Pirates",
    "EMU": "Eastern Michigan Eagles",  "ETSU": "East Tennessee State Buccaneers",
    "FAMU": "Florida A&M Rattlers",  "FAU": "Florida Atlantic Owls",
    "FIU": "Florida International Panthers",  "FLA": "Florida Gators",
    "FOR": "Fordham Rams",  "FRES": "Fresno State Bulldogs",
    "FSU": "Florida State Seminoles",  "GASO": "Georgia Southern Eagles",
    "GAST": "Georgia State Panthers",  "GRAM": "Grambling State Tigers",
    "GT": "Georgia Tech Yellow Jackets",  "HAW": "Hawaii Rainbow Warriors",
    "HC": "Holy Cross Crusaders",  "HOU": "Houston Cougars",
    "HOW": "Howard Bison",  "ILL": "Illinois Fighting Illini",
    "ILST": "Illinois State Redbirds",  "IND": "Indiana Hoosiers",
    "IOWA": "Iowa Hawkeyes",  "ISU": "Iowa State Cyclones",
    "JMU": "James Madison Dukes",  "JVST": "Jacksonville State Gamecocks",
    "KENN": "Kennesaw State Owls",  "KENT": "Kent State Golden Flashes",
    "KSU": "Kansas State Wildcats",  "KU": "Kansas Jayhawks",
    "LIB": "Liberty Flames",  "LINW": "Lindenwood Lions",
    "LOU": "Louisville Cardinals",  "LSU": "LSU Tigers",
    "LT": "Louisiana Tech Bulldogs",  "MD": "Maryland Terrapins",
    "MEM": "Memphis Tigers",  "MHU": "Mercyhurst Lakers",
    "MIA": "Miami Hurricanes",  "MICH": "Michigan Wolverines",
    "MINN": "Minnesota Golden Gophers",  "MISS": "Ole Miss Rebels",
    "MIZZ": "Missouri Tigers",  "MOH": "Miami (OH) RedHawks",
    "MONM": "Monmouth Hawks",  "MOSU": "Missouri State Bears",
    "MRSH": "Marshall Thundering Herd",  "MSST": "Mississippi State Bulldogs",
    "MSU": "Michigan State Spartans",  "MTST": "Montana State Bobcats",
    "MTU": "Middle Tennessee Blue Raiders",  "NAVY": "Navy Midshipmen",
    "ND": "Notre Dame Fighting Irish",  "NDSU": "North Dakota State Bison",
    "NEB": "Nebraska Cornhuskers",  "NEV": "Nevada Wolf Pack",
    "NIU": "Northern Illinois Huskies",  "NMSU": "New Mexico State Aggies",
    "NORF": "Norfolk State Spartans",  "ODU": "Old Dominion Monarchs",
    "OHIO": "Ohio Bobcats",  "OKLA": "Oklahoma Sooners",
    "OKST": "Oklahoma State Cowboys",  "ORE": "Oregon Ducks",
    "ORST": "Oregon State Beavers",  "OSU": "Ohio State Buckeyes",
    "PITT": "Pittsburgh Panthers",  "PSU": "Penn State Nittany Lions",
    "PUR": "Purdue Boilermakers",  "PV": "Prairie View A&M Panthers",
    "RICE": "Rice Owls",  "RICH": "Richmond Spiders",
    "RMU": "Robert Morris Colonials",  "RUTG": "Rutgers Scarlet Knights",
    "SAC": "Sacramento State Hornets",  "SCAR": "South Carolina Gamecocks",
    "SDSU": "San Diego State Aztecs",  "SHSU": "Sam Houston State Bearkats",
    "SHU": "Sacred Heart Pioneers",  "SJSU": "San Jose State Spartans",
    "SOU": "Southern University Jaguars",  "STON": "Stony Brook Seawolves",
    "SUU": "Southern Utah Thunderbirds",  "SYR": "Syracuse Orange",
    "TCU": "TCU Horned Frogs",  "TEM": "Temple Owls",
    "TENN": "Tennessee Volunteers",  "TEX": "Texas Longhorns",
    "TLSA": "Tulsa Golden Hurricane",  "TOL": "Toledo Rockets",
    "TOWS": "Towson Tigers",  "TROY": "Troy Trojans",
    "TTU": "Texas Tech Red Raiders",  "TULN": "Tulane Green Wave",
    "TXAM": "Texas A&M Aggies",  "TXSO": "Texas Southern Tigers",
    "TXST": "Texas State Bobcats",  "UCD": "UC Davis Aggies",
    "UCF": "UCF Knights",  "UCLA": "UCLA Bruins",
    "UGA": "Georgia Bulldogs",  "UK": "Kentucky Wildcats",
    "ULL": "Louisiana Ragin Cajuns",  "UNC": "North Carolina Tar Heels",
    "UNCO": "Northern Colorado Bears",  "UNM": "New Mexico Lobos",
    "UNT": "North Texas Mean Green",  "USA": "South Alabama Jaguars",
    "USF": "South Florida Bulls",  "USM": "Southern Mississippi Golden Eagles",
    "USU": "Utah State Aggies",  "UTAH": "Utah Utes",
    "UVA": "Virginia Cavaliers",  "VAN": "Vanderbilt Commodores",
    "VILL": "Villanova Wildcats",  "VT": "Virginia Tech Hokies",
    "WAG": "Wagner Seahawks",  "WAKE": "Wake Forest Demon Deacons",
    "WASH": "Washington Huskies",  "WCU": "Western Carolina Catamounts",
    "WEB": "Weber State Wildcats",  "WEBB": "Gardner-Webb Runnin Bulldogs",
    "WIS": "Wisconsin Badgers",  "WIU": "Western Illinois Leathernecks",
    "WKU": "Western Kentucky Hilltoppers",  "WMU": "Western Michigan Broncos",
    "WOF": "Wofford Terriers",  "WSU": "Washington State Cougars",
    "WVU": "West Virginia Mountaineers",  "WYO": "Wyoming Cowboys",
}


# ── Kalshi auth ─────────────────────────────────────────────────────────────
_privkey = None

def _load_privkey():
    global _privkey
    if _privkey is None:
        raw = os.environ.get("KALSHI_PRIVATE_KEY")   # raw PEM pasted into a var
        b64 = os.environ.get("KALSHI_PRIVKEY_B64")   # base64 of the PEM
        if raw:
            # Tolerate a paste whose real newlines got flattened to literal "\n".
            if "\n" not in raw and "\\n" in raw:
                raw = raw.replace("\\n", "\n")
            pem_bytes = raw.encode()
        elif b64:
            pem_bytes = base64.b64decode(b64)
        else:
            with open(KALSHI_PRIVKEY_PATH, "rb") as f:
                pem_bytes = f.read()
        _privkey = serialization.load_pem_private_key(
            pem_bytes, password=None, backend=default_backend()
        )
    return _privkey


def _sign_headers(method: str, path: str) -> dict:
    ts = str(int(time.time() * 1000))
    path_no_qs = path.split("?")[0]
    msg = (ts + method.upper() + "/trade-api/v2" + path_no_qs).encode()
    # Kalshi requires RSA-PSS (MGF1/SHA-256, salt = digest length). PKCS1v15 is
    # silently accepted on public market-data endpoints but rejected by every
    # authenticated endpoint (portfolio/orders) with INCORRECT_API_KEY_SIGNATURE.
    sig = _load_privkey().sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY":       KALSHI_API_KEY,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
    }


def kalshi_get(path: str, params: Optional[Dict] = None, _retries: int = 3) -> dict:
    qs = ""
    if params:
        qs = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    full_path = path + qs
    for attempt in range(_retries):
        r = requests.get(
            KALSHI_BASE + full_path,
            headers=_sign_headers("GET", full_path),
            timeout=15,
        )
        if r.status_code == 429:
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return {}


def fetch_orderbook_snapshot(ticker: str, depth: int = 10) -> Optional[dict]:
    """Best-effort snapshot of Kalshi's live L2 order book for one market.

    Forward-capture instrumentation ONLY — groundwork for the limit-order-fill
    simulation (see project memory: the retrospective version is blocked because
    no historical order-book data exists, so this has to be captured going
    forward on new bets instead). Never read by pricing/staking/edge logic;
    failures here must never affect bet placement.

    Stores the raw `orderbook` object from GET /markets/{ticker}/orderbook
    largely as-is (trimmed to `depth` price levels per side) rather than
    reshaping it — the exact key/level format should be verified against a
    real captured response before any analysis code assumes a schema.
    Returns None on any failure (unknown ticker, rate limit exhausted, schema
    surprise) so a capture miss just leaves the field null, never raises.
    """
    try:
        data = kalshi_get(f"/markets/{ticker}/orderbook")
        ob = data.get("orderbook") or {}
        return {
            "yes":          (ob.get("yes") or [])[:depth],
            "no":           (ob.get("no") or [])[:depth],
            "captured_at":  datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        print(f"  orderbook capture failed for {ticker}: {exc}")
        return None


# ── Kalshi helpers ─────────────────────────────────────────────────────────
def fetch_kalshi_events(series_ticker: str) -> List[dict]:
    events, cursor = [], None
    for _page in range(20):   # hard cap: 20 pages × 100 = 2000 events max
        params: Dict = {"series_ticker": series_ticker, "status": "open", "limit": 100,
                         "with_nested_markets": "true"}
        if cursor:
            params["cursor"] = cursor
        try:
            data = kalshi_get("/events", params)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return []
            raise
        batch = data.get("events", [])
        events.extend(batch)
        cursor = data.get("cursor")
        if not cursor or not batch:
            break
    return events


def fetch_event_markets(event_ticker: str) -> List[dict]:
    data = kalshi_get("/markets", {"event_ticker": event_ticker, "status": "open", "limit": 100})
    return data.get("markets", [])


MIN_PRICE      = 0.12   # mid below 12% → likely in-game (pre-game markets rarely go this low)
MAX_PRICE      = 0.88   # mid above 88% → likely in-game
PROP_MIN_PRICE = 0.08
PROP_MAX_PRICE = 0.92
PROP_MAX_EDGE  = 0.15   # props above 15% adj edge are almost certainly a line mismatch — cap separately from game-line MAX_EDGE
# Strikeouts (KXMLBKS) get a MUCH tighter cap than the generic prop cap. The real,
# validated strikeout edge is small (calibrated +3.1pp; live edges cluster 2–4%).
# Anything above ~8% has never been a genuine K edge — it's a name-collision
# (Eduardo vs Grayson Rodriguez, 2026-08-04) or a stale/pre-lineup Pinnacle line.
# This is the automation-critical backstop: autonomous execution acts on KXMLBKS
# only, so a phantom K edge is exactly what must never reach a real order.
STRIKEOUT_MAX_EDGE = 0.08

# Pitcher Outs (KXMLBOUTS): scan ONLY whole-inning lines (user call 2026-08-11).
# Outs run 3-per-inning, so a Kalshi "N+ Outs Recorded" market lands on a real
# managerial decision point only when N is a multiple of 3:
#     floor_strike 14.5 -> "15+ outs" -> exactly 5.0 innings (win qualification)
#     floor_strike 17.5 -> "18+ outs" -> exactly 6.0 innings (quality start)
# Mid-inning lines (13+, 16+, 17+, 19+ ...) need the starter pulled PART WAY
# through an inning, which managers rarely choose to do — so those outcomes hinge
# on a mid-inning blowup/injury the model can't see, rather than on pitcher
# quality it can. This is the same bullpen-hook structural risk already flagged
# for this market (see OUTS_HIGH_EDGE_THRESHOLD in kalshi_ev_ui.py), attacked at
# the market-selection level instead of the sizing level.
# Live record when this shipped (n=14, small — directional support, not proof):
# whole-inning 2W-2L / -$0.53   vs   mid-inning 2W-8L / -$38.03.
# Live ladder check the same day: this keeps 7 of 12 open outs markets, with
# 17.5 the single most-offered line (6 of 12).
# Deliberately an explicit pair, not a general `(N+0.5) % 3 == 0` rule — 5 and 6
# innings are the meaningful thresholds; 4-inning (11.5) and 7+ inning (20.5,
# 23.5) whole-inning lines are rarer and a different situation. Add them here if
# that changes.
OUTS_SCAN_LINES = frozenset({14.5, 17.5})


def kalshi_prices(mkt: dict) -> Optional[Tuple[float, float]]:
    """Return (yes_bid, yes_ask) in [0,1], or None if unavailable / out of bounds.

    Requires a live two-sided order book (both bid AND ask present).
    We do NOT fall back to last_price — that's a historical trade, not a
    current executable price.  Near game time, market makers pull their
    quotes and both sides go to 0/None.  Falling back to last_price in
    that window produces stale-data ghost edges that don't exist in the
    real order book.
    """
    try:
        bid = float(mkt.get("yes_bid_dollars") or 0)
        ask = float(mkt.get("yes_ask_dollars") or 0)
    except (TypeError, ValueError):
        bid, ask = 0.0, 0.0

    if bid <= 0 or ask <= 0:
        bid_c = mkt.get("yes_bid") or 0
        ask_c = mkt.get("yes_ask") or 0
        bid, ask = bid_c / 100, ask_c / 100

    # Both sides must be live — no last_price fallback.
    if bid <= 0 or ask <= 0:
        return None
    if bid > ask:
        bid, ask = ask, bid

    mid = (bid + ask) / 2
    if mid < MIN_PRICE or mid > MAX_PRICE:
        return None

    return bid, ask


# ── The Odds API — multi-book ─────────────────────────────────────────────────
def fetch_book_odds(sport: str, include_h2h: bool = False, include_spreads: bool = True) -> Tuple[List[dict], str]:
    """
    Fetch spreads / totals (+ h2h if requested) from Pinnacle only.
    Only sharp-book data is used for fair-value — DK/FanDuel have 0 weight.

    h2h was removed 2026-06 (not used for fair-value, saved ~1 credit/call) and
    is now opt-in via include_h2h — MLB moneyline (2026-07) needs it for h2h
    consensus; other callers (WNBA, etc.) default False so they don't pick up
    the extra ~1 credit/call.

    include_spreads defaults True for backward compat. MLB passes False as of
    2026-08-12 (KXMLBSPREAD paused — zero bets ever produced, see _run_scan()
    comment). Odds API bills 1 credit per market key actually returned
    (measured live 2026-08-12, not the stale "spreads+totals=1cr" comment this
    replaced) — each market dropped from the string is a real credit saved.
    """
    sharp_books = ",".join(k for k, w in BOOK_WEIGHTS.items() if w > 0)
    _parts = []
    if include_h2h:
        _parts.append("h2h")
    if include_spreads:
        _parts.append("spreads")
    _parts.append("totals")
    markets = ",".join(_parts)
    r = requests.get(f"{ODDS_BASE}/sports/{sport}/odds", params={
        "apiKey":     ODDS_API_KEY,
        "bookmakers": sharp_books,
        "markets":    markets,
        "oddsFormat": "american",
    }, timeout=15)
    r.raise_for_status()
    _record_odds_usage(r)
    remaining = r.headers.get("x-requests-remaining", "?")
    return r.json(), remaining


# Keep old name as alias so UI import still works
def fetch_pinnacle_odds(sport: str) -> Tuple[List[dict], str]:
    return fetch_book_odds(sport)


def fetch_game_scores(sport: str, days_from: int = 2) -> List[dict]:
    r = requests.get(
        f"{ODDS_BASE}/sports/{sport}/scores",
        params={"apiKey": ODDS_API_KEY, "daysFrom": days_from},
        timeout=15,
    )
    r.raise_for_status()
    return [g for g in r.json() if g.get("completed")]


def fetch_odds_events_list(sport: str) -> List[dict]:
    r = requests.get(f"{ODDS_BASE}/sports/{sport}/events", params={
        "apiKey": ODDS_API_KEY,
    }, timeout=15)
    r.raise_for_status()
    return r.json()


def fetch_player_prop_odds_event(sport: str, event_id: str, markets: str = None) -> dict:
    """
    Fetch player-prop odds for one event from all books.
    Falls back through books if earlier ones have no data.
    Costs 1 Odds API credit per call.
    """
    if markets is None:
        markets = "pitcher_strikeouts,batter_hits,batter_total_bases,batter_rbis"
    # Fetch ALL configured books (incl. DraftKings/FanDuel/BetMGM/BetRivers/
    # Fanatics, all weight 0). They don't influence the main Pinnacle-anchored
    # fair value, but they're needed to cross-check Pinnacle (the sanity-
    # shadow guard) and, for NFL specifically, to form a retail-consensus
    # fallback fair value on rungs Pinnacle never prices at all (see
    # build_all_player_props's retail_fallback_books param). Adding books to
    # the same market/region call costs no extra Odds API credits.
    sharp_books = ",".join(BOOK_WEIGHTS.keys())
    r = requests.get(
        f"{ODDS_BASE}/sports/{sport}/events/{event_id}/odds",
        params={
            "apiKey":     ODDS_API_KEY,
            "bookmakers": sharp_books,
            "markets":    markets,
            "oddsFormat": "american",
        },
        timeout=15,
    )
    if r.status_code not in (404, 422):
        r.raise_for_status()
        _record_odds_usage(r)
        data = r.json()
        remaining = r.headers.get("x-requests-remaining", "?")
        if any(bm.get("markets") for bm in data.get("bookmakers", [])):
            books_found = [bm["key"] for bm in data.get("bookmakers", []) if bm.get("markets")]
            print(f"    Props fetched {books_found}  |  credits left: {remaining}")
            return data
    return {}


# ── No-vig probability helpers ───────────────────────────────────────────────
def american_to_implied(odds: float) -> float:
    return 100 / (odds + 100) if odds > 0 else abs(odds) / (abs(odds) + 100)


def no_vig_prob(odds_a: float, odds_b: float) -> Tuple[float, float]:
    """Return (p_a, p_b) after removing bookmaker vig — PROPORTIONAL method.

    Divides each side's raw implied probability by their sum, implicitly
    assuming the book spreads margin evenly across both sides. This is what
    LIVE pricing uses. It carries a favorite-longshot bias (overstates the
    longshot, understates the favorite; worst on lopsided lines) — the reason
    shin_devig_prob / power_devig_prob exist below.
    """
    pa = american_to_implied(odds_a)
    pb = american_to_implied(odds_b)
    total = pa + pb
    return pa / total, pb / total


# ── Alternative de-vig methods — NOT wired into live pricing ──────────────────
# Added 2026-07-14 for the forward-capture de-vig study. Live pricing still uses
# no_vig_prob (proportional). These exist so the OFFLINE backtest (and a possible
# future go-live) can recompute fair value under Shin / power de-vig from the raw
# odds we now capture per bet (see devig_inputs). Do NOT call these from the
# scan/pricing path — the whole point of the study is to keep proportional live
# and compare methods out-of-sample before changing anything.
def shin_devig_prob(odds_a: float, odds_b: float, _iters: int = 60) -> Tuple[float, float]:
    """Shin's method: models the overround as the book pricing against informed
    money (fraction z), solved by bisection so sum(p_i) = 1:
        p_i(z) = [sqrt(z^2 + 4(1-z)*pi_i^2/S) - z] / (2(1-z)),  S = sum(pi_i).
    Shrinks the longshot side and inflates the favorite vs proportional,
    correcting the favorite-longshot bias; ~identical to proportional at a
    coin-flip line. Falls back to proportional if there's no overround (S<=1)
    or the bisection can't bracket a root (a real failure mode on 2-outcome
    markets — Shin was built for multi-runner books; flagged, not hidden)."""
    pi_a = american_to_implied(odds_a)
    pi_b = american_to_implied(odds_b)
    S = pi_a + pi_b
    if S <= 1.0:
        return no_vig_prob(odds_a, odds_b)

    def p_i(pi: float, z: float) -> float:
        if z >= 1.0 - 1e-12:
            return (pi * pi) / S
        return (math.sqrt(z * z + 4.0 * (1.0 - z) * (pi * pi) / S) - z) / (2.0 * (1.0 - z))

    def f(z: float) -> float:
        return p_i(pi_a, z) + p_i(pi_b, z) - 1.0

    lo, hi = 0.0, 1.0 - 1e-9
    f_lo, f_hi = f(lo), f(hi)
    if f_lo * f_hi > 0:
        return no_vig_prob(odds_a, odds_b)   # no bracketed root — bail to proportional
    for _ in range(_iters):
        mid = (lo + hi) / 2.0
        f_mid = f(mid)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    pa, pb = p_i(pi_a, (lo + hi) / 2.0), p_i(pi_b, (lo + hi) / 2.0)
    total = pa + pb
    if total <= 0:
        return no_vig_prob(odds_a, odds_b)
    return pa / total, pb / total


def shin_z(odds_a: float, odds_b: float, _iters: int = 60) -> Optional[float]:
    """Return the fitted Shin z (informed-money fraction) for a two-way line, or
    None if it can't be bracketed. Exposed for the instability audit — z near 0
    means ~no correction (Shin ≈ proportional); z<0 or undefined is the 2-outcome
    failure mode we want to count rather than silently swallow."""
    pi_a = american_to_implied(odds_a)
    pi_b = american_to_implied(odds_b)
    S = pi_a + pi_b
    if S <= 1.0:
        return 0.0

    def p_i(pi: float, z: float) -> float:
        if z >= 1.0 - 1e-12:
            return (pi * pi) / S
        return (math.sqrt(z * z + 4.0 * (1.0 - z) * (pi * pi) / S) - z) / (2.0 * (1.0 - z))

    def f(z: float) -> float:
        return p_i(pi_a, z) + p_i(pi_b, z) - 1.0

    lo, hi = 0.0, 1.0 - 1e-9
    f_lo, f_hi = f(lo), f(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(_iters):
        mid = (lo + hi) / 2.0
        f_mid = f(mid)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2.0


def power_devig_prob(odds_a: float, odds_b: float, _iters: int = 80) -> Tuple[float, float]:
    """Power (logarithmic) method: find exponent k with pi_a^k + pi_b^k = 1, then
    p_i = pi_i^k. Also de-biases lopsided lines (favorite-longshot) but has no
    'z' parameter and no sqrt/near-singular term, so it can't blow up the way
    Shin can on 2-outcome markets — the lower-numerical-risk comparison. Since
    each pi<1, the sum is monotone decreasing in k, so a unique k>=1 exists
    whenever S>1; solved by bisection."""
    pi_a = american_to_implied(odds_a)
    pi_b = american_to_implied(odds_b)
    S = pi_a + pi_b
    if S <= 1.0 or pi_a <= 0 or pi_b <= 0:
        return no_vig_prob(odds_a, odds_b)
    lo, hi = 1.0, 50.0
    for _ in range(_iters):
        k = (lo + hi) / 2.0
        if pi_a ** k + pi_b ** k > 1.0:
            lo = k
        else:
            hi = k
    k = (lo + hi) / 2.0
    pa, pb = pi_a ** k, pi_b ** k
    total = pa + pb
    if total <= 0:
        return no_vig_prob(odds_a, odds_b)
    return pa / total, pb / total


def shin_devig_multi(implied: List[float], _iters: int = 90) -> List[float]:
    """N-way Shin de-vig. `implied` = per-outcome raw implied probabilities
    (sum > 1 by the vig). Returns fair probabilities summing to 1.

    This is the natural home of Shin's method: it was built for multi-runner
    books, and the 2-outcome case (shin_devig_prob above) is the awkward edge
    where it can fail to bracket. For 3-way soccer (home / draw / away) the
    solve is well-conditioned — f(0)=sqrt(S)-1 > 0 and f(1)=Σpi²/S < 1 for any
    realistic slate, so a root in z∈(0,1) always exists. Shin shrinks the
    longshot (the draw, usually) and inflates the favorite relative to the
    proportional de-vig, correcting the favorite-longshot bias that matters
    more on 3-way markets than on near-coin-flip 2-way lines.

    Falls back to proportional if there's no overround (S≤1), fewer than 2
    outcomes, a non-positive input, or z can't be bracketed (should not happen
    on a valid 3-way, but never fabricate a probability from a failed solve)."""
    S = sum(implied)
    n = len(implied)
    if S <= 1.0 or n < 2 or any(pi <= 0 for pi in implied):
        return [pi / S for pi in implied] if S > 0 else list(implied)

    def p_i(pi: float, z: float) -> float:
        if z >= 1.0 - 1e-12:
            return (pi * pi) / S
        return (math.sqrt(z * z + 4.0 * (1.0 - z) * (pi * pi) / S) - z) / (2.0 * (1.0 - z))

    def f(z: float) -> float:
        return sum(p_i(pi, z) for pi in implied) - 1.0

    lo, hi = 0.0, 1.0 - 1e-9
    f_lo, f_hi = f(lo), f(hi)
    if f_lo * f_hi > 0:
        return [pi / S for pi in implied]   # no bracketed root — proportional fallback
    for _ in range(_iters):
        mid = (lo + hi) / 2.0
        f_mid = f(mid)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    z = (lo + hi) / 2.0
    ps = [p_i(pi, z) for pi in implied]
    tot = sum(ps)
    return [p / tot for p in ps] if tot > 0 else [pi / S for pi in implied]


# ── Poisson total-goals helpers (soccer) ─────────────────────────────────────
# Soccer total goals are low-count and well-modelled by a Poisson on the match
# total (the sum of two independent team Poissons is itself Poisson). Pinnacle
# posts ONE total line per game; we de-vig it to an over-probability, fit the
# single λ that reproduces it, then price EVERY Kalshi over-x.5 rung off that λ.
# This mirrors the WNBA single-line extrapolation but with the discrete Poisson
# tail (goals are lumpy and low, so a Normal would misprice the tails). Caveat:
# real scorelines are mildly overdispersed/correlated vs pure Poisson, so far-
# out rungs are guarded (MLS_MAX_TOTAL_RUNGS) and MLS launches shadow-first.
def _poisson_cdf(k: int, lam: float) -> float:
    """P(X ≤ k) for X ~ Poisson(lam), computed by stable term recurrence."""
    if k < 0:
        return 0.0
    term = math.exp(-lam)
    cum = term
    for i in range(1, k + 1):
        term *= lam / i
        cum += term
    return cum


def poisson_over_prob(line: float, lam: float) -> float:
    """P(total goals > line) for a half-integer Kalshi line k.5 → P(X ≥ k+1).
    Kalshi over-x.5 rungs are always clean half lines (no push), so this is the
    right formula for PRICING them. For anchoring on a Pinnacle line (which may
    be Asian) use _poisson_asian_over below."""
    return 1.0 - _poisson_cdf(int(math.floor(line)), lam)


def total_market_resolved(line: float, goals_scored: int, is_final: bool):
    """Is an over/under-`line` totals market already mathematically decided by
    the live score? Returns (resolved: bool, over_won: Optional[bool]).
      • goals_scored > line  → Over is CERTAIN (resolved), regardless of time.
      • Full Time and the line was never reached → Under is certain (resolved).
      • otherwise still live/undecided → (False, None).
    A resolved market must NEVER be surfaced as an edge — its fair is 0 or 1, so
    any 'edge' vs a mid-range price is an artifact of a stale pregame number."""
    if goals_scored > line:
        return True, True
    if is_final:
        return True, False
    return False, None


def poisson_live_over_prob(line: float, lam_pregame: float,
                           goals_scored: int, minutes_elapsed: float) -> float:
    """Live-adjusted P(total goals > `line`) for an IN-PLAY, unresolved market.
    Goals already scored count for sure; only the REMAINING goals are random,
    at a rate scaled by the time left: λ_remaining = λ_pregame × (90−min)/90.
    The threshold on remaining goals is the residual line (line − goals_scored),
    which stays a clean half-line, so poisson_over_prob applies directly. Do NOT
    reuse the full 90-minute λ in-play — that ignores both the score and the
    clock and is what produces impossible fair values on decided games."""
    residual = line - goals_scored
    if residual < 0:               # already over — resolved (caller should gate)
        return 1.0
    frac = max(0.0, min(1.0, (90.0 - minutes_elapsed) / 90.0))
    if frac <= 0.0:                # no time left and not over → under certain
        return 0.0
    return poisson_over_prob(residual, lam_pregame * frac)


def _asian_over_components(line: float):
    """Decompose an Asian/soccer total line into clean (integer-push or half)
    legs with stake weights. Pinnacle prices soccer totals on QUARTER lines
    (~half of all lines: x.25 / x.75) which are literally a half-stake split
    across the two adjacent lines — e.g. 2.25 = ½·(over 2.0) + ½·(over 2.5).
    Half lines and integer (push) lines are a single leg."""
    n = math.floor(line)
    frac = round(line - n, 2)
    if abs(frac) < 1e-6:
        return [(1.0, float(n))]                        # integer push line
    if abs(frac - 0.5) < 1e-6:
        return [(1.0, n + 0.5)]                         # clean half line
    if abs(frac - 0.25) < 1e-6:
        return [(0.5, float(n)), (0.5, n + 0.5)]        # quarter: n.0 / n.5
    if abs(frac - 0.75) < 1e-6:
        return [(0.5, n + 0.5), (0.5, float(n + 1))]    # quarter: n.5 / (n+1).0
    return [(1.0, line)]                                 # unexpected — as-is


def _clean_over(clean_line: float, over_at) -> float:
    """Over-prob at a single clean line via a caller-supplied over_at(threshold,
    is_push): half lines (no push) → over_at(n, False); integer lines → the
    Pinnacle push-excluded conditional via over_at(n, True). Shared by the
    Poisson and bivariate-Poisson models so Asian-line handling is identical."""
    n = int(math.floor(clean_line))
    is_push = abs(clean_line - n) < 1e-6
    return over_at(n, is_push)


def _asian_over(line: float, over_at) -> float:
    """Stake-weighted over-prob for any Asian/half/integer line, given an
    over_at(threshold, is_push) primitive for clean lines."""
    return sum(w * _clean_over(cl, over_at) for w, cl in _asian_over_components(line))


def _poisson_over_at(lam: float):
    """over_at(threshold, is_push) primitive for a Poisson(λ) total."""
    def _f(n: int, is_push: bool) -> float:
        if is_push:                     # over 'n.0': P(X>n) conditional on X≠n
            pmf = math.exp(-lam) * lam ** n / math.factorial(n)
            return (1.0 - _poisson_cdf(n, lam)) / (1.0 - pmf) if pmf < 1.0 else 0.0
        return 1.0 - _poisson_cdf(n, lam)   # over 'n.5': P(X ≥ n+1)
    return _f


def _poisson_asian_over(line: float, lam: float) -> float:
    """P(over `line`) for a Poisson(λ) total, correct for Asian quarter lines."""
    return _asian_over(line, _poisson_over_at(lam))


def fit_poisson_lambda(pin_line: float, pin_over_prob: float) -> Optional[float]:
    """Solve for the Poisson mean λ that reproduces Pinnacle's de-vigged over
    probability at its posted line — correct for half, integer (push), AND
    Asian quarter lines (~half of soccer totals). Bisection on the monotonic
    over function."""
    if not (0.0 < pin_over_prob < 1.0) or pin_line <= 0:
        return None
    lo, hi = 0.05, 8.0
    if _poisson_asian_over(pin_line, lo) > pin_over_prob or _poisson_asian_over(pin_line, hi) < pin_over_prob:
        return None   # target outside plausible λ range — don't extrapolate a bad fit
    for _ in range(100):
        mid = (lo + hi) / 2.0
        if _poisson_asian_over(pin_line, mid) < pin_over_prob:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


# ── Bivariate Poisson (Dixon-Coles) scoreline model ──────────────────────────
# Fits home/away goal rates (λ_H, λ_A) from the Shin-devigged moneyline (the
# home/away split) + Pinnacle's total line (the sum), then prices EVERY market
# from one coherent joint score distribution. Honest scope note: because the
# sum of two independent Poissons is Poisson in the total, this does NOT
# materially change the moneyline (it's fit to reproduce Shin) or the total
# rungs (≈ the single-λ Poisson) vs. what we already compute. Its real value:
#   (1) the Dixon-Coles low-score correction (ρ) — pure Poisson underprices the
#       0-0 / 1-1 draw cluster, biasing the low UNDER rungs;
#   (2) it recovers λ_H and λ_A SEPARATELY, which is what unlocks the split-
#       dependent Kalshi markets we currently leave on the table — BTTS, team
#       totals, correct score, Asian spread — priced from the h2h+totals we
#       already fetch, at ZERO extra Odds-API credits;
#   (3) a moneyline-vs-total consistency check (a stale-line signal).
DC_RHO = -0.08   # Dixon-Coles low-score dependence prior (soccer-typical, ρ<0
                 # inflates 0-0/1-1 draws). Calibratable per-league from settled
                 # results later; a prior for now since 3 market constraints
                 # barely identify it.


def _dc_tau(x: int, y: int, lh: float, la: float, rho: float) -> float:
    """Dixon-Coles low-score correction factor (1 outside the 4 cells)."""
    if x == 0 and y == 0:
        return 1.0 - lh * la * rho
    if x == 0 and y == 1:
        return 1.0 + lh * rho
    if x == 1 and y == 0:
        return 1.0 + la * rho
    if x == 1 and y == 1:
        return 1.0 - rho
    return 1.0


def bivariate_scoreline(lh: float, la: float, rho: float = DC_RHO,
                        max_goals: int = 12) -> List[List[float]]:
    """Normalized joint pmf P[x][y] of (home goals, away goals) under a
    Dixon-Coles-corrected independent-Poisson model."""
    px = [math.exp(-lh) * lh ** x / math.factorial(x) for x in range(max_goals + 1)]
    py = [math.exp(-la) * la ** y / math.factorial(y) for y in range(max_goals + 1)]
    M = [[px[x] * py[y] * _dc_tau(x, y, lh, la, rho) for y in range(max_goals + 1)]
         for x in range(max_goals + 1)]
    tot = sum(sum(row) for row in M)
    return [[v / tot for v in row] for row in M] if tot > 0 else M


def _scoreline_summary(M: List[List[float]]):
    """(p_home, p_draw, p_away, total_pmf[]) from a scoreline matrix."""
    n = len(M)
    ph = pd = pa = 0.0
    total_pmf = [0.0] * (2 * n)
    for x in range(n):
        for y in range(n):
            p = M[x][y]
            if x > y:
                ph += p
            elif x == y:
                pd += p
            else:
                pa += p
            total_pmf[x + y] += p
    return ph, pd, pa, total_pmf


def _over_at_from_pmf(total_pmf: List[float]):
    """over_at(threshold, is_push) primitive from a total-goals pmf — reuses the
    same Asian-line machinery as the Poisson path."""
    def _f(n: int, is_push: bool) -> float:
        over = sum(total_pmf[n + 1:])
        if is_push:
            eq = total_pmf[n] if n < len(total_pmf) else 0.0
            return over / (1.0 - eq) if eq < 1.0 else 0.0
        return over
    return _f


def fit_bivariate_poisson(sh_home: float, sh_draw: float, sh_away: float,
                          pin_line: float, pin_over: float,
                          rho: float = DC_RHO) -> Optional[Tuple[float, float]]:
    """Fit (λ_H, λ_A) so the Dixon-Coles model reproduces the moneyline home/away
    split AND the total over-prob at Pinnacle's (possibly Asian) line. Alternating
    exact bisections on (λ_total, supremacy) — near-orthogonal, so it converges
    fast. Returns None if inputs are degenerate."""
    if not (0.0 < pin_over < 1.0) or pin_line <= 0 or (sh_home + sh_away) <= 0:
        return None
    hshare = sh_home / (sh_home + sh_away)      # target home win-share
    lam_tot, s = 2.6, 0.0
    for _outer in range(10):
        # (a) bisect λ_total to hit the total over-prob, holding supremacy s
        lo, hi = 0.4, 7.0
        for _ in range(36):
            mid = (lo + hi) / 2.0
            lh, la = max(0.03, (mid + s) / 2.0), max(0.03, (mid - s) / 2.0)
            _, _, _, tp = _scoreline_summary(bivariate_scoreline(lh, la, rho))
            if _asian_over(pin_line, _over_at_from_pmf(tp)) < pin_over:
                lo = mid
            else:
                hi = mid
        lam_tot = (lo + hi) / 2.0
        # (b) bisect supremacy to hit the home win-share, holding λ_total
        lo, hi = -lam_tot * 0.97, lam_tot * 0.97
        for _ in range(36):
            mid = (lo + hi) / 2.0
            lh, la = max(0.03, (lam_tot + mid) / 2.0), max(0.03, (lam_tot - mid) / 2.0)
            ph, _, pa, _ = _scoreline_summary(bivariate_scoreline(lh, la, rho))
            cur = ph / (ph + pa) if (ph + pa) > 0 else 0.5
            if cur < hshare:
                lo = mid
            else:
                hi = mid
        s = (lo + hi) / 2.0
    return max(0.03, (lam_tot + s) / 2.0), max(0.03, (lam_tot - s) / 2.0)


def bivariate_market_probs(lh: float, la: float, rho: float = DC_RHO) -> dict:
    """All fair probabilities derivable from the joint scoreline model. `over`
    is a callable over(line) valid for any half/integer/Asian line; the split-
    dependent markets (BTTS, team totals) are the ones the single-λ model can't
    produce."""
    M = bivariate_scoreline(lh, la, rho)
    ph, pd, pa, tpmf = _scoreline_summary(M)
    n = len(M)
    p_home0 = sum(M[0][y] for y in range(n))   # home fails to score
    p_away0 = sum(M[x][0] for x in range(n))   # away fails to score
    btts = 1.0 - p_home0 - p_away0 + M[0][0]   # both score = 1 − P(H=0) − P(A=0) + P(0,0)
    over_at = _over_at_from_pmf(tpmf)
    return {
        "home": ph, "draw": pd, "away": pa,
        "btts_yes": btts, "btts_no": 1.0 - btts,
        "over": lambda line: _asian_over(line, over_at),   # any line type
        "lambda_home": lh, "lambda_away": la,
        "total_pmf": tpmf,
    }


def prob_to_american(p: float) -> Optional[int]:
    """Convert a decimal (no-vig) probability to American odds.
    e.g. 0.60 → -150,  0.40 → +150,  0.50 → +100
    Returns None for invalid inputs.
    """
    if p is None or p <= 0.0 or p >= 1.0:
        return None
    if p >= 0.5:
        return round(-p / (1.0 - p) * 100)
    else:
        return round((1.0 - p) / p * 100)


def _build_per_book_novig(books_detail: Dict[str, float], side: str) -> Dict[str, dict]:
    """
    Given books_detail {"pinnacle": 0.58, "draftkings": 0.57, ...} where each value
    is the no-vig probability for the YES/over side, return a per-book breakdown:
      {
        "pinnacle":   {"yes_prob": 0.58, "no_prob": 0.42,
                       "yes_american": -138, "no_american": +138},
        "draftkings": {...},
        ...
      }
    The `side` parameter ("YES"/"NO") is included for the caller's reference but
    all four fields are always populated.
    """
    result: Dict[str, dict] = {}
    for book, yes_p in books_detail.items():
        if not isinstance(yes_p, float):
            continue
        no_p = 1.0 - yes_p
        result[book] = {
            "yes_prob":     round(yes_p, 4),
            "no_prob":      round(no_p, 4),
            "yes_american": prob_to_american(yes_p),
            "no_american":  prob_to_american(no_p),
        }
    return result


def _validate_book_consensus(
    books_detail: Dict[str, float],
    side: str,
    k_side: float,
    fair_source: str = "exact",
) -> Tuple[bool, str]:
    """
    Validate that Pinnacle AND at least one of DraftKings / FanDuel both
    indicate value on the same side before we count a bet as +EV.

    books_detail: {book_key: yes_side_no_vig_prob}  (canonical YES probability)
    side:   "YES" or "NO" — the proposed bet direction
    k_side: Kalshi ask price for the bet side (tradeable cost)
    fair_source: "exact" (default, Pinnacle-anchored) or "retail_consensus"
        (see build_all_player_props's retail_fallback_books) -- routes to a
        different validation branch below since there's no Pinnacle to check.

    A book "indicates value on a side" when its no-vig probability for that
    side exceeds the Kalshi price you would pay to buy it.

    Returns (is_valid: bool, reason: str).
      is_valid=True  → reason is ""
      is_valid=False → reason explains why the bet was rejected
    """
    def _side_prob(book: str) -> Optional[float]:
        """Return this book's no-vig prob for the bet side."""
        p_yes = books_detail.get(book)
        if p_yes is None:
            return None
        return p_yes if side == "YES" else 1.0 - p_yes

    if fair_source == "retail_consensus":
        # No Pinnacle by construction. Substitute bar: a STRICT MAJORITY of
        # the books that formed the consensus average must themselves
        # individually confirm value on this side, not just the average --
        # protects against one outlier (e.g. a stale promotional line)
        # dragging the average past the Kalshi price while most of the
        # contributing books actually disagree.
        sides = [_side_prob(bk) for bk in books_detail]
        sides = [s for s in sides if s is not None]
        if len(sides) < 2:
            return False, "retail consensus: fewer than 2 books with usable prices"
        confirming = sum(1 for s in sides if s > k_side)
        if confirming * 2 <= len(sides):
            return False, f"retail consensus: only {confirming}/{len(sides)} books individually confirm {side}"
        return True, f"Retail consensus ({confirming}/{len(sides)} books confirm {side})"

    pin_p = _side_prob("pinnacle")
    dk_p  = _side_prob("draftkings")
    fd_p  = _side_prob("fanduel")

    opp_side = "NO" if side == "YES" else "YES"

    # ── 1. Pinnacle must be present and must confirm the bet side ─────────
    if pin_p is None:
        return False, "Pinnacle odds not available — cannot validate direction"

    if pin_p <= k_side:
        return (
            False,
            f"Pinnacle does not confirm {side} "
            f"(PIN {pin_p:.1%} ≤ Kalshi {k_side:.1%}; "
            f"Pinnacle implies {opp_side} has value instead)",
        )

    # ── 2. Classify each retail book as confirming, neutral, or disagreeing ─
    #   confirm  : book's no-vig prob for bet side > Kalshi price  → sees +EV on our side
    #   disagree : book's no-vig prob for bet side < Kalshi price  → sees +EV on opposite side
    #   neutral  : probability ≈ Kalshi price (within 0.5pp rounding)
    confirm_books:  List[str] = []
    disagree_books: List[str] = []

    retail = [("draftkings", dk_p, "DraftKings"), ("fanduel", fd_p, "FanDuel")]
    for bkey, bp, bname in retail:
        if bp is None:
            continue
        if bp > k_side:
            confirm_books.append(bname)
        elif bp < k_side:
            disagree_books.append(bname)
        # bp == k_side → neutral (skip)

    # ── 3. Reject if retail books actively disagree and none confirm ──────
    if disagree_books and not confirm_books:
        parts = []
        for bkey, bp, bname in retail:
            if bp is not None:
                parts.append(f"{bname}={bp:.1%}")
        return (
            False,
            f"Books disagree on direction: Pinnacle confirms {side} "
            f"but {' and '.join(disagree_books)} indicate {opp_side} "
            f"({', '.join(parts)}; Kalshi={k_side:.1%})",
        )

    # ── 4. Retail confirmation (DK/FD) — optional when not fetched ──────────
    # If retail books are available, at least one must confirm.
    # If none are available (Pinnacle-only mode), Pinnacle alone is sufficient.
    available_retail = [(bname, bp) for _, bp, bname in retail if bp is not None]
    if available_retail and not confirm_books:
        detail = ", ".join(f"{n}={p:.1%}" for n, p in available_retail)
        return (
            False,
            f"Neither DraftKings nor FanDuel confirms value on {side} "
            f"({detail} ≤ Kalshi {k_side:.1%})",
        )

    # ── 5. Valid — build a short confirmation string for the edge payload ─
    confirmed_by = ["Pinnacle"] + confirm_books
    return True, f"Confirmed by {' + '.join(confirmed_by)}"


def _weighted_consensus(probs_by_book: Dict[str, float]) -> Tuple[float, List[str]]:
    """
    Compute a weighted-average probability from available books.
    Renormalises weights if some books are missing.
    Returns (consensus_prob, list_of_books_used).
    """
    total_w = sum(BOOK_WEIGHTS[b] for b in probs_by_book if b in BOOK_WEIGHTS)
    if total_w == 0:
        return 0.0, []
    consensus = sum(BOOK_WEIGHTS[b] * p for b, p in probs_by_book.items()
                    if b in BOOK_WEIGHTS) / total_w
    return consensus, sorted(probs_by_book.keys())


# ── Consensus game index ─────────────────────────────────────────────────────
def build_consensus_game_index(
    games: List[dict],
    total_range: Tuple[float, float] = (0, 9999),
    spread_limit: float = 99,
) -> Dict[str, dict]:
    """
    Build { normalised_team_name: game_info } with weighted-consensus probabilities.

    game_info["spread"][team] = (consensus_prob, anchor_point, per_book_detail)
      anchor_point: Pinnacle's spread point if available, else first available book's
      per_book_detail: {"pinnacle": 0.58, "draftkings": 0.57, ...}

    game_info["total"] = {
        "over_point":  float,          # Pinnacle line (or best fallback)
        "over_prob":   float,          # weighted consensus
        "under_prob":  float,
        "books_used":  [str, ...],
        "per_book":    {"pinnacle": {"over_prob": ..., "under_prob": ..., "over_point": ...}, ...}
    }
    """
    index: Dict[str, dict] = {}

    for game in games:
        home, away = game["home_team"], game["away_team"]
        info: dict = {
            "home": home, "away": away,
            "h2h": {}, "spread": {}, "total": {},
        }

        # ── Collect per-book data ────────────────────────────────────────────
        bk_spread: Dict[str, Dict[str, Tuple[float, float]]] = {}
        # bk_spread[book][team] = (no_vig_prob, spread_point)

        bk_total: Dict[str, dict] = {}
        # bk_total[book] = {over_point, over_prob, under_prob}  (most-central line)

        pin_total_lines: Dict[float, dict] = {}
        # pin_total_lines[line] = {over_prob, under_prob}  — ALL Pinnacle lines stored

        pin_spread_lines: Dict[str, Dict[float, float]] = {}
        # pin_spread_lines[team][abs_spread] = no_vig_cover_prob
        # Populated from alternate_spreads — every Pinnacle line where that
        # team is listed at a negative spread (i.e. favored to cover by that margin).
        # Used for direct-match spread fair value — no Gaussian inference.

        pin_spread_points: Dict[str, float] = {}  # team → Pinnacle main spread point
        pin_total_point: Optional[float] = None

        for bm in game.get("bookmakers", []):
            bkey = bm["key"]
            if bkey not in BOOK_WEIGHTS:
                continue

            for mkt in bm.get("markets", []):
                mtype = mkt.get("key")
                outs  = mkt.get("outcomes", [])

                # ── h2h (moneyline) ────────────────────────────────────────
                if mtype == "h2h" and len(outs) == 2:
                    pa, pb = no_vig_prob(outs[0]["price"], outs[1]["price"])
                    # store per-book h2h probs but don't build consensus here
                    # (h2h isn't used directly for fair-value calc in scan_sport)
                    info["h2h"].setdefault(outs[0]["name"], {})[bkey] = pa
                    info["h2h"].setdefault(outs[1]["name"], {})[bkey] = pb

                # ── spreads + alternate_spreads ────────────────────────────
                # alternate_spreads returns every Pinnacle line (-0.5, -1.5,
                # -2.5 …) so we can match the Kalshi threshold directly.
                # For each outcome where point < 0 (team favored to cover by
                # that margin), store the no-vig cover probability directly —
                # no Gaussian inference needed.
                elif mtype in ("spreads", "alternate_spreads") and len(outs) == 2:
                    pt0 = float(outs[0].get("point") or 0)
                    if abs(pt0) > spread_limit:
                        continue
                    pa, pb = no_vig_prob(outs[0]["price"], outs[1]["price"])
                    probs = [(outs[0]["name"], pa, float(outs[0].get("point", 0))),
                             (outs[1]["name"], pb, float(outs[1].get("point", 0)))]
                    # Main spread: update consensus anchor
                    if mtype == "spreads":
                        if bkey not in bk_spread:
                            bk_spread[bkey] = {}
                        bk_spread[bkey][outs[0]["name"]] = (pa, float(outs[0].get("point", 0)))
                        bk_spread[bkey][outs[1]["name"]] = (pb, float(outs[1].get("point", 0)))
                        if bkey == "pinnacle":
                            for o in outs:
                                pin_spread_points[o["name"]] = float(o.get("point", 0))
                    # All spread lines (main + alternate): store Pinnacle cover probs
                    # Only store entries where point < 0, meaning this team is
                    # posted as the "favorite" to cover by that margin.
                    if bkey == "pinnacle":
                        for tname, cov_prob, pt in probs:
                            if pt < 0:
                                abs_pt = abs(pt)
                                if tname not in pin_spread_lines:
                                    pin_spread_lines[tname] = {}
                                pin_spread_lines[tname][abs_pt] = cov_prob

                # ── totals + alternate_totals ──────────────────────────────
                # alternate_totals returns every Pinnacle line (7.5, 8.5, 9.5,
                # 10.5 …) so we can match the Kalshi threshold directly.
                # Pinnacle's alternate prices already embed all venue/weather/
                # matchup effects — no Gaussian inference needed.
                elif mtype in ("totals", "alternate_totals") and len(outs) >= 2:
                    over  = next((o for o in outs if o["name"] == "Over"),  None)
                    under = next((o for o in outs if o["name"] == "Under"), None)
                    if not (over and under):
                        continue
                    pt = float(over.get("point") or 0)
                    if not (total_range[0] <= pt <= total_range[1]):
                        continue
                    po, pu = no_vig_prob(over["price"], under["price"])
                    # For the main total line: track the most-central line per book
                    # (alternate lines don't update the consensus anchor)
                    if mtype == "totals":
                        mid_range = (total_range[0] + total_range[1]) / 2
                        existing  = bk_total.get(bkey, {}).get("over_point")
                        if existing is None or abs(pt - mid_range) < abs(existing - mid_range):
                            bk_total[bkey] = {"over_point": pt, "over_prob": po, "under_prob": pu}
                        if bkey == "pinnacle":
                            pin_total_point = pt
                    # Store ALL Pinnacle lines (main + alternate) for direct matching
                    if bkey == "pinnacle":
                        pin_total_lines[pt] = {"over_prob": po, "under_prob": pu}

        # ── Build consensus spread ───────────────────────────────────────────
        all_spread_teams: set = set()
        for bd in bk_spread.values():
            all_spread_teams.update(bd.keys())

        for team in all_spread_teams:
            per_book_probs: Dict[str, float] = {}
            anchor_point: Optional[float] = pin_spread_points.get(team)

            for bkey, bd in bk_spread.items():
                if team in bd:
                    prob, pt = bd[team]
                    per_book_probs[bkey] = prob
                    if anchor_point is None:
                        anchor_point = pt  # fallback to first available book

            if not per_book_probs or anchor_point is None:
                continue

            consensus_p, books_used = _weighted_consensus(per_book_probs)
            # Safety: require at least Pinnacle alone, or 2+ books, to trust the line
            has_pinnacle = "pinnacle" in per_book_probs
            if not has_pinnacle and len(per_book_probs) < 2:
                continue  # single non-Pinnacle book — not reliable enough

            info["spread"][team] = (consensus_p, anchor_point, per_book_probs)

        # ── Build consensus total ─────────────────────────────────────────────
        if bk_total:
            over_probs:  Dict[str, float] = {bk: td["over_prob"]  for bk, td in bk_total.items()}
            under_probs: Dict[str, float] = {bk: td["under_prob"] for bk, td in bk_total.items()}

            cons_over, books_used = _weighted_consensus(over_probs)
            cons_under, _         = _weighted_consensus(under_probs)

            # Renormalise (should already sum to ~1)
            s = cons_over + cons_under
            if s > 0:
                cons_over  /= s
                cons_under /= s

            # Anchor point: Pinnacle's line, or closest available
            if pin_total_point is not None:
                anchor_pt = pin_total_point
            else:
                anchor_pt = next(iter(bk_total.values()))["over_point"]

            has_pinnacle = "pinnacle" in bk_total
            if has_pinnacle or len(bk_total) >= 2:
                info["total"] = {
                    "over_point":  anchor_pt,
                    "over_prob":   cons_over,
                    "under_prob":  cons_under,
                    "books_used":  books_used,
                    "per_book":    bk_total,
                    # All Pinnacle lines keyed by point value — used in scan_sport
                    # to prefer exact-match over equivalence-rule when possible
                    "pin_lines":   pin_total_lines,
                }

        # Store all Pinnacle alternate spread lines for direct matching in scan_sport
        if pin_spread_lines:
            info["spread_pin_lines"] = pin_spread_lines

        # ── Build consensus moneyline (h2h) ──────────────────────────────────────
        # Restructure info["h2h"] from {team: {book: prob}} to
        # {team: (consensus_prob, per_book_probs)} — same shape as spread entries.
        h2h_raw = info.get("h2h", {})
        info["h2h"] = {}
        for team, per_book in h2h_raw.items():
            has_pinnacle = "pinnacle" in per_book
            if not has_pinnacle and len(per_book) < 2:
                continue
            consensus_p, _ = _weighted_consensus(per_book)
            info["h2h"][team] = (consensus_p, per_book)

        # Skip games that have already commenced
        ct_str = game.get("commence_time", "")
        game_date = ""
        if ct_str:
            try:
                ct = datetime.fromisoformat(ct_str.replace("Z", "+00:00"))
                if ct < datetime.now(timezone.utc):
                    continue
                # Index by ET date, not UTC date.  Kalshi tickers encode dates in ET,
                # so the index key must also use ET to prevent consecutive-day collisions.
                # Example: LAD@SD 9:40pm ET May 19 = 1:40am UTC May 20 → without this
                # fix, it's indexed as 2026-05-20 and matches Kalshi's May 20 ticker.
                et_offset = timedelta(hours=(4 if 4 <= ct.month <= 10 else 5))
                game_date = (ct - et_offset).strftime("%Y-%m-%d")
            except ValueError:
                pass

        # Key by team+date to handle doubleheaders / same-day games.
        # Also store a bare-team fallback for any code that doesn't have the date.
        info["_game_date"] = game_date   # embed date so _find_game can cross-check
        # Raw Pinnacle commence_time (ISO, UTC) — the only reliable per-game start
        # time for sports whose Kalshi ticker omits it (NBA/WNBA; MLB's ticker
        # already encodes start time via _parse_ticker_start_time and doesn't need
        # this). Was computed above (ct_str) just to filter/date-key, then
        # discarded — now persisted so bet-creation can use it as a game_time
        # fallback instead of leaving game_time=None. See WNBA CLV fix 2026-07-17.
        info["commence_time"] = ct_str or None
        for team in [home, away]:
            nteam = _norm(team)
            if game_date:
                index[f"{nteam}_{game_date}"] = info
            # Bare-team fallback: keep the entry with more spread data (richer)
            existing = index.get(nteam, {})
            if len(info["spread"]) >= len(existing.get("spread", {})):
                index[nteam] = info

    return index


# Keep old name as alias
def build_game_index(
    games: List[dict],
    total_range: Tuple[float, float] = (0, 9999),
    spread_limit: float = 99,
) -> Dict[str, dict]:
    return build_consensus_game_index(games, total_range, spread_limit)


# ── Correlation control ───────────────────────────────────────────────────────
def _apply_correlation_control(
    edges: List[dict],
    max_per_group: int = MAX_BETS_PER_GROUP,
) -> List[dict]:
    """
    Limit to max_per_group bets per (matchup, mkt_type) group.

    Moneyline is hard-capped at 1 regardless of max_per_group. A spread/total
    group can legitimately hold 2 different Kalshi thresholds on the same
    line — but moneyline's two "different" edges (Team A YES, Team B YES) are
    mutually exclusive outcomes of the SAME game on two SEPARATE ticker
    markets (no shared-ticker relationship for the existing same-ticker
    reversal guard to catch). Funding both is a guaranteed-bad double bet, not
    a hedge. Added 2026-07-14 alongside the MLB moneyline (KXMLBGAME) wiring.

    Input should already be sorted by adj. edge descending.
    """
    group_counts: Dict[tuple, int] = {}
    result = []
    for e in edges:
        mtype = e.get("mkt_type", "")
        key = (e.get("matchup", ""), mtype)
        cap = 1 if mtype == "moneyline" else max_per_group
        cnt = group_counts.get(key, 0)
        if cnt < cap:
            group_counts[key] = cnt + 1
            result.append(e)
    return result


# ── Pre-execution EV recheck ─────────────────────────────────────────────────
def recheck_ev(ticker: str, fair_prob: float, side: str) -> Optional[dict]:
    """
    Re-fetch the latest Kalshi price for `ticker` and recompute adjusted EV.

    Returns a dict with updated metrics if the bet still qualifies, else None.
    Discard the bet if:
      - price is unavailable
      - adjusted EV fell below EDGE_THRESHOLD
    """
    try:
        mkt_data = kalshi_get(f"/markets/{ticker}")
        mkt = mkt_data.get("market", mkt_data)
        prices = kalshi_prices(mkt)
    except Exception as e:
        print(f"  recheck_ev ERROR [{ticker}]: {e}")
        return None

    if prices is None:
        print(f"  recheck_ev: no price for {ticker} — discarding")
        return None

    yes_bid, yes_ask = prices

    if side == "YES":
        raw_edge = fair_prob - yes_ask
        k_price  = yes_ask
        fee_cost = KALSHI_FEE_RATE * fair_prob * (1 - yes_ask)
    else:
        raw_edge = (1 - fair_prob) - (1 - yes_bid)
        k_price  = 1 - yes_bid
        fee_cost = KALSHI_FEE_RATE * (1 - fair_prob) * yes_bid

    adj_edge = (raw_edge - fee_cost) * (1 - EV_HAIRCUT)

    if adj_edge < EDGE_THRESHOLD or adj_edge > MAX_EDGE or k_price < MIN_KALSHI_PRICE:
        print(f"  recheck_ev: {ticker} {side} — edge {adj_edge:.1%} out of range [{EDGE_THRESHOLD:.0%}–{MAX_EDGE:.0%}] or price {k_price:.2f} below floor, discarding")
        return None

    return {
        "ticker":     ticker,
        "side":       side,
        "k_price":    round(k_price, 4),
        "raw_edge":   round(raw_edge, 4),
        "adj_edge":   round(adj_edge, 4),
        "rechecked_at": datetime.now(timezone.utc).isoformat(),
    }



def validate_bet(edge: dict, max_age_seconds: int = 600) -> dict:
    """
    Pre-execution validation — call this immediately before placing any bet.

    Re-fetches both the current Kalshi price AND Pinnacle's latest odds, then
    reports exactly what has changed since the edge was first flagged and
    whether it is still valid to bet on.

    Args:
        edge:            The edge dict produced by scan_sport() / stored in _bets
        max_age_seconds: Reject if flagged more than this many seconds ago (default 10 min)

    Returns a dict with:
        valid          bool   — True only if safe to bet right now
        reason         str    — Human-readable verdict
        kalshi_moved   float  — How much Kalshi price changed (pp), + = moved against us
        fair_moved     float  — How much fair value changed (pp), + = edge improved
        edge_now       float  — Current adjusted edge (post-haircut), None if unavailable
        edge_was       float  — Edge at flag time
        kalshi_now     float  — Current Kalshi ask/bid price for the side
        kalshi_was     float  — Kalshi price at flag time
        fair_now       float  — Current fair probability (re-fetched from Pinnacle)
        fair_was       float  — Fair probability at flag time
        age_seconds    int    — Seconds since edge was flagged
        staleness_ok   bool   — False if edge is older than max_age_seconds
    """
    result: dict = {
        "valid": False,
        "reason": "",
        "kalshi_moved": None,
        "fair_moved": None,
        "edge_now": None,
        "edge_was": round(edge.get("edge", edge.get("adj_edge", 0)) * 100, 2),
        "kalshi_now": None,
        "kalshi_was": round(edge.get("kalshi", edge.get("kalshi_price", 0)) * 100, 1),
        "fair_now": None,
        "fair_was": round(edge.get("fair", 0) * 100, 1),
        "age_seconds": None,
        "staleness_ok": True,
    }

    ticker  = edge.get("ticker", "")
    side    = edge.get("side", "YES")
    fair_was = edge.get("fair", 0)
    edge_was = edge.get("edge", edge.get("adj_edge", 0))

    # ── 1. Staleness check ────────────────────────────────────────────────────
    flagged_at = edge.get("flagged_at") or edge.get("kalshi_price_ts", "")
    if flagged_at:
        try:
            flag_dt = datetime.fromisoformat(flagged_at)
            age = (datetime.now(timezone.utc) - flag_dt).total_seconds()
            result["age_seconds"] = int(age)
            if age > max_age_seconds:
                result["staleness_ok"] = False
                result["reason"] = (
                    f"STALE — flagged {int(age)}s ago (limit {max_age_seconds}s). "
                    f"Re-scan before betting."
                )
                return result
        except ValueError:
            pass

    # ── 2. Re-fetch current Kalshi price ──────────────────────────────────────
    try:
        mkt_data = kalshi_get(f"/markets/{ticker}")
        mkt = mkt_data.get("market", mkt_data)

        # Check if market already resolved
        if mkt.get("result"):
            result["reason"] = f"MARKET RESOLVED — result: {mkt['result'].upper()}"
            return result

        # Check market is still active
        if mkt.get("status") not in ("active", "open"):
            result["reason"] = f"MARKET NOT ACTIVE — status: {mkt.get('status', '?')}"
            return result

        prices = kalshi_prices(mkt)
        if prices is None:
            result["reason"] = "NO KALSHI PRICE — market may be illiquid"
            return result

        yes_bid, yes_ask = prices
        kalshi_now = yes_ask if side == "YES" else (1 - yes_bid)
        result["kalshi_now"] = round(kalshi_now * 100, 1)

        kalshi_was_dec = edge.get("kalshi", edge.get("kalshi_price", 0))
        kalshi_moved_pp = round((kalshi_now - kalshi_was_dec) * 100, 1)
        result["kalshi_moved"] = kalshi_moved_pp  # positive = price rose (worse for YES bets)

    except Exception as exc:
        result["reason"] = f"KALSHI API ERROR — {exc}"
        return result

    # ── 3. Re-fetch Pinnacle fair value ───────────────────────────────────────
    try:
        odds_sport  = edge.get("odds_sport", "")
        mkt_type    = edge.get("mkt_type", "")
        matchup     = edge.get("matchup", "")

        # Determine sport from ticker prefix if not stored on edge
        if not odds_sport:
            t = ticker.upper()
            if "KXMLB" in t:
                odds_sport = "baseball_mlb"
            elif "KXNBA" in t:
                odds_sport = "basketball_nba"
        fair_now = None
        if odds_sport:
            games, _ = fetch_book_odds(odds_sport)
            # Find this specific game
            away_raw = matchup.split(" @ ")[0].strip() if " @ " in matchup else ""
            home_raw = matchup.split(" @ ")[1].strip() if " @ " in matchup else ""
            game_date = _parse_ticker_date(ticker)
            index = build_consensus_game_index(games)
            game_info = _find_game(away_raw, home_raw, index, game_date)

            if game_info and mkt_type == "total":
                total_info = game_info.get("total", {})
                threshold  = edge.get("threshold") or edge.get("pin_line")
                # Try to extract threshold from title if not stored
                if threshold is None:
                    import re as _re
                    m = _re.search(r">(\d+\.?\d*)", edge.get("title", ""))
                    if m:
                        threshold = float(m.group(1))
                if threshold is not None and total_info:
                    pin_lines = total_info.get("pin_lines", {})
                    for pt, probs in pin_lines.items():
                        if abs(pt - threshold) <= 0.25:
                            fair_now = probs["over_prob"] if side == "YES" else probs["under_prob"]
                            break
                    if fair_now is None:
                        fair_now = total_info.get("over_prob") if side == "YES" else total_info.get("under_prob")

            elif game_info and mkt_type == "moneyline":
                team_name = edge.get("team_name", "")
                h2h = game_info.get("h2h", {})
                for k, v in h2h.items():
                    if _norm(k) == _norm(team_name) or _norm(team_name) in _norm(k):
                        fair_now = v[0]
                        break

        # Fall back to stored fair if we couldn't re-fetch
        if fair_now is None:
            fair_now = fair_was

        result["fair_now"] = round(fair_now * 100, 1)
        fair_moved_pp = round((fair_now - fair_was) * 100, 1)
        result["fair_moved"] = fair_moved_pp

        # ── Bad-data guard: reject Pinnacle re-fetch if move > 15pp ──────────
        # A move larger than 15 percentage points between scans almost certainly
        # means the index matched the wrong game (same city, different date or
        # opponent) rather than a genuine market shift.  Example: Rockies fair
        # was 32.6% at entry; re-fetch returns 53% because a different COL game
        # was matched.  We discard the bad pull, keep the stored fair value, and
        # log every rejection so it's visible in Railway logs.
        _PIN_RESCAN_MAX_MOVE_PP = 15.0
        if fair_now != fair_was and abs(fair_moved_pp) > _PIN_RESCAN_MAX_MOVE_PP:
            print(
                f"  [pin-rescan REJECTED] {ticker} — Pinnacle line moved "
                f"{fair_moved_pp:+.1f}pp "
                f"({round(fair_was * 100, 1)}% → {round(fair_now * 100, 1)}%) "
                f"exceeds {_PIN_RESCAN_MAX_MOVE_PP:.0f}pp threshold — "
                f"likely wrong game matched in index. Keeping stored fair value."
            )
            fair_now              = fair_was
            result["fair_now"]    = round(fair_now * 100, 1)
            result["fair_moved"]  = 0.0
            fair_moved_pp         = 0.0

    except Exception as exc:
        # Non-fatal — use stored fair value if Pinnacle re-fetch fails
        fair_now = fair_was
        result["fair_now"] = round(fair_now * 100, 1)
        result["fair_moved"] = 0.0

    # ── 4. Recompute edge (fee-adjusted then haircut) ─────────────────────────
    if side == "YES":
        raw_now  = fair_now - kalshi_now
        fee_now  = KALSHI_FEE_RATE * fair_now * (1 - kalshi_now)
    else:
        raw_now  = (1 - fair_now) - (1 - kalshi_now)
        fee_now  = KALSHI_FEE_RATE * (1 - fair_now) * kalshi_now

    adj_now = (raw_now - fee_now) * (1 - EV_HAIRCUT)
    result["edge_now"]     = round(adj_now * 100, 2)
    result["raw_edge_now"] = round(raw_now * 100, 2)   # gross gap before fees

    # ── 5. Verdict ────────────────────────────────────────────────────────────
    issues = []

    if adj_now < EDGE_THRESHOLD:
        result["reason"] = (
            f"EDGE GONE — was +{edge_was*100:.1f}% adj, now +{adj_now*100:.1f}% "
            f"(Kalshi moved {result['kalshi_moved']:+.1f}pp, "
            f"fair moved {result['fair_moved']:+.1f}pp)"
        )
        return result

    if adj_now > MAX_EDGE:
        result["reason"] = (
            f"EDGE TOO LARGE ({adj_now*100:.1f}%) — possible data error, do not bet"
        )
        return result

    if kalshi_now < MIN_KALSHI_PRICE:
        result["reason"] = f"PRICE TOO LOW — {kalshi_now*100:.0f}¢ below floor"
        return result

    # Flag significant line movement even if edge survives
    if abs(result["kalshi_moved"]) >= 3:
        issues.append(f"Kalshi moved {result['kalshi_moved']:+.1f}pp")
    if abs(result["fair_moved"]) >= 2:
        issues.append(f"fair value moved {result['fair_moved']:+.1f}pp")

    edge_shrink = edge_was - adj_now
    if edge_shrink > 0.02:  # edge shrank by >2pp
        issues.append(f"edge shrank {edge_shrink*100:.1f}pp (was +{edge_was*100:.1f}%, now +{adj_now*100:.1f}%)")

    age_str = f"{result['age_seconds']}s old" if result["age_seconds"] is not None else "age unknown"

    if issues:
        result["valid"] = True
        result["reason"] = (
            f"VALID WITH CAUTION ({age_str}) — " + "; ".join(issues) +
            f". Edge still +{adj_now*100:.1f}% adj."
        )
    else:
        result["valid"] = True
        result["reason"] = (
            f"VALID ({age_str}) — edge confirmed +{adj_now*100:.1f}% adj. "
            f"Kalshi {result['kalshi_now']}¢, fair {result['fair_now']}¢. "
            f"No significant line movement."
        )

    return result


# ── Normal distribution ───────────────────────────────────────────────────────
def norm_cdf(x: float, mu: float = 0, sigma: float = 1) -> float:
    return 0.5 * (1 + math.erf((x - mu) / (sigma * math.sqrt(2))))


# ── Poisson model (player props) ──────────────────────────────────────────────
def poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0 or k < 0:
        return 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def poisson_cdf(n: int, lam: float) -> float:
    return sum(poisson_pmf(i, lam) for i in range(max(0, int(n)) + 1))


def poisson_lambda_from_line(line: float, over_prob: float) -> Optional[float]:
    """
    Invert: find λ such that P(X > floor(line)) = over_prob.
    Sanity guards: over_prob ∈ (0.05, 0.95), λ > 0.1.
    """
    if not (0.05 < over_prob < 0.95):
        return None
    k = int(line)
    target_cdf = 1.0 - over_prob
    if not (0.05 < target_cdf < 0.95):
        return None
    lo, hi = 0.001, max(line * 6 + 5, 20)
    for _ in range(80):
        mid = (lo + hi) / 2
        if poisson_cdf(k, mid) > target_cdf:
            lo = mid
        else:
            hi = mid
    lam = (lo + hi) / 2
    if lam <= 0.1:
        return None
    return lam


# ── Normal model for WNBA prop line-extrapolation ────────────────────────────
# Fits a Normal(mu, cv*mu) to a single Pinnacle anchor (over_prob at anchor_line)
# and evaluates P(stat > kalshi_thresh) at a nearby rung. Used ONLY for the WNBA
# self-averaging stats (see WNBA_EXTRAP_* config) — Poisson is too thin-tailed
# for points. Parameter-light on purpose (one anchor + a cv prior).
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Inverse standard-normal CDF by bisection (no scipy; matches codebase style)."""
    lo, hi = -8.0, 8.0
    for _ in range(64):
        mid = (lo + hi) / 2.0
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def normal_prop_fair_over(anchor_line: float, anchor_over_prob: float,
                          kalshi_thresh: float, cv: float) -> Optional[float]:
    """P(stat > kalshi_thresh) from a Normal fit to one Pinnacle line.

    Solve mu from P(X > anchor_line) = anchor_over_prob with sigma = cv*mu:
        (anchor_line - mu) / (cv*mu) = -z,  z = Phi^-1(anchor_over_prob)
        => mu = anchor_line / (1 - z*cv)
    then return 1 - Phi((kalshi_thresh - mu) / (cv*mu)). None on degenerate input.
    """
    p = anchor_over_prob
    if not (0.02 < p < 0.98) or cv <= 0 or anchor_line <= 0:
        return None
    z = _norm_ppf(p)
    denom = 1.0 - z * cv
    if denom <= 0:
        return None
    mu = anchor_line / denom
    sigma = cv * mu
    if mu <= 0 or sigma <= 0:
        return None
    fair = 1.0 - _norm_cdf((kalshi_thresh - mu) / sigma)
    return min(max(fair, 0.0), 1.0)


# ── Negative Binomial model (diagnostic — Total Bases overdispersion check) ──
# TB is a compound stat (1B/2B/3B/HR summed across at-bats), not a single count
# process — the live Poisson model implicitly assumes variance == mean, which
# a compound-hit-type process is unlikely to satisfy. The 2026-07-14 reliability
# curve found overconfidence growing with the model's own claimed probability
# (+4.2pp / +15.6pp / +18.3pp across increasing fair bands) — exactly the
# signature of an underestimated tail from a too-thin (Poisson) distribution.
#
# Pinnacle posts multiple lines per TB player (e.g. over 0.5 and over 1.5).
# The live model independently Poisson-fits a lambda from each line; if the
# true distribution were Poisson, those lambdas would agree. The functions
# below use a SECOND observed line as an extra degree of freedom to fit a
# dispersion parameter directly from market data, instead of assuming
# Poisson's variance=mean. This is diagnostic-only (see fit_neg_binom_two_point
# callers) — it does not change live pricing, edges, or staking.
def neg_binom_pmf(k: int, mu: float, r: float) -> float:
    """PMF of the Negative Binomial parametrized by mean (mu) and dispersion
    (r). As r -> infinity this converges to Poisson(mu); smaller r means a
    fatter (overdispersed) right tail relative to Poisson at the same mean."""
    if mu <= 0 or r <= 0 or k < 0:
        return 0.0
    p = r / (r + mu)
    log_pmf = (math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1)
               + r * math.log(p) + k * math.log(1.0 - p))
    return math.exp(log_pmf)


def neg_binom_cdf(n: int, mu: float, r: float) -> float:
    return sum(neg_binom_pmf(i, mu, r) for i in range(max(0, int(n)) + 1))


def _nb_mu_from_line(line: float, over_prob: float, r: float) -> Optional[float]:
    """For a fixed dispersion r, invert: find mu such that P(X > floor(line))
    = over_prob. Mirrors poisson_lambda_from_line's bisection with r held
    constant instead of assuming the Poisson r -> infinity limit."""
    if not (0.05 < over_prob < 0.95):
        return None
    k = int(line)
    target_cdf = 1.0 - over_prob
    lo, hi = 0.001, max(line * 8 + 10, 30)
    for _ in range(80):
        mid = (lo + hi) / 2
        if neg_binom_cdf(k, mid, r) > target_cdf:
            lo = mid
        else:
            hi = mid
    mu = (lo + hi) / 2
    return mu if mu > 0.05 else None


def fit_neg_binom_two_point(
    line1: float, over_prob1: float, line2: float, over_prob2: float,
) -> Optional[Tuple[float, float]]:
    """
    Fit Negative Binomial (mu, r) from two independently-posted lines for the
    same player/prop (e.g. Pinnacle's 0.5 and 1.5 total-base lines).

    For a candidate dispersion r, solve for the mu that exactly matches the
    lower line (inner bisection, same monotonicity as poisson_lambda_from_line
    for fixed r), then compare the resulting fit's implied probability at the
    higher line against its actual market value. The implied-hi-prob curve as
    a function of r is NOT globally monotonic (verified empirically — it can
    have an interior maximum before decaying toward the Poisson limit at large
    r, rather than decreasing monotonically all the way to the max-overdispersion
    end), so this scans a log-spaced grid of r from the Poisson-like end
    inward to find the first sign change (bracketing the least-overdispersed
    root when more than one exists), then bisects within that bracket.

    Returns None on degenerate/inconsistent inputs (out-of-range over_probs,
    a higher line whose over_prob isn't lower than the lower line's, or no
    sign change found on the grid) — callers must fall back to the live
    Poisson pricing in that case.
    """
    if line2 == line1:
        return None
    lo_line, lo_p, hi_line, hi_p = (
        (line1, over_prob1, line2, over_prob2) if line1 < line2
        else (line2, over_prob2, line1, over_prob1)
    )
    if not (0.05 < lo_p < 0.95) or not (0.05 < hi_p < 0.95):
        return None
    if hi_p >= lo_p:
        return None   # higher line must have lower over-prob for a sane distribution

    def _implied_hi_prob(r: float) -> Optional[float]:
        mu = _nb_mu_from_line(lo_line, lo_p, r)
        if mu is None:
            return None
        return 1.0 - neg_binom_cdf(int(hi_line), mu, r)

    R_POISSON_LIKE  = 500.0   # large r ~ Poisson limit
    R_MAX_OVERDISP  = 0.02    # small r ~ heaviest searched overdispersion

    n_grid = 60
    log_hi, log_lo = math.log10(R_POISSON_LIKE), math.log10(R_MAX_OVERDISP)
    r_grid = [10 ** (log_hi + t * (log_lo - log_hi) / n_grid) for t in range(n_grid + 1)]

    bracket = None
    prev_r, prev_val = None, None
    for r in r_grid:
        val = _implied_hi_prob(r)
        if val is None:
            prev_r, prev_val = r, val
            continue
        if prev_val is not None and (prev_val - hi_p) * (val - hi_p) <= 0:
            bracket = (prev_r, r, prev_val)
            break
        prev_r, prev_val = r, val
    if bracket is None:
        return None   # no sign change on the grid -- target not reachable this way

    r_lo, r_hi, val_lo = bracket
    for _ in range(50):
        r_mid = (r_lo + r_hi) / 2
        val_mid = _implied_hi_prob(r_mid)
        if val_mid is None:
            return None
        if (val_lo - hi_p) * (val_mid - hi_p) <= 0:
            r_hi = r_mid
        else:
            r_lo, val_lo = r_mid, val_mid
    r_fit  = (r_lo + r_hi) / 2
    mu_fit = _nb_mu_from_line(lo_line, lo_p, r_fit)
    if mu_fit is None:
        return None

    # Sanity gate: when the market's two lines are consistent with near-Poisson
    # data, the grid scan can still find a technically-valid but SPURIOUS root
    # far down in the heavy-overdispersion region (verified empirically: exact
    # synthetic Poisson data fit to mu=30, r=0.1 instead of correctly finding
    # no signal). The mean estimate shouldn't swing wildly just because the
    # dispersion search widened — bound mu_fit to the naive single-line
    # Poisson lambda from the same lo_line; a large deviation means we've
    # locked onto that spurious secondary crossing, not a real overdispersion
    # signal, so reject it and fall back to Poisson.
    naive_lambda = poisson_lambda_from_line(lo_line, lo_p)
    if naive_lambda is None:
        return None
    if not (0.5 * naive_lambda <= mu_fit <= 2.0 * naive_lambda):
        return None

    return (mu_fit, r_fit)


# ── Calibrated count-model rung pricing (added 2026-10-20, NHL goalie saves) ──
# Problem: Pinnacle posts ONE line per player; Kalshi lists a rung (threshold)
# that may sit 0-3 saves away. The mathematically sound bridge is to (1) de-vig
# Pinnacle's over/under to the true P(over) at ITS line, (2) fit a count
# distribution whose survival function passes exactly through that anchor, then
# (3) read the Kalshi rung off the fitted distribution. Steps (1) and (3) each
# carry model uncertainty, so instead of one point estimate this returns a
# BAND over plausible specs and the edge is judged against the corner least
# favorable to the bet ("robust edge": a bet must survive every plausible spec).
#
# Distribution: Negative Binomial, NOT Poisson. Measured on 4,955 NHL goalie
# starts (2024-25 + 2025-26, NHL public API): saves have variance/mean ~2.0
# (pooled NB r ~ 25), and a Poisson fit is 5-7pp too thin in BOTH tails -- the
# same thin-tail failure that produced Total Bases' phantom edges. Anchored-NB
# tail error vs. realized frequencies, rungs up to +/-9 from the anchor:
# r=25 -> 0.9pp mean abs error, r=35 -> 0.9pp, Poisson -> 5.4pp. Fitted on one
# season and scored on the other it stays ~1.3pp, so the r bracket is stable.
# Sensitivity at a 50/50 anchor: pricing 1 rung away moves only 1.6pp between
# r=15 and r=50, 2 rungs 3.2pp, 3 rungs 4.5pp -- hence the rung cap below.
#
# De-vig: proportional vs power differ <0.2pp near even odds but 0.8-1.0pp at
# -165/+130 and beyond (favorite-longshot bias), so both are carried as corners.
COUNT_MODEL_R = {
    "player_total_saves": (20.0, 30.0, 45.0),   # (r_low, r_mid, r_high) -> wide/centre/narrow tails
}
COUNT_MODEL_MAX_RUNGS = 2          # default: refuse to price >2 counts from the anchor
# Per-stat override of the distance limit, in COUNTS from the anchor. Stats with a
# bigger scale (NBA points ~ sd 6) can be priced further away than saves/threes before
# the model error matters; the band check below still rejects anything too wide.
COUNT_MODEL_MAX_RUNGS_BY_TYPE: dict = {"player_total_saves": 2}

# ── NBA player props (calibrated 2026-10-26) ─────────────────────────────────
# Measured on 53,084 NBA player-games (every 2024-25 and 2025-26 regular-season game,
# ESPN box scores), anchored exactly as the scanner does it (distribution pinned to the
# line's own probability, other rungs read off it), fitted on one season and scored on
# the other. A Poisson model is badly wrong for points/PRA (7-10pp mean rung error; the
# variance is 3-6x the mean) and mildly wrong for REB/AST/3PM (1-2pp); the Negative
# Binomial brings every stat to 0.2-2.2pp out of sample. Relative dispersion depends on
# player size (a 25-point scorer is far less dispersed, relatively, than a 6-point role
# player), so r is looked up by the line. Each tuple is (r_low, r_mid, r_high) =
# (mid/1.5, mid, mid*1.5), the same wide/centre/narrow bracket used for NHL saves.
# Bucket edges are on the anchor line (~ the player's mean).
_NBA_R_BY_LINE = {
    "player_points":                  ([9, 14, 20],   [(1.5, 2.5, 3.5), (3.5, 5, 7.5), (7, 10, 15), (13, 19, 29)]),
    "player_rebounds":                ([3, 5, 7.5],   [(4, 5.5, 8), (7, 10, 15), (9, 13, 20), (15, 22, 33)]),
    "player_assists":                 ([2, 3.5, 5.5], [(4, 6, 9), (4.5, 7, 10), (9, 13, 20), (15, 23, 34)]),
    "player_threes":                  ([1, 1.8, 2.6], [(1.5, 2.5, 3.5), (4, 5.5, 8), (9, 13, 20), (18, 28, 41)]),
    "player_points_rebounds_assists": ([15, 22, 30],  [(2.7, 4, 6), (4.5, 7, 10), (10, 15, 22), (20, 30, 45)]),
}


def _nba_r_for_line(prop_type: str):
    edges, table = _NBA_R_BY_LINE[prop_type]
    def pick(anchor_line: float):
        for i, e in enumerate(edges):
            if anchor_line < e:
                return table[i]
        return table[-1]
    return pick


for _pt in _NBA_R_BY_LINE:
    COUNT_MODEL_R[_pt] = _nba_r_for_line(_pt)
# Distance limits in counts from the line: Kalshi spaces points/PRA ladders ~5 apart and
# REB/AST/3PM 1-2 apart. The band check (6pp) still rejects anything too uncertain.
COUNT_MODEL_MAX_RUNGS_BY_TYPE.update({
    "player_points": 4, "player_rebounds": 2, "player_assists": 2,
    "player_threes": 2, "player_points_rebounds_assists": 5,
})


def count_model_r(prop_type: str, anchor_line: float):
    """(r_low, r_mid, r_high) for a stat. A spec may be a fixed tuple or a function of
    the anchor line (a proxy for the player's mean), because relative dispersion
    differs between small and large scorers/rebounders."""
    spec = COUNT_MODEL_R.get(prop_type)
    return spec(anchor_line) if callable(spec) else spec


def count_model_max_rungs(prop_type: str) -> int:
    return COUNT_MODEL_MAX_RUNGS_BY_TYPE.get(prop_type, COUNT_MODEL_MAX_RUNGS)


# Measured directional bias of the anchored NB, in percentage points (model minus realized),
# averaged over both NBA seasons (each season alone shows the same sign): it OVERSTATES the
# probability of rungs EASIER than the line (e.g. threes: +2.2pp) and slightly UNDERSTATES
# rungs HARDER than it (-0.4pp), i.e. real counts are a bit more concentrated around the
# line than a Negative Binomial. The easier-rung overstatement inflates YES edges, the
# direction that matters, so it is corrected out of point/lo/hi. (easier_pp, harder_pp).
COUNT_MODEL_BIAS_PP: dict = {
    "player_points":                  (1.1, 0.4),
    "player_rebounds":                (0.6, 0.2),
    "player_assists":                 (0.9, 0.4),
    "player_threes":                  (2.2, 0.4),
    "player_points_rebounds_assists": (0.85, 0.0),
}


def count_model_bias(prop_type: str):
    e, h = COUNT_MODEL_BIAS_PP.get(prop_type, (0.0, 0.0))
    return (e / 100.0, h / 100.0)
COUNT_MODEL_MAX_BAND  = 0.06       # refuse if (hi - lo) fair band exceeds 6pp
# Extra model-error margin applied to lo/hi on any EXTRAPOLATED rung. The r/de-vig
# band alone missed 3 of 8 held-out cells (by 0.2-1.2pp) because realized rates
# also carry sampling noise (~1pp at n~2,500) and season-to-season drift.
# Judgment call, sized to the observed misses, not a fitted parameter.
COUNT_MODEL_MARGIN    = 0.015


def _nb_prob_over_line(mu: float, r: float, line: float) -> float:
    """P(over `line`) for NB(mu, r), conditioned on no push (integer lines
    redistribute the push mass, matching how books quote the no-vig over)."""
    k = int(math.floor(line))
    sf_k = 1.0 - neg_binom_cdf(k, mu, r)              # P(X > k)
    if float(line).is_integer():
        pmf_k = neg_binom_pmf(k, mu, r)
        denom = 1.0 - pmf_k
        return sf_k / denom if denom > 1e-12 else sf_k
    return sf_k                                          # half-line: P(X >= k+1)


@lru_cache(maxsize=8192)
def _nb_mu_for_anchor(line: float, over_prob: float, r: float) -> Optional[float]:
    """mu such that NB(mu, r) reproduces P(over `line`) = over_prob."""
    if not (0.03 < over_prob < 0.97):
        return None
    lo, hi = 0.05, max(line * 4 + 10, 40.0)
    if _nb_prob_over_line(hi, r, line) < over_prob:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if _nb_prob_over_line(mid, r, line) < over_prob:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def count_model_fair_band(anchor_line: float, over_probs: Dict[str, float],
                          kalshi_thresh: float, r_values: Tuple[float, float, float],
                          max_rungs: Optional[int] = None,
                          bias: Tuple[float, float] = (0.0, 0.0)) -> Optional[Dict[str, float]]:
    """P(stat >= Kalshi rung) from a calibrated NB anchored at the book's line.

    over_probs: {devig_name: no-vig P(over anchor_line)} -- one entry per
    plausible de-vig spec (e.g. proportional, power). r_values: (low, mid,
    high) dispersion. Returns {"point", "lo", "hi", "rungs"}: point = mid r
    averaged over de-vig specs; lo/hi = min/max over every (devig, r) corner.
    None when any corner is unfittable or the rung is too far to price.
    """
    anchor_k = int(math.floor(anchor_line)) + 1        # smallest count that is "over"
    rung_k   = int(math.floor(kalshi_thresh)) + 1      # Kalshi "k+" = P(X >= k)
    rungs    = abs(rung_k - anchor_k)
    if rungs > (COUNT_MODEL_MAX_RUNGS if max_rungs is None else max_rungs):
        return None
    vals_all, vals_mid = [], []
    for p in over_probs.values():
        for r in r_values:
            mu = _nb_mu_for_anchor(anchor_line, p, r)
            if mu is None:
                return None
            v = 1.0 - neg_binom_cdf(rung_k - 1, mu, r)
            vals_all.append(v)
            if r == r_values[1]:
                vals_mid.append(v)
    lo, hi = min(vals_all), max(vals_all)
    if hi - lo > COUNT_MODEL_MAX_BAND:
        return None
    point = sum(vals_mid) / len(vals_mid)
    # Directional bias correction (see COUNT_MODEL_BIAS_PP): easier rungs shifted down,
    # harder rungs shifted up, by the measured average model error.
    if rung_k < anchor_k:
        point, lo, hi = point - bias[0], lo - bias[0], hi - bias[0]
    elif rung_k > anchor_k:
        point, lo, hi = point + bias[1], lo + bias[1], hi + bias[1]
    if rungs > 0:
        lo, hi = lo - COUNT_MODEL_MARGIN, hi + COUNT_MODEL_MARGIN
    lo, hi, point = max(0.0, lo), min(1.0, hi), min(1.0, max(0.0, point))
    return {"point": point, "lo": lo, "hi": hi, "rungs": rungs}


def fair_spread_prob(threshold: float, mean_margin: float, std: float) -> float:
    return 1 - norm_cdf(threshold, mu=mean_margin, sigma=std)


def fair_total_prob(threshold: float, mean_total: float, std: float) -> float:
    return 1 - norm_cdf(threshold, mu=mean_total, sigma=std)


def pinnacle_mean_from_spread(spread_point: float, cover_prob: float, std: float) -> float:
    """
    Invert normal CDF: given P(margin > spread_point) = cover_prob, find mean margin.
    Uses binary search approximation of the normal quantile function.
    """
    p_target = 1 - cover_prob
    lo, hi = spread_point - 4 * std, spread_point + 4 * std
    for _ in range(60):
        mid = (lo + hi) / 2
        if norm_cdf(spread_point, mu=mid, sigma=std) < p_target:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


# ── Threshold equivalence ────────────────────────────────────────────────────
def _lines_equivalent(a: float, b: float) -> bool:
    """
    Two thresholds produce identical outcomes for integer-scored sports when
    no integer score sits strictly in (min, max].

    P(score > 8.0) == P(score > 8.5) == P(score >= 9)  → equivalent
    P(score > 8.5) != P(score > 9.0)                   → not equivalent (9 can hit)
    P(margin > 1.0) == P(margin > 1.5) == P(margin >= 2) → equivalent
    P(margin > 1.5) != P(margin > 2.0)                 → not equivalent (2 can hit)

    Uses ceil(x + ε) so integer endpoints (8.0, 9.0) round up to the NEXT
    integer — matching "strictly greater than" semantics.
    """
    return math.ceil(a + 1e-9) == math.ceil(b + 1e-9)


# ── Text helpers ─────────────────────────────────────────────────────────────
_MONTH_NUM = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
              "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}

def _parse_ticker_game_time(ticker: str) -> Optional[datetime]:
    """Return the game start time as UTC, or None if unavailable/unparseable.

    Delegates to _parse_ticker_start_time for proper ET→UTC conversion.
    Returns None (not midnight UTC) when the ticker has no time component,
    so callers don't erroneously treat same-day NBA markets as already in-progress.
    NBA tickers omit the time (e.g. KXNBATOTAL-26APR26CLETOR) — returning
    midnight UTC would cause every same-day game to be skipped.
    """
    return _parse_ticker_start_time(ticker)


def _ascii_fold(s: str) -> str:
    """Decompose accented characters to their base letter (Ureña -> Urena,
    Núñez -> Nunez) before the caller strips non-ASCII-letter characters.
    Without this, re.sub(r"[^a-z]", ...) just DELETES an accented character
    instead of folding it, so "Ureña" strips to "urea" (missing the n) while
    Pinnacle's usually-unaccented "Urena" strips to "urena" -- the substring
    match silently fails even though it's the same player. Found live
    2026-08-26 checking Walbert Ureña: every name-normalizer in this file
    (_norm, _norm_player, the title_norm in _find_player_in_title, the
    surname fallback, and soccer's _soccer_norm) had this gap. MLB alone has
    plenty of accented surnames (Nunez, Suarez, Rodriguez, Martinez, Munoz,
    Pena, Gomez, Vazquez...), so this wasn't a one-off."""
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _ascii_fold(s).lower())


def _abbr_to_name(abbr: str, abbr_map: Dict[str, str]) -> Optional[str]:
    return abbr_map.get(abbr.upper())


def build_city_lookup(abbr_map: Dict[str, str]) -> Dict[str, str]:
    lu: Dict[str, str] = {}
    for abbr, full in abbr_map.items():
        lu[_norm(abbr)] = full
        lu[_norm(full)] = full
        words = full.split()
        for i in range(1, len(words)):
            city_key = _norm(" ".join(words[:i]))
            if city_key not in lu:
                lu[city_key] = full
        nick = _norm(words[-1])
        if nick not in lu:
            lu[nick] = full
    return lu


def _game_team_keys(raw_a: Optional[str], raw_b: Optional[str],
                    lu: Dict[str, str]) -> set:
    """Canonical, normalized full-team-name key set for a game, from two raw team
    identifiers that may be Kalshi abbreviations ('SD', 'AZ') OR Odds-API full
    names ('San Diego Padres'). Both map through the city lookup to the SAME
    normalized full name, so a Kalshi game's key set and a Pinnacle game's key set
    are directly comparable. Used to reject cross-game player name-collisions
    (Eduardo Rodriguez / AZ can't inherit Grayson Rodriguez / BAL's line)."""
    keys: set = set()
    for raw in (raw_a, raw_b):
        if not raw:
            continue
        rn = _norm(raw)
        full = lu.get(rn)
        keys.add(_norm(full) if full else rn)
    return keys


def _find_game(
    team_a: str,
    team_b: str,
    game_index: Dict[str, dict],
    game_date: Optional[str] = None,
) -> Optional[dict]:
    """Look up a game by team name, preferring the date-keyed entry to avoid
    doubleheader / back-to-back collisions where two games map to the same
    bare-team key (e.g. Mets @ Dodgers on Apr 13 vs Apr 14).

    Late-night games (e.g. 10 PM ET = 2 AM UTC) cause a 1-day date skew:
    Kalshi tickers use ET date while Pinnacle uses UTC date.  We allow a
    ±1-day tolerance so these games match correctly.
    """
    from datetime import date as _date, timedelta as _td
    # Build a list of candidate dates: exact match + next day (ET→UTC skew)
    candidate_dates: list = []
    if game_date:
        candidate_dates.append(game_date)
        try:
            next_day = (_date.fromisoformat(game_date) + _td(days=1)).isoformat()
            candidate_dates.append(next_day)
        except ValueError:
            pass

    def _both_teams_match(entry: dict, ta: Optional[str], tb: Optional[str]) -> bool:
        """Verify both teams appear in the entry to avoid same-city collisions
        (e.g. SF plays both LAD and ATH on the same day — looking up SF alone
        would match the wrong game without this cross-check)."""
        if ta is None or tb is None:
            return True   # can't verify, allow it through
        entry_home = _norm(entry.get("home", ""))
        entry_away = _norm(entry.get("away", ""))
        return (_norm(ta) in (entry_home, entry_away)
                and _norm(tb) in (entry_home, entry_away))

    for t in [team_a, team_b]:
        if t is None:
            continue
        key = _norm(t)
        # 1. Try each candidate date key (exact date first, then +1 day)
        for cdate in candidate_dates:
            date_key = f"{key}_{cdate}"
            if date_key in game_index:
                entry = game_index[date_key]
                if _both_teams_match(entry, team_a, team_b):
                    return entry
        # 2. Bare-team fallback — verify date is within ±1 day to avoid
        #    using a completely different series game's Pinnacle odds.
        if key in game_index:
            entry = game_index[key]
            stored_date = entry.get("_game_date", "")
            if game_date and stored_date and stored_date not in candidate_dates:
                continue
            if _both_teams_match(entry, team_a, team_b):
                return entry
    return None


# ── Event ticker parsers ──────────────────────────────────────────────────────
def _parse_nba_event(ticker: str, abbr_map: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    suffix = re.sub(r"^KX\w+?-\d+[A-Z]+\d+", "", ticker).lstrip("-")
    suffix = suffix.split("-")[0]  # strip market suffix like -OKC4 (spread threshold)
    for i in range(2, len(suffix) - 1):
        a, b = suffix[:i], suffix[i:]
        na = _abbr_to_name(a, abbr_map)
        nb = _abbr_to_name(b, abbr_map)
        if na and nb:
            return na, nb
    return None, None


def _parse_nfl_event(ticker: str, abbr_map: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """NFL tickers carry no time component (KXNFLGAME-26SEP09NESEA -- just
    yy+3-letter-month+dd), unlike MLB's date+time (KXMLBKS-26AUG301510...).
    _parse_mlb_event's regex requires a trailing 4-digit time and silently
    fails to strip the prefix here (re.sub returns the ticker unchanged when
    it doesn't match, which isn't empty, so its own empty-suffix fallback
    never fires either) -- same team-splitting logic otherwise, just the
    right prefix pattern for this ticker shape."""
    suffix = re.sub(r"^KX\w+?-\d{2}[A-Z]{3}\d{2}", "", ticker).lstrip("-")
    for i in range(2, len(suffix) - 1):
        a, b = suffix[:i], suffix[i:]
        na = _abbr_to_name(a, abbr_map)
        nb = _abbr_to_name(b, abbr_map)
        if na and nb:
            return na, nb
    return None, None


def _parse_mlb_event(ticker: str, abbr_map: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    suffix = re.sub(r"^KX\w+?-\d+[A-Z]+\d+\d{4}", "", ticker)
    if not suffix:
        suffix = re.sub(r"^KX\w+?-\d+[A-Z]+\d+", "", ticker).lstrip("-")
    for i in range(2, len(suffix) - 1):
        a, b = suffix[:i], suffix[i:]
        na = _abbr_to_name(a, abbr_map)
        nb = _abbr_to_name(b, abbr_map)
        if na and nb:
            return na, nb
    return None, None


def _parse_moneyline_team(
    market: dict,
    away_name: str,
    home_name: str,
    city_lu: Dict[str, str],
) -> Optional[str]:
    """
    Parse which team a moneyline Kalshi market refers to from its title.
    Returns the full team name (matching away_name or home_name) or None.

    Prefers yes_sub_title over title. On KXMLBGAME, `title` is the SHARED
    game-level string ("St. Louis vs Arizona Winner?") — identical across both
    team markets in an event — while `yes_sub_title` is the team-specific field
    ("St. Louis" / "Arizona"). Using title first would resolve BOTH markets to
    whichever team's name appears first in the word-scan fallback, misassigning
    one of the two. Confirmed live 2026-07-14 against a real KXMLBGAME event.
    """
    title = (market.get("yes_sub_title") or market.get("title") or "").lower()

    def _school_only(full_name: str) -> str:
        """Full name minus its last word (the mascot), with 'St'/'St.' expanded
        to 'State' so Kalshi's abbreviated titles ('Iowa St.') line up with the
        Odds API's spelled-out names ('Iowa State Cyclones')."""
        words = full_name.split()[:-1] or full_name.split()
        s = " ".join(words)
        s = re.sub(r"\bst\.?\b", "state", s, flags=re.IGNORECASE)
        return _norm(s)

    nt_school = re.sub(r"\bst\.?\b", "state", title, flags=re.IGNORECASE)
    nt_school = _norm(nt_school)
    # Exact school-name match, tried FIRST across both candidates, before any
    # substring check: "Iowa" must match "Iowa Hawkeyes" exactly, never "Iowa
    # State Cyclones" merely because "iowa" is a leading substring of
    # "iowastatecyclones". Found live 2026-09-09 on real NCAAF moneylines —
    # every "Team" vs "Team State" pairing (Iowa/Iowa St., Kansas/Kansas St.,
    # Oklahoma/Oklahoma St., ...) was silently resolving to whichever name got
    # checked first in the away-then-home loop below, manufacturing a huge
    # phantom edge (this game showed +58%) by pricing one team's market
    # against the OTHER team's win probability. Pro-sports city names don't
    # have this "same first word, different team" shape, so it never
    # surfaced before a sport with many School/School-State pairs existed.
    for name in [away_name, home_name]:
        if name is None:
            continue
        if nt_school and nt_school == _school_only(name):
            return name

    for name in [away_name, home_name]:
        if name is None:
            continue
        nn, nt = _norm(name), _norm(title)
        # yes_sub_title is typically the CITY only ("San Francisco"), while name is
        # the full "City Nickname" ("San Francisco Giants"). Match in BOTH directions:
        #   name-in-title  → title carries the full name
        #   title-in-name  → title is the city portion of the full name (the usual
        #                    MLB case). The old code only did name-in-title, which
        #                    ALWAYS failed for a city-only sub-title and fell through
        #                    to the word-scan fallback below — where a shared first
        #                    word ("San" in San Francisco vs San Diego) resolved to
        #                    the WRONG team via the city lookup, tagging the SF market
        #                    with SD's win prob and manufacturing a phantom ~14% edge.
        if nn and nt and (nn in nt or nt in nn):
            return name
        # Also check the nickname (last word) appears in the title
        last = _norm(name.split()[-1])
        if len(last) > 3 and last in nt:
            return name
    # Fallback: check each word in the title against the city lookup
    for word in re.split(r"[\s\?\-]+", title):
        key = _norm(word)
        if not key:
            continue
        full = city_lu.get(key)
        if full in (away_name, home_name):
            return full
    return None


def _parse_market_team_and_threshold(
    market: dict,
    series: str,
    event_ticker: str,
    away_name: str,
    home_name: str,
) -> Tuple[Optional[str], Optional[str], Optional[float]]:
    ticker    = market.get("ticker", "")
    title     = market.get("title", "") or ""
    floor_str = market.get("floor_strike")

    try:
        threshold = float(floor_str) if floor_str is not None else None
    except (TypeError, ValueError):
        threshold = None

    if threshold is None:
        return None, None, None

    if "TOTAL" in series:
        if "over" in title.lower():
            return None, "total_over", threshold
        if "under" in title.lower():
            return None, "total_under", threshold
        return None, "total_over", threshold

    title_lc = title.lower()
    for name in [away_name, home_name]:
        if name and _norm(name.split()[-1]) in title_lc:
            return name, "spread_team", threshold
        if name and _norm(name) in title_lc:
            return name, "spread_team", threshold

    mkt_suffix = ticker.replace(event_ticker, "").lstrip("-").upper()
    for team in [away_name, home_name]:
        if team is None:
            continue
        for abbr, full in {**NBA_ABBR, **MLB_ABBR}.items():
            if full == team and mkt_suffix.startswith(abbr):
                return team, "spread_team", threshold

    return None, None, threshold


# ── Book confidence ────────────────────────────────────────────────────────────
def _book_confidence(books_detail: dict) -> float:
    """
    How tightly do the contributing books agree on fair probability?
    Returns 0.0 – 1.0:
      1.0  all books identical (perfect agreement)
      0.0  books spread ≥ 10 pp apart (high disagreement / stale line)
      0.5  only one book available (unverified)

    High confidence + high EV = strongest bet signal.
    Low confidence can mean: line moving, injury news, one book is stale.
    """
    probs = [v for v in books_detail.values() if isinstance(v, (int, float))]
    if len(probs) < 2:
        return 0.5
    spread = max(probs) - min(probs)
    return round(max(0.0, 1.0 - spread / 0.10), 3)


# ── Odds index fetch (decoupled from Kalshi scan) ─────────────────────────────
def fetch_odds_index(
    odds_sport: str,
    total_range: Tuple[float, float] = (0, 9999),
    spread_limit: float = 99,
    include_h2h: bool = False,
    include_spreads: bool = True,
) -> Tuple[Optional[Dict], str]:
    """
    Fetch book odds and build the consensus game index.
    Costs 1 Odds API credit per market key actually returned (totals always
    included; +1 for spreads if include_spreads, +1 more for h2h if include_h2h).

    Intended for the slow 30-min refresh loop so the fast 2-min Kalshi
    scan can reuse the cached result without spending credits.
    """
    try:
        games, remaining = fetch_book_odds(odds_sport, include_h2h=include_h2h, include_spreads=include_spreads)
        index = build_consensus_game_index(games, total_range, spread_limit)
        n = len(index) // max(1, 2)
        print(f"  Odds index refreshed [{odds_sport}]: {n} matchups  "
              f"|  credits left: {remaining}")
        return index, remaining
    except Exception as exc:
        print(f"  ERROR refreshing odds index [{odds_sport}]: {exc}")
        return None, "?"


# ── Scanner ───────────────────────────────────────────────────────────────────
def scan_sport(
    label: str,
    spread_series: str,
    total_series: str,
    odds_sport: str,
    abbr_map: Dict[str, str],
    spread_std: float,
    total_std: float,
    game_index: Optional[Dict] = None,   # pass cached index to skip Odds API call
    ml_series: str = "",                 # Kalshi moneyline series (optional)
    include_h2h: bool = False,           # fetch h2h for moneyline fair value (fallback-fetch path only; live path passes h2h via the cached game_index)
) -> List[dict]:
    """
    Scan one sport's Kalshi spread, total, and optionally moneyline markets
    vs the weighted-consensus fair probability from Pinnacle / DraftKings / FanDuel.

    Returns a list of edge dicts, each containing:
      ticker, title, matchup, side, kalshi, fair, raw_edge, edge (adj),
      mkt_type, pin_line, books_used, books_detail, consensus_prob, kalshi_price_ts
    """

    print(f"\n{'═'*70}")
    print(f"  {label}  —  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Books: {' + '.join(f'{b}({w:.0%})' for b, w in BOOK_WEIGHTS.items())}")
    print(f"  EV haircut: {EV_HAIRCUT:.0%}   Min adj. EV: {EDGE_THRESHOLD:.0%}   Top N: {TOP_BETS_PER_CYCLE}")
    print(f"{'═'*70}")

    # ── 1. Game index (use cached if provided, otherwise fetch — costs 1 credit) ──
    if game_index is not None:
        unique_matchups = len(game_index) // max(1, 2)
        print(f"  Using cached odds index: {unique_matchups} matchups  (0 credits)")
    else:
        try:
            if "baseball" in odds_sport:
                game_index, remaining = fetch_odds_index(
                    odds_sport, total_range=(5.0, 14.0), spread_limit=3.0,
                    include_h2h=include_h2h,
                )
            else:
                game_index, remaining = fetch_odds_index(
                    odds_sport, total_range=(170.0, 280.0), spread_limit=40.0
                )
            if game_index is None:
                return []
        except Exception as exc:
            print(f"  ERROR — book odds: {exc}")
            return []

    # ── 2. Kalshi markets ─────────────────────────────────────────────────
    edges:           List[dict] = []
    seen_edges:      set        = set()
    market_snapshot: dict       = {}   # {ticker|side: {adj_edge, kalshi, fair}} — ALL markets, not just ≥3%
    no_price_count              = 0
    city_lu = build_city_lookup(abbr_map)
    now_utc = datetime.now(timezone.utc)

    # Diagnostic counters — surfaced in /api/scan so we can diagnose zero-edge runs
    _diag_kalshi_events  = 0   # Kalshi events fetched across all series
    _diag_games_matched  = 0   # events where Pinnacle game was found
    _diag_line_matches   = 0   # events where an exact Pinnacle line matched
    _diag_edges_raw      = 0   # markets that exceeded EDGE_THRESHOLD before final filters
    _diag_best_adj       = -999.0  # best adjusted edge seen across all markets this scan

    def resolve(raw: Optional[str]) -> Optional[str]:
        if not raw:
            return None
        if _norm(raw) in game_index:
            return raw
        n = _norm(raw)
        return city_lu.get(n, raw)

    series_list = [(spread_series, "spread"), (total_series, "total")]
    if ml_series:
        series_list.append((ml_series, "moneyline"))

    for series, mkt_type in series_list:
        if not series:
            continue
        try:
            events = fetch_kalshi_events(series)
        except Exception as e:
            print(f"  ERROR — Kalshi {series}: {e}")
            continue

        print(f"  Kalshi [{series}]: {len(events)} event(s)")
        _diag_kalshi_events += len(events)

        for evt in events:
            ev_ticker = evt.get("event_ticker", "")
            ev_title  = evt.get("title", "")

            # Skip expired events
            exp_str = evt.get("expected_expiration_time") or evt.get("close_time") or ""
            if not exp_str:
                # NBA/WNBA tickers carry no embedded time, and the /events list
                # endpoint doesn't surface expiration at the event level — only
                # inside each nested market (see with_nested_markets above).
                _nested_mkts = evt.get("markets") or []
                if _nested_mkts:
                    exp_str = _nested_mkts[0].get("expected_expiration_time") or _nested_mkts[0].get("close_time") or ""
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    if exp_dt < now_utc:
                        continue
                except ValueError:
                    pass

            # Skip in-progress games (Kalshi live prices ≠ pre-game book prices)
            # Rule: if we cannot confirm the game hasn't started, skip it.
            game_dt = _parse_ticker_game_time(ev_ticker)
            if game_dt is None and exp_str:
                # NBA tickers have no time component — estimate start from expiration.
                # NBA games run up to 3.5h (OT + delays) → use 5h offset (conservative).
                # MLB games run ~3h + buffer → use 3.5h offset.
                try:
                    from datetime import timedelta as _tde
                    exp_dt_g = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    is_nba   = "NBA" in series.upper()
                    game_dt  = exp_dt_g - _tde(hours=5.0 if is_nba else 3.5)
                except (ValueError, AttributeError):
                    pass
            # If game start time is still unknown, skip — never scan unknowns.
            # Scanning a game of unknown start risks comparing in-game Kalshi
            # prices against pre-game book lines, producing phantom edges.
            if game_dt is None:
                continue
            if game_dt < now_utc:
                continue

            if "MLB" in series:
                away_raw, home_raw = _parse_mlb_event(ev_ticker, abbr_map)
            else:
                away_raw, home_raw = _parse_nba_event(ev_ticker, abbr_map)

            if away_raw is None or home_raw is None:
                title_clean = re.sub(r":\s*(spread|total.*)", "", ev_title, flags=re.IGNORECASE)
                parts = re.split(r"\s+(?:at|vs\.?)\s+", title_clean, flags=re.IGNORECASE)
                if len(parts) == 2:
                    away_raw, home_raw = parts[0].strip(), parts[1].strip()

            away_name = resolve(away_raw)
            home_name = resolve(home_raw)
            game_date = _parse_ticker_date(ev_ticker)
            game_info = _find_game(away_name, home_name, game_index, game_date)
            if game_info is None:
                continue
            _diag_games_matched += 1

            try:
                time.sleep(0.2)
                mkts = fetch_event_markets(ev_ticker)
            except Exception:
                continue

            for mkt in mkts:
                prices = kalshi_prices(mkt)
                if prices is None:
                    no_price_count += 1
                    continue
                yes_bid, yes_ask = prices

                if mkt_type == "moneyline":
                    # Moneylines have no threshold — parse team from title only
                    team_name = _parse_moneyline_team(mkt, away_name, home_name, city_lu)
                    if team_name is None:
                        continue
                    direction = "moneyline"
                    threshold = None
                else:
                    team_name, direction, threshold = _parse_market_team_and_threshold(
                        mkt, series, ev_ticker, away_name, home_name
                    )
                    if direction is None or threshold is None:
                        continue

                # ── Compute consensus fair value ──────────────────────────
                fair           = None
                books_detail   = {}
                books_used     = []
                consensus_prob = None
                total_fair_src = "exact"   # all edges require a direct Pinnacle line

                mkt_team_is_fav = False   # set below when spread fav is identified
                if direction == "spread_team" and team_name:
                    fav_spread_info = None
                    for candidate in [home_name, away_name, team_name]:
                        if candidate is None:
                            continue
                        si = game_info["spread"].get(candidate)
                        if si is None:
                            for pname, sdata in game_info["spread"].items():
                                if _norm(candidate) == _norm(pname):
                                    si = sdata
                                    break
                        if si and si[1] <= 0:
                            fav_spread_info = (candidate, si)
                            break

                    if fav_spread_info is None:
                        for candidate in [home_name, away_name]:
                            if candidate is None:
                                continue
                            si = game_info["spread"].get(candidate)
                            if si:
                                fav_spread_info = (candidate, si)
                                break

                    if fav_spread_info:
                        fav_name, (fav_cover_prob, fav_spread_pt, fav_books) = fav_spread_info
                        mkt_team_is_fav = _norm(team_name or "") == _norm(fav_name or "")
                        # Require a direct Pinnacle alternate spread line at this
                        # exact threshold.  No inference — if Pinnacle doesn't post
                        # this line, skip.  Their alternate prices already embed all
                        # matchup context; no model math needed.
                        spread_pin_lines = game_info.get("spread_pin_lines", {})
                        # Look up the Kalshi market's team directly
                        team_pin_lines: Optional[Dict[float, float]] = spread_pin_lines.get(team_name)
                        if team_pin_lines is None and team_name:
                            for pname, plines in spread_pin_lines.items():
                                if _norm(pname) == _norm(team_name):
                                    team_pin_lines = plines
                                    break
                        if not team_pin_lines:
                            continue  # no Pinnacle alternate spread data for this team
                        # Find exact match (±0.25) for the Kalshi threshold
                        pin_match: Optional[Tuple[float, float]] = None
                        for pin_pt, pin_cov in team_pin_lines.items():
                            if abs(pin_pt - threshold) <= 0.25:
                                pin_match = (pin_pt, pin_cov)
                                break
                        if pin_match is None:
                            continue  # Pinnacle doesn't post this exact spread line
                        _diag_line_matches += 1
                        pin_match_pt, fair = pin_match

                        # ── Push correction for integer spread lines ──────────
                        # Same issue as totals: Pinnacle's -2.0 line has a push
                        # (margin = exactly 2), but Kalshi >2.0 is binary — a
                        # margin of 2 is a LOSS (2 is not strictly > 2.0).
                        # Half-point lines (1.5, 2.5 …) have no push — skip them.
                        if abs(pin_match_pt - round(pin_match_pt)) < 1e-9:
                            corr     = _push_correction(fair, pin_match_pt, spread_std)
                            push_pct = (1.0 - corr) * 100
                            print(f"    [push-corr] integer spread {pin_match_pt:.1f}: "
                                  f"push≈{push_pct:.1f}%  "
                                  f"cover {fair:.3f}→{fair*corr:.3f}")
                            fair *= corr

                        books_detail   = {"pinnacle": fair}
                        books_used     = ["pinnacle"]
                        consensus_prob = fair

                elif direction in ("total_over", "total_under"):
                    total_info = game_info.get("total", {})
                    if total_info.get("over_point") is not None:
                        # ── Prefer exact Pinnacle line match over equivalence rule ──
                        # Check all stored Pinnacle lines for an exact or equivalent match.
                        # Two thresholds are equivalent when they produce the same outcome
                        # in integer-scored sports (e.g. 8.0 == 8.5 in baseball — both
                        # require 9+ runs). Prefer exact/equivalent matches over Gaussian.
                        pin_lines    = total_info.get("pin_lines", {})
                        exact_match  = None
                        for pin_pt, pin_probs in pin_lines.items():
                            if abs(pin_pt - threshold) <= 0.25 or _lines_equivalent(pin_pt, threshold):
                                exact_match = (pin_pt, pin_probs)
                                break
                        if exact_match:
                            _diag_line_matches += 1
                            # Use the Pinnacle line that directly matches Kalshi threshold
                            pin_total       = exact_match[0]
                            po              = exact_match[1]["over_prob"]
                            pu              = exact_match[1]["under_prob"]
                            total_fair_src  = "exact"   # Pinnacle has this exact line

                            # ── Push correction for integer Pinnacle lines ────────
                            # Pinnacle posts integer totals (e.g. 8.0) as 3-outcome
                            # markets: over / push / under.  Their no-vig probability
                            # redistributes the push, inflating the over prob vs the
                            # true P(total > line).  Kalshi is binary — a total landing
                            # on the integer is a LOSS, not a push.  Correct before use.
                            if abs(pin_total - round(pin_total)) < 1e-9:
                                corr      = _push_correction(po, pin_total, total_std)
                                push_pct  = (1.0 - corr) * 100
                                print(f"    [push-corr] integer line {pin_total:.1f}: "
                                      f"push≈{push_pct:.1f}%  "
                                      f"over {po:.3f}→{po*corr:.3f}  "
                                      f"under {pu:.3f}→{pu*corr:.3f}")
                                po *= corr
                                pu *= corr
                        else:
                            # No exact Pinnacle alternate line — skip entirely.
                            # Gaussian extrapolation was removed: even a 0.5-run
                            # step can systematically mis-estimate edge direction
                            # and was the likely cause of YES/over bias.
                            continue

                        books_used  = total_info.get("books_used", [])
                        books_detail = {
                            bk: td["over_prob"]
                            for bk, td in total_info.get("per_book", {}).items()
                        }
                        consensus_prob = po
                        # Direct no-vig probability from Pinnacle's matching line
                        fair = po if direction == "total_over" else pu

                elif direction == "moneyline":
                    # Look up this team's no-vig win probability from h2h consensus
                    h2h = game_info.get("h2h", {})
                    h2h_entry = h2h.get(team_name)
                    if h2h_entry is None:
                        # Try normalized name match
                        for k, v in h2h.items():
                            if _norm(k) == _norm(team_name):
                                h2h_entry = v
                                break
                    if h2h_entry is None:
                        continue
                    consensus_prob, bk_detail = h2h_entry
                    books_detail   = bk_detail
                    books_used     = list(books_detail.keys())
                    # Fair value = no-vig P(this team wins)
                    fair = consensus_prob

                if fair is None:
                    continue

                # Safety: require at least Pinnacle, or 2+ books
                if "pinnacle" not in books_used and len(books_used) < 2:
                    continue

                # ── EV calculation: fee deduction then uncertainty haircut ──
                # Use ASK for YES entry, BID-complement for NO entry.
                yes_raw_edge = fair - yes_ask
                no_raw_edge  = (1 - fair) - (1 - yes_bid)

                # Step 1: subtract Kalshi profit fee (charged on winnings only).
                # fee_cost = KALSHI_FEE_RATE × fair_prob × (1 − entry_price)
                yes_fee  = KALSHI_FEE_RATE * fair        * (1 - yes_ask)
                no_fee   = KALSHI_FEE_RATE * (1 - fair)  * yes_bid
                yes_fee_adj = yes_raw_edge - yes_fee
                no_fee_adj  = no_raw_edge  - no_fee

                # Step 2: apply model-uncertainty haircut
                yes_adj = yes_fee_adj * (1 - EV_HAIRCUT)
                no_adj  = no_fee_adj  * (1 - EV_HAIRCUT)

                best_adj = max(yes_adj, no_adj)
                if best_adj > _diag_best_adj:
                    _diag_best_adj = best_adj
                if best_adj > 0:
                    _diag_edges_raw += 1   # count positive-EV markets before threshold filter

                # ── Market snapshot: record current edge for BOTH sides ───────
                # Used by Open Positions to show live value on existing bets even
                # when below the 3% flag threshold.  Zero extra credits — we've
                # already computed this data, we're just capturing it.
                _snap_ticker = mkt.get("ticker", "")
                if _snap_ticker:
                    # Note: pin_line is not yet computed at this point in the loop
                    # (it's set below, only for edges that clear EDGE_THRESHOLD).
                    # We store kalshi_line (threshold) which IS available — the UI
                    # falls back to snap.kalshi_line when snap.pin_line is null.
                    market_snapshot[f"{_snap_ticker}|YES"] = {
                        "adj_edge":   round(yes_adj, 4),
                        "kalshi":     round(yes_ask, 4),
                        "fair":       round(fair, 4),
                        "edge_pct":   round(yes_adj * 100, 1),
                        "kalshi_line": threshold,   # Kalshi threshold (e.g. 8.0)
                    }
                    market_snapshot[f"{_snap_ticker}|NO"] = {
                        "adj_edge":   round(no_adj, 4),
                        "kalshi":     round(1 - yes_bid, 4),
                        "fair":       round(1 - fair, 4),
                        "edge_pct":   round(no_adj * 100, 1),
                        "kalshi_line": threshold,
                    }

                # Log near-misses: markets within 5pp of threshold in either direction
                _near_miss_gap = best_adj - EDGE_THRESHOLD  # negative = below threshold
                if -0.05 < _near_miss_gap < 0:
                    _best_side = "YES" if yes_adj >= no_adj else "NO"
                    _matchup_str = f"{game_info.get('away','?')} @ {game_info.get('home','?')}"
                    print(
                        f"  [near-miss] {mkt_type:<6} {_matchup_str:<30} {_best_side} "
                        f"fair={fair:.3f} ask={yes_ask:.3f} bid={yes_bid:.3f} "
                        f"adj={best_adj:+.1%} (need {EDGE_THRESHOLD:.0%})"
                    )
                if best_adj < EDGE_THRESHOLD:
                    continue
                # Cap: edges above MAX_EDGE are almost certainly line mismatches
                # or stale book data — not real market opportunities.
                if best_adj > MAX_EDGE:
                    continue

                if yes_adj >= no_adj:
                    side      = "YES"
                    k_side    = yes_ask
                    f_side    = fair
                    raw_edge  = yes_raw_edge
                    adj_edge  = yes_adj
                else:
                    side      = "NO"
                    k_side    = 1 - yes_bid
                    f_side    = 1 - fair
                    raw_edge  = no_raw_edge
                    adj_edge  = no_adj

                # Price floor: skip markets priced below MIN_KALSHI_PRICE.
                # Data shows 0/18 wins on sub-15¢ markets — likely threshold
                # mismatches (e.g. Kalshi ">2.5 runs" vs Pinnacle ">8.5 total").
                if k_side < MIN_KALSHI_PRICE:
                    continue

                matchup   = f"{game_info['away']} @ {game_info['home']}"
                # For moneylines, use team_name instead of threshold (no line to dedup on)
                dedup_key = (_norm(matchup), mkt_type,
                             _norm(team_name) if mkt_type == "moneyline" else threshold,
                             side)
                if dedup_key in seen_edges:
                    continue
                seen_edges.add(dedup_key)

                # ── Book-consensus validation ─────────────────────────────
                # books_detail always stores the CANONICAL direction probability:
                #   • total markets  → over_prob  (YES on OVER market)
                #   • spread markets → fav_cover_prob (YES on FAV-covers market)
                #
                # For markets where Kalshi YES = the OPPOSITE canonical direction
                # (total_under or underdog-spread), we must flip the per-book
                # probabilities before passing to the validator so it compares
                # the right side against k_side.
                #
                # "canonical_yes_flip" = True when books_detail represents the
                # OPPOSITE of what Kalshi's YES side means.
                canonical_yes_flip = (
                    direction == "total_under"
                    or (direction == "spread_team"
                        and fav_spread_info is not None
                        and not mkt_team_is_fav)
                )
                if canonical_yes_flip:
                    # Re-express books_detail as P(Kalshi YES wins) per book
                    books_for_validation = {
                        b: round(1.0 - p, 4) for b, p in books_detail.items()
                    }
                else:
                    books_for_validation = books_detail

                consensus_valid, consensus_reason = _validate_book_consensus(
                    books_for_validation, side, k_side
                )
                if not consensus_valid:
                    book_str_rej = "  ".join(
                        f"{b}={p:.1%}" for b, p in sorted(books_for_validation.items())
                    )
                    print(
                        f"  ✗ {mkt_type:<6} {matchup:<35} {side}  "
                        f"REJECTED — {consensus_reason}  [{book_str_rej}]"
                    )
                    continue

                pin_line = None
                if direction == "spread_team" and fav_spread_info:
                    _, (_, fav_pt, _) = fav_spread_info
                    pin_line = fav_pt
                elif direction in ("total_over", "total_under"):
                    pin_line = game_info.get("total", {}).get("over_point")

                raw_title = mkt.get("title") or mkt.get("yes_sub_title") or mkt.get("ticker", "")
                if threshold is None:
                    prop_label = raw_title
                elif str(threshold) in raw_title:
                    prop_label = raw_title
                else:
                    prop_label = f"{raw_title} (>{threshold})"

                # ── Confidence score ──────────────────────────────────────
                confidence = _book_confidence(books_detail)

                # ── Match audit log (totals only) ─────────────────────────
                # Searchable record of which Pinnacle game/line was matched.
                # Lets you spot wrong-game matches by checking pin_line vs kalshi_thresh.
                if mkt_type == "total":
                    _pin_t = locals().get("pin_total", "?")
                    _pin_o = round(locals().get("po", 0) * 100, 1) if locals().get("po") is not None else "?"
                    print(
                        f"  [match] {matchup:<35}  "
                        f"kalshi_thresh={threshold}  pin_line={_pin_t}  pin_over={_pin_o}%  adj={adj_edge:+.1%}"
                    )

                # ── Diagnostic log ────────────────────────────────────────
                book_str = "  ".join(f"{b}={p:.1%}" for b, p in sorted(books_detail.items()))
                print(
                    f"  ✓ {mkt_type:<6} {matchup:<35} {side}  "
                    f"kalshi={k_side:.1%}  fair={f_side:.1%}  "
                    f"raw={raw_edge:+.1%}  adj={adj_edge:+.1%}  "
                    f"conf={confidence:.0%}  [{book_str}]  [{consensus_reason}]"
                )

                # ── Consensus YES/NO probabilities (renormalised to sum to 1) ────
                # consensus_prob is always the OVER/fav-cover (canonical) probability.
                # For total_under / underdog-spread markets, Kalshi YES = canonical NO,
                # so flip to get the true P(Kalshi YES wins).
                if canonical_yes_flip:
                    cons_yes = round(1.0 - consensus_prob, 4) if consensus_prob else None
                else:
                    cons_yes = round(consensus_prob, 4) if consensus_prob else None
                cons_no = round(1.0 - cons_yes, 4) if cons_yes is not None else None

                # per_book_novig: use the already-corrected books_for_validation dict
                # so YES/NO labels in the UI match the actual Kalshi market direction.
                per_book_novig = _build_per_book_novig(books_for_validation, side)

                edges.append({
                    "ticker":               mkt.get("ticker", ""),
                    "title":                prop_label,
                    "kalshi_line":          threshold,   # Kalshi floor_strike (e.g. 8.5) — the line to bet on Kalshi
                    "matchup":              matchup,
                    "side":                 side,
                    "kalshi":               round(k_side, 4),
                    "fair":                 round(f_side, 4),
                    "raw_edge":             round(raw_edge, 4),
                    "edge":                 round(adj_edge, 4),   # post-haircut — used for display/filter
                    "confidence":           confidence,           # book-agreement score 0-1
                    "mkt_type":             mkt_type,
                    "pin_line":             pin_line,
                    "fair_source":          total_fair_src,  # always "exact" — every edge backed by a direct Pinnacle line
                    "books_used":           books_used,
                    "books_detail":         books_detail,
                    "per_book_novig":       per_book_novig,       # {book: {yes_prob, no_prob, yes_american, no_american}}
                    "consensus_yes":        cons_yes,             # weighted-consensus P(YES)
                    "consensus_no":         cons_no,              # weighted-consensus P(NO)  — always 1 - cons_yes
                    "consensus_yes_american": prob_to_american(cons_yes) if cons_yes else None,
                    "consensus_no_american":  prob_to_american(cons_no)  if cons_no  else None,
                    "consensus_prob":       cons_yes,             # legacy alias
                    "is_valid_consensus":   True,                 # always True here — invalids were discarded above
                    "consensus_reason":     consensus_reason,     # e.g. "Confirmed by Pinnacle + DraftKings"
                    "kalshi_price_ts":      now_utc.isoformat(),
                    # Reliable game start (Pinnacle commence_time) for sports whose
                    # ticker doesn't encode it (WNBA/NBA) — see game_index fix above.
                    "commence_time":        game_info.get("commence_time") if game_info else None,
                })

    if no_price_count:
        print(f"  (skipped {no_price_count} markets with no price)")

    _pin_game_count = len(game_index) // max(1, 2)  # approximate unique matchups
    _best_adj_str = f"{_diag_best_adj:+.1%}" if _diag_best_adj > -999 else "n/a"
    print(
        f"  [diag] pin_games={_pin_game_count}  kalshi_events={_diag_kalshi_events}  "
        f"games_matched={_diag_games_matched}  line_matches={_diag_line_matches}  "
        f"edges_raw(+EV)={_diag_edges_raw}  edges_final={len(edges)}  "
        f"best_adj={_best_adj_str}"
    )

    # ── 3. Sort by confidence × adj_edge, correlation-control, top N ─────
    # Confidence-weighted score: rewards bets where all books agree AND edge is large.
    # A 10% edge where DK/FD/Pinnacle all agree outranks a 12% edge where only one
    # book has data or books are far apart.
    edges.sort(key=lambda x: x["confidence"] * x["edge"], reverse=True)
    edges = _apply_correlation_control(edges)
    edges = edges[:TOP_BETS_PER_CYCLE]

    # ── 4. Print final table ──────────────────────────────────────────────
    if not edges:
        print(f"\n  No edges ≥ {EDGE_THRESHOLD:.0%} (adj.) found.")
    else:
        print(f"\n  Top {len(edges)} edge(s) — sorted by confidence × adj.EV:")
        print(f"  {'TYPE':<7} {'MATCHUP':<35} {'PROP':<35} {'SIDE':<4} "
              f"{'PRICE':>7} {'FAIR':>7} {'RAW':>7} {'ADJ':>7} {'CONF':>6} {'BOOKS'}")
        print(f"  {'─'*7} {'─'*35} {'─'*35} {'─'*4} {'─'*7} {'─'*7} {'─'*7} {'─'*7} {'─'*6} {'─'*20}")
        for e in edges:
            bks = ",".join(e.get("books_used", []))
            stars = "★★★" if e["confidence"] >= 0.8 else "★★" if e["confidence"] >= 0.5 else "★"
            print(
                f"  {e['mkt_type']:<7} {e['matchup']:<35} {e['title'][:35]:<35} "
                f"{e['side']:<4} {e['kalshi']:>6.1%} {e['fair']:>6.1%} "
                f"\033[90m{e['raw_edge']:>+6.1%}\033[0m "
                f"\033[92m{e['edge']:>+6.1%}\033[0m "
                f"{stars:>4}  {bks}"
            )

    scan_stats = {
        "pin_games":      _pin_game_count,
        "kalshi_events":  _diag_kalshi_events,
        "games_matched":  _diag_games_matched,
        "line_matches":   _diag_line_matches,
        "edges_raw":      _diag_edges_raw,
        "edges_final":    len(edges),
        "best_adj_pct":   round(_diag_best_adj * 100, 1) if _diag_best_adj > -999 else None,
    }
    return edges, scan_stats, market_snapshot


# ── Player-props helpers ──────────────────────────────────────────────────────
# Standard markets only. Pinnacle does NOT post *_alternate player props on the
# Odds API (verified — only DK/FanDuel do), and we require Pinnacle as the sharp
# anchor, so requesting alternates just wastes ~1.8x credits on lines we reject.
# Crucially, Pinnacle's STANDARD market already returns MULTIPLE lines per player
# (e.g. total bases [0.5, 1.5], strikeouts [4.5, 5.5]). The per-line index in
# build_all_player_props() captures all of them, which is what lets us match
# Kalshi's 0.5 / 2.5 milestone markets to a real Pinnacle price.
# Home runs retired 2026-06-24: extreme-longshot market where the proportional
# no-vig de-vig overstates the fair value, so apparent CLV was an artifact — 43
# shadow bets ran -5.5pp vs expected. Not scanned (saves credits), not displayed.
# Hits and RBIs cut 2026-07-10: zero flagged bets in the full 170-bet sample
# (106 K, 56 TB, 8 Total, 0 Hits, 0 RBI) — pure credit cost with no signal.
# Also halves the per-event props cost (4 credits/event -> 2), the single
# biggest driver of Odds API credit usage.
#
# TOTAL BASES TERMINATED 2026-07-23 (user call). TB was fully shadowed since
# 2026-07-20 (phantom-vig overs, true Kalshi CLV ~0, tradeable + Shin de-vig
# both dead — see project-tb-full-shadow). Shadow logging cost real credits
# (~half of all prop spend) for a market with no viable path to profitability
# without a long outcome-recalibration slog. Dropped from the scan entirely to
# reclaim that budget for MLS (moneyline + total goals). The settled TB track
# record is frozen and still displayed (tagged TERMINATED in the UI); no NEW TB
# is fetched, priced, or flagged. This also ends the TB_NO_EXPERIMENT under-side
# capture (its premise was already weak — see project-tb-full-shadow).
PLAYER_PROP_MARKETS = "pitcher_strikeouts"
# Expanded 2026-10-06 (user call): + rebounds and the points+rebounds+assists
# combo. Odds API keys verified against its docs; Kalshi series (KXNBAREB,
# KXNBAPRA) verified against Kalshi's public /series list. The other combos
# (KXNBAPR/KXNBAPA/KXNBARA -> player_points_rebounds / player_points_assists /
# player_rebounds_assists) also exist on both sides but are deliberately NOT
# added: each market is +1 credit/event/scan and they're near-duplicates of
# PRA/the singles (and share the one-bet-per-player dedup), so marginal edge
# opportunity is low. Pinnacle coverage per market is UNVERIFIED for NBA (WNBA
# Pinnacle had no threes) -- the "Pinnacle coverage" log line in
# scan_player_props shows it on the first live slate; prune any market that
# never shows Pinnacle lines (it can't produce a valid fair and just burns
# credits).
NBA_PLAYER_PROP_MARKETS = "player_points,player_rebounds,player_assists,player_threes,player_points_rebounds_assists"
# WNBA: Pinnacle carries points/rebounds/assists but NOT threes (verified
# 2026-07-10 against the live Odds API — DK/FanDuel have player_threes,
# Pinnacle doesn't). Pinnacle is the required sole fair-value anchor
# (BOOK_WEIGHTS), so threes is omitted — a Pinnacle-less market would never
# produce a valid fair probability anyway.
WNBA_PLAYER_PROP_MARKETS = "player_points,player_rebounds,player_assists"

# WNBA prop line-extrapolation (2026-07-22). MLB rejects a Kalshi rung that
# doesn't match Pinnacle's posted line (see the guard in scan_player_props) —
# Pinnacle posts one basketball line per player, so ~2/3 of Kalshi's rungs were
# dropped. But points/rebounds/assists are high-volume "all-game" accumulators:
# low coefficient of variation, so a distribution fit to Pinnacle's anchor is
# stable near it. We fit that anchor and evaluate at NEARBY Kalshi rungs, ONLY
# for these self-averaging stats and ONLY within WNBA_EXTRAP_MAX_RUNGS — far
# extrapolation reintroduces the thin-tail overconfidence that burned Total Bases
# (a low-volume, lumpy stat).
#
# Model: a NORMAL with SD = cv*mean, NOT Poisson. Poisson forces variance=mean
# (sigma≈sqrt(mu)≈3.3 for ~11 pts), far too thin for points (real SD≈5-6) — it
# over/under-states a rung 1 away by ~5pp, enough to fake an edge. The cv values
# are per-stat priors (unvalidated — watch calibration once bets settle).
WNBA_EXTRAP_PROP_TYPES = {"player_points", "player_rebounds", "player_assists"}
WNBA_EXTRAP_MAX_RUNGS  = 1.5
WNBA_EXTRAP_CV = {"player_points": 0.45, "player_rebounds": 0.45, "player_assists": 0.55}
# Disabled 2026-08-12 (user call): extrapolated WNBA props already ran
# HYPOTHETICAL-only ($0 stake, see _wnba_hypo in kalshi_ev_ui.py) on unvalidated
# cv priors — this turns the extrapolation path off so only an exact Pinnacle/
# Kalshi line match produces a WNBA prop edge at all. Note this doesn't save
# Odds API credits (same fetch either way); it only narrows what a fetched line
# is allowed to produce. Flip back on to restore the wider-but-hypothetical
# behavior; any already-open extrapolated bets are unaffected either way.
WNBA_EXTRAP_ENABLED = False

MLB_PROP_SERIES: Dict[str, str] = {
    "KXMLBKS":   "pitcher_strikeouts",
    "KXMLBTB":   "batter_total_bases",
    "KXMLBOUTS": "pitcher_outs",   # added 2026-07-27, SHADOW. Pinnacle-covered
                                   # (one of the few MLB props it prices besides
                                   # K/TB/HR). Kalshi markets are collected every
                                   # prop scan (free); the paid Odds-API
                                   # pitcher_outs fetch is THROTTLED to an hourly
                                   # cadence in the UI (outs lines are stable —
                                   # they move on scratches, which the 10-15min
                                   # strikeouts scan already tracks) so a ~20-
                                   # contract market doesn't double prop credits.
}

NBA_PROP_SERIES: Dict[str, str] = {
    "KXNBAPTS": "player_points",
    "KXNBAREB": "player_rebounds",
    "KXNBAAST": "player_assists",
    "KXNBA3PT": "player_threes",
    "KXNBAPRA": "player_points_rebounds_assists",
}

WNBA_PROP_SERIES: Dict[str, str] = {
    "KXWNBAPTS": "player_points",
    "KXWNBAREB": "player_rebounds",
    "KXWNBAAST": "player_assists",
}

# NFL props (added 2026-09-03, SHADOW). Pinnacle posts ONE line per
# player-market, period -- verified live TWICE now (initial build, then again
# 2026-09-03 closer to kickoff): DraftKings/FanDuel populate the "_alternate"
# keys with real per-line ladders, Pinnacle never does. Since BOOK_WEIGHTS
# gives Pinnacle 100% and DK/FanDuel 0%, those alternate-only lines get
# computed and then correctly discarded downstream (_weighted_consensus
# returns 0.0 on an all-zero-weight book set, poisson_lambda_from_line's
# 0.05<p<0.95 sanity guard rejects it -- verified no phantom edge risk) --
# they were pure wasted spend. Confirmed live: requesting the alternates
# doubled the real per-event cost (10 credits vs 5, via the Odds API's own
# x-requests-last header) for zero usable data. Dropped here; only the
# single main-line rung gets a genuine exact-line match against Kalshi, same
# as MLB. Revisit only if Pinnacle is ever observed posting real NFL prop
# alternates (unconfirmed as of this writing -- may just not offer them for
# this sport, same as WNBA never offering them for basketball props).
# 2026-11-30 (user call): NFL props narrowed to RECEPTIONS ONLY. The other four
# series (pass yds / rush yds / reception yds / pass TDs) are no longer scanned or
# priced (saves their credits); their settled/open bets still resolve normally via
# the ticker-based settlement + ESPN stat maps in kalshi_ev_ui.py, which are unchanged.
NFL_PROP_SERIES: Dict[str, str] = {
    "KXNFLREC":     "player_receptions",
}
NFL_PLAYER_PROP_MARKETS = "player_receptions"

# NHL goalie saves (added 2026-10-20). Verified against Kalshi's live /series
# list: the only NHL player-stat series are KXNHLSAVE (saves, ONE threshold per
# goalie, listed ~11am PT on game day), KXNHLPTS/KXNHLAST (points/assists) and
# goalscorer markets. There is NO shots-on-goal series on Kalshi at all (the
# only "SOG"/"SHOT" series are soccer: UCL/World Cup), so SOG cannot be wired.
# Priced via the calibrated Negative-Binomial count model (see
# count_model_fair_band), never Poisson -- saves variance/mean ~2.0.
NHL_PROP_SERIES: Dict[str, str] = {
    "KXNHLSAVE": "player_total_saves",
}
NHL_PLAYER_PROP_MARKETS = "player_total_saves"


def _norm_player(name: str) -> str:
    return re.sub(r"[^a-z]", "", _ascii_fold(name).lower())


def _find_player_in_title(title: str, prop_lookup: Dict[str, dict]) -> Optional[dict]:
    title_norm = re.sub(r"[^a-z]", "", _ascii_fold(title).lower())
    # 1. Exact: the player's full normalized name is a substring of the title.
    #    Safe against same-surname confusion — 'eduardorodriguez' matches only
    #    Eduardo, never Grayson.
    for key, pp in prop_lookup.items():
        if key and key in title_norm:
            return pp
    # 2. Surname fallback (rescues name-form mismatches like 'J. Rodriguez').
    #    But if MORE THAN ONE player in the lookup shares the matched surname, the
    #    surname alone can't tell them apart — guessing here is exactly how the
    #    wrong pitcher's line gets applied. Refuse rather than misassign; the
    #    caller's game/team check is the primary guard, this is belt-and-braces.
    surname_hits = []
    for key, pp in prop_lookup.items():
        last = re.sub(r"[^a-z]", "", _ascii_fold(pp["player"].split()[-1]).lower())
        if len(last) > 3 and last in title_norm:
            if _first_name_contradicts(title, pp["player"]):
                continue
            surname_hits.append(pp)
    if len(surname_hits) == 1:
        return surname_hits[0]
    return None


def _first_name_contradicts(title: str, pin_player: str) -> bool:
    """True when the Kalshi title spells out a FIRST name that is plainly a different
    person from Pinnacle's player sharing the surname.

    Found 2026-11-22: Pinnacle's rebounds list had only Ajay Mitchell (OKC); Kalshi's
    "Davion Mitchell: 4+ rebounds" (MIA, same game, so the game/team guard passes)
    fell through to the surname fallback, which saw exactly one Mitchell and borrowed
    Ajay's 4.5 line for Davion (real line ~2.5): a fake +13.2% edge.

    Accept (return False) on any compatible form: one first name is a prefix of the
    other (Cam/Cameron, Nic/Nicolas), the title carries an initial ("J. Rodriguez"),
    or either side lacks a full first name. Only a clearly different given name
    (Davion vs Ajay) contradicts. Nickname-only mismatches (Moe vs Moritz) are now
    refused rather than guessed, the safe direction: no bet instead of a wrong one."""
    t_tokens = re.sub(r"[:(].*$", "", _ascii_fold(title)).split()
    p_tokens = _ascii_fold(pin_player).split()
    if len(t_tokens) < 2 or len(p_tokens) < 2:
        return False
    t_first = re.sub(r"[^a-z]", "", t_tokens[0].lower())
    p_first = re.sub(r"[^a-z]", "", p_tokens[0].lower())
    if len(t_first) < 3 or len(p_first) < 3:
        return False                      # initial or 1-2 letter given name: can't contradict
    return not (t_first.startswith(p_first) or p_first.startswith(t_first))


def build_all_player_props(
    odds_sport: str,
    odds_events: List[dict],
    needed_teams: Optional[set] = None,
    markets: str = None,
    lookahead_hours: float = 48.0,
    max_events: int = None,
    retail_fallback_books: Optional[set] = None,
) -> Tuple[Dict[str, Dict[str, dict]], int]:
    """
    Fetch player-prop odds for all books and build a weighted-consensus
    no-vig over probability per (player, prop_type).

    Returns (player_lookup, credits_spent) -- credits_spent is the real sum
    of Odds API cost across every per-event fetch this call made (added
    2026-09-21 for the per-component credit tracker).

    lookahead_hours bounds how far out a game can be and still get scanned —
    48h fits MLB/WNBA (games are same-day/next-day). NFL needs it widened:
    Pinnacle prices and Kalshi lists a whole week's slate up to ~10 days out,
    and that early, thin-line window is exactly what this scanner exists to
    catch (found live 2026-09-03 -- the default 48h silently zeroed every NFL
    game, since the nearest one was 6+ days away, even though real Pinnacle
    odds already existed for it).

    Returns: { player_norm: { prop_type: {player, line, over_prob, lambda} } }
    """
    if markets is None:
        markets = "pitcher_strikeouts,batter_hits"
    now = datetime.now(timezone.utc)
    target_events = []
    for ev in odds_events:
        ct_str = ev.get("commence_time", "")
        try:
            ct = datetime.fromisoformat(ct_str.replace("Z", "+00:00"))
            if ct <= now or (ct - now).total_seconds() > lookahead_hours * 3600:
                continue
        except ValueError:
            continue
        if needed_teams:
            home_n = _norm(ev.get("home_team", ""))
            away_n = _norm(ev.get("away_team", ""))
            if not (home_n in needed_teams or away_n in needed_teams):
                continue
        target_events.append(ev)

    target_events.sort(key=lambda e: e.get("commence_time", ""))
    target_events = target_events[:(max_events if max_events is not None else MAX_PROP_EVENTS)]

    player_lookup: Dict[str, Dict[str, dict]] = {}
    fetched = 0
    credits_spent = 0   # sum of x-requests-last across every per-event fetch below —
                         # returned to the caller so it can attribute real spend to
                         # this scan (a single LAST_ODDS_USAGE read after the whole
                         # loop would only capture the FINAL event's cost, not the sum)

    for ev in target_events:
        try:
            edata = fetch_player_prop_odds_event(odds_sport, ev["id"], markets=markets)
            credits_spent += LAST_ODDS_USAGE.get("last_cost") or 0
            time.sleep(0.3)
        except Exception as e:
            print(f"    ERROR fetching props for {ev.get('away_team')} @ {ev.get('home_team')}: {e}")
            continue

        # Accumulate per-book, per-player, per-prop-type, PER-LINE prices.
        # Standard and *_alternate markets are merged under the same prop_type so
        # all of a player's lines (0.5 / 1.5 / 2.5 / 3.5 …) coexist.
        # accum[player_norm][prop_type][line][book_key] = {player, over_price, under_price}
        accum: Dict[str, Dict[str, Dict[float, Dict[str, dict]]]] = {}
        # std_line[player_norm][prop_type] = Pinnacle's STANDARD (non-alt) line —
        # used to pick the "main" line for backward-compatible default pricing.
        std_line: Dict[str, Dict[str, float]] = {}

        for bm in edata.get("bookmakers", []):
            bkey = bm["key"]
            if bkey not in BOOK_WEIGHTS:
                continue
            for mkt in bm.get("markets", []):
                mtype_raw = mkt.get("key", "")
                is_alt    = mtype_raw.endswith("_alternate")
                mtype     = mtype_raw.replace("_alternate", "")
                outcomes  = mkt.get("outcomes", [])
                for o in outcomes:
                    direction = (o.get("name") or "").lower()
                    pname     = (o.get("description") or "").strip()
                    pt        = float(o.get("point") or 0)
                    price     = o.get("price", 0)
                    if not pname or direction not in ("over", "under"):
                        continue
                    key = _norm_player(pname)
                    lb = accum.setdefault(key, {}).setdefault(mtype, {}).setdefault(pt, {}).setdefault(bkey, {
                        "player": pname,
                        "over_price": None, "under_price": None,
                    })
                    if direction == "over":
                        lb["over_price"] = price
                    else:
                        lb["under_price"] = price
                    if not is_alt and bkey == "pinnacle":
                        std_line.setdefault(key, {})[mtype] = pt

        # Convert per-book prices → weighted consensus no-vig over probability,
        # building one entry per distinct line so alternate lines are priced from
        # Pinnacle's REAL posted number (not Poisson-extrapolated).
        for player_key, props in accum.items():
            for mtype, lines_dict in props.items():
                line_entries: Dict[float, dict] = {}

                for line_val, book_entries in lines_dict.items():
                    _disp_name = next((be.get("player") for be in book_entries.values() if be.get("player")), player_key)
                    book_probs: Dict[str, float] = {}
                    for bkey, be in book_entries.items():
                        op = be.get("over_price")
                        up = be.get("under_price")
                        if op is None or up is None:
                            continue
                        po, _ = no_vig_prob(op, up)
                        book_probs[bkey] = po

                    if not book_probs:
                        print(f"    [drop] {_disp_name} {mtype} line={line_val}: no book had both over+under prices")
                        continue
                    # Safety: require Pinnacle or 2+ books per line
                    if "pinnacle" not in book_probs and len(book_probs) < 2:
                        print(f"    [drop] {_disp_name} {mtype} line={line_val}: no Pinnacle price, only {list(book_probs.keys())} (need Pinnacle or 2+ books)")
                        continue

                    fair_source  = "exact"
                    used_probs   = book_probs
                    if "pinnacle" in book_probs:
                        consensus_po, _ = _weighted_consensus(book_probs)
                    else:
                        # No Pinnacle line for this rung. _weighted_consensus
                        # would return 0.0 here (every remaining book carries
                        # BOOK_WEIGHTS=0), which the sanity check below always
                        # rejects -- confirmed live 2026-09-11: 204 real NFL
                        # prop comparisons dropped this exact way in one 2h
                        # window, every one backed by a single zero-weight
                        # book. When 2+ books from the DESIGNATED retail set
                        # (mainstream licensed US books, see
                        # retail_fallback_books / NFL_RETAIL_FALLBACK_BOOKS)
                        # independently land on the exact same rung, treat
                        # their plain average as a real -- if structurally
                        # weaker -- fair-value signal instead of discarding it.
                        # Plain (unweighted) average, not _weighted_consensus:
                        # none of these books individually deserves more
                        # trust than another the way Pinnacle does.
                        retail_probs = {bk: p for bk, p in book_probs.items()
                                        if retail_fallback_books and bk in retail_fallback_books}
                        if len(retail_probs) >= 2:
                            consensus_po = sum(retail_probs.values()) / len(retail_probs)
                            fair_source  = "retail_consensus"
                            used_probs   = retail_probs
                        else:
                            consensus_po, _ = _weighted_consensus(book_probs)   # unchanged legacy path

                    lam = poisson_lambda_from_line(line_val, consensus_po)
                    if lam is None:
                        print(f"    [drop] {_disp_name} {mtype} line={line_val}: consensus prob {consensus_po:.3f} failed sanity bounds (books={list(book_probs.keys())})")
                        continue
                    if fair_source == "retail_consensus":
                        print(f"    [retail-consensus] {_disp_name} {mtype} line={line_val}: "
                              f"fair={consensus_po:.1%} from {list(used_probs.keys())} (no Pinnacle line)")

                    # Per-book lambdas — each book fitted to THIS line.
                    per_book_lambdas: Dict[str, float] = {}
                    for bkey, be in book_entries.items():
                        op = be.get("over_price")
                        up = be.get("under_price")
                        if op is None or up is None:
                            continue
                        bpo, _ = no_vig_prob(op, up)
                        blam = poisson_lambda_from_line(line_val, bpo)
                        if blam is not None:
                            per_book_lambdas[bkey] = blam

                    line_entries[line_val] = {
                        "player":            next(iter(book_entries.values()))["player"],
                        "line":              line_val,
                        "over_prob":         consensus_po,
                        "lambda":            lam,
                        "books_used":        list(used_probs.keys()),
                        "books_detail":      used_probs,
                        "fair_source":       fair_source,
                        "per_book_lambdas":  per_book_lambdas,
                        # RAW per-book over/under American odds at this line — the
                        # lossy-lost input for the de-vig study. Carried into the
                        # edge's devig_inputs (TB-only at that stage) so Shin/power
                        # fair can be recomputed offline. Live pricing unaffected.
                        "raw_odds":          {
                            bk: {"over": be.get("over_price"), "under": be.get("under_price")}
                            for bk, be in book_entries.items()
                            if be.get("over_price") is not None and be.get("under_price") is not None
                        },
                    }

                if not line_entries:
                    continue

                # Main line (backward-compat default): Pinnacle's standard line if
                # present, else the line closest to a coin flip.
                main_line = std_line.get(player_key, {}).get(mtype)
                if main_line not in line_entries:
                    main_line = min(
                        line_entries.keys(),
                        key=lambda L: abs(line_entries[L]["over_prob"] - 0.5),
                    )

                # ── TB-only: Negative Binomial overdispersion diagnostic ────────
                # Uses the independently-priced lines above (each already fit to
                # its own Poisson lambda) as two data points to fit a dispersion
                # parameter directly from the market. Diagnostic only -- not read
                # by any live pricing path; see fit_neg_binom_two_point docstring.
                nb_fit = None
                if mtype == "batter_total_bases" and len(line_entries) >= 2:
                    _sorted_lines = sorted(line_entries.keys())
                    _lo_L, _hi_L = _sorted_lines[0], _sorted_lines[-1]
                    nb_fit = fit_neg_binom_two_point(
                        _lo_L, line_entries[_lo_L]["over_prob"],
                        _hi_L, line_entries[_hi_L]["over_prob"],
                    )

                entry = dict(line_entries[main_line])   # default = main line
                entry["lines"] = line_entries           # all lines (incl. alternates)
                entry["nb_fit"] = nb_fit                # (mu, r) diagnostic fit, or None
                entry["commence_time"] = ev.get("commence_time")  # game start — CLV freeze needs it for WNBA/NBA (tickers omit time)
                # Which game this player's line came from — normalized full team
                # names, directly comparable to a Kalshi market's game team keys.
                # scan_player_props rejects the match if the Kalshi market's game
                # doesn't share a team (cross-game name-collision guard).
                _gt = {_norm(ev.get("home_team", "")), _norm(ev.get("away_team", ""))}
                entry["game_teams"] = {t for t in _gt if t}
                # Doubleheader collision guard: the same player + prop across two
                # same-day games collides on this name-only key. We can't tell which
                # game's line pairs with which Kalshi market by name alone, so flag
                # the survivor unusable and skip it downstream — better than pricing
                # the G1 market off G2's line (see the suppressed Muncy bet). Proper
                # fix = game-aware keying (deferred). Interim: skip.
                _prev = player_lookup.get(player_key, {}).get(mtype)
                if _prev is not None and _prev.get("commence_time") != entry["commence_time"]:
                    entry["_dh_collision"] = True
                player_lookup.setdefault(player_key, {})[mtype] = entry

        fetched += 1
        print(f"    [{fetched}] {ev.get('away_team')} @ {ev.get('home_team')} — props fetched")

    print(f"  Built player index: {len(player_lookup)} players across {fetched} game(s)")
    # Per-market Pinnacle coverage (observability only). Pinnacle is the sole
    # fair-value anchor, so a market with no Pinnacle lines can never produce a
    # valid edge -- this makes that visible on the first live slate of a new
    # sport instead of discovering it from a credit bill.
    _pin_cov: Dict[str, List[int]] = {}
    for _by_type in player_lookup.values():
        for _mt, _ent in _by_type.items():
            _c = _pin_cov.setdefault(_mt, [0, 0])
            _c[0] += 1
            if any("pinnacle" in (_le.get("books_used") or [])
                   for _le in (_ent.get("lines") or {}).values()):
                _c[1] += 1
    for _mt, (_n, _np) in sorted(_pin_cov.items()):
        print(f"    Pinnacle coverage {_mt}: {_np}/{_n} players")
    return player_lookup, credits_spent


# ── Prop skip log (2026-11-30) ──────────────────────────────────────────────
# Diagnostic only: every prop candidate that cleared the edge threshold but was
# dropped before becoming a bet gets one JSON line (reason + numbers), so "why so
# few edges" can be answered from data instead of from stdout that Railway
# discards on each redeploy. Never raises, never changes which bets are flagged.
PROP_SKIP_LOG_FILE = os.path.join(os.environ.get("DATA_DIR", "."), "ev_prop_skip_log.jsonl")
_PROP_SKIP_LOG_MAX_BYTES = 5 * 1024 * 1024
_PROP_SKIP_LOG_REPEAT_S  = 30 * 60   # same (ticker, side, reason) logged at most every 30 min
_prop_skip_last: Dict[Tuple[str, str, str], float] = {}

def _log_prop_skip(sport: str, ticker: str, player: str, side: str, reason: str,
                   adj_edge: float, k_side: float = None, detail: dict = None) -> None:
    try:
        now = time.time()
        key = (ticker, side, reason.split(":")[0])
        if now - _prop_skip_last.get(key, 0.0) < _PROP_SKIP_LOG_REPEAT_S:
            return
        _prop_skip_last[key] = now
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "sport": sport, "ticker": ticker,
               "player": player, "side": side, "reason": reason,
               "adj_edge_pct": round(adj_edge * 100, 2),
               "kalshi": round(k_side, 4) if isinstance(k_side, (int, float)) else None}
        if detail:
            rec["detail"] = detail
        try:
            if os.path.getsize(PROP_SKIP_LOG_FILE) > _PROP_SKIP_LOG_MAX_BYTES:
                os.replace(PROP_SKIP_LOG_FILE, PROP_SKIP_LOG_FILE + ".1")
        except OSError:
            pass
        with open(PROP_SKIP_LOG_FILE, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception:
        pass


def scan_player_props(
    odds_sport: str = "baseball_mlb",
    abbr_map: Optional[Dict[str, str]] = None,
    prop_series: Optional[Dict[str, str]] = None,
    prop_markets: Optional[str] = None,
    sport_label: str = "MLB",
    mkt_type_label: str = "prop",
    parse_event_fn=None,
    lookahead_hours: float = 48.0,
    max_events: int = None,
    retail_fallback_books: Optional[set] = None,
) -> Tuple[List[dict], dict, int]:
    """
    Scan Kalshi player-prop markets vs consensus no-vig props.
    Sport-agnostic — pass prop_series, prop_markets, and sport_label for each sport.
    Defaults to MLB configuration. lookahead_hours and max_events pass through to
    build_all_player_props (see its docstring — widen lookahead for sports whose
    books post a whole week's props at once, like NFL; raise max_events past the
    MAX_PROP_EVENTS default for a sport whose slate can exceed it).
    retail_fallback_books: pass a set of book keys (e.g. NFL_RETAIL_FALLBACK_
    BOOKS) to let 2+ of those books' agreement stand in for Pinnacle when
    Pinnacle has no line at all. None (default) preserves exact prior
    behavior for every existing caller — MLB/WNBA never pass this.

    Returns (edges, prop_snapshot, credits_spent) -- credits_spent (added
    2026-09-21) is the real Odds API cost of this call, for the per-
    component credit tracker.
    """
    if abbr_map is None:
        abbr_map = MLB_ABBR
    if prop_series is None:
        prop_series = MLB_PROP_SERIES
    if prop_markets is None:
        prop_markets = PLAYER_PROP_MARKETS
    if parse_event_fn is None:
        parse_event_fn = _parse_mlb_event
    _city_lu = build_city_lookup(abbr_map)   # abbr/full-name → canonical team, for game-match

    print(f"\n{'═'*70}")
    print(f"  {sport_label} Player Props  —  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  EV haircut: {EV_HAIRCUT:.0%}   Min adj. EV: {EDGE_THRESHOLD:.0%}")
    print(f"{'═'*70}")

    now_utc = datetime.now(timezone.utc)
    prop_snapshot: Dict[str, dict] = {}   # all scanned markets regardless of threshold

    # 1. Collect Kalshi prop markets
    kalshi_props: List[dict] = []
    for series, prop_type in prop_series.items():
        try:
            evts = fetch_kalshi_events(series)
        except Exception as e:
            print(f"  [{series}] ERROR: {e}")
            continue
        print(f"  [{series}] → {prop_type}: {len(evts)} event(s)")
        for evt in evts:
            exp_str = evt.get("expected_expiration_time") or evt.get("close_time") or ""
            if not exp_str:
                _nested_mkts = evt.get("markets") or []
                if _nested_mkts:
                    exp_str = _nested_mkts[0].get("expected_expiration_time") or _nested_mkts[0].get("close_time") or ""
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    if exp_dt < now_utc:
                        continue
                except ValueError:
                    pass

            ev_ticker = evt.get("event_ticker", "")
            _kp_away_raw, _kp_home_raw = parse_event_fn(ev_ticker, abbr_map)
            _kp_game_teams = _game_team_keys(_kp_away_raw, _kp_home_raw, _city_lu)
            game_dt   = _parse_ticker_game_time(ev_ticker)
            if game_dt is None and exp_str:
                try:
                    from datetime import timedelta as _tde
                    exp_dt_g = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    is_nba   = any(s in ev_ticker.upper() for s in ("NBA", "KXNBA"))
                    # NHL: observed close_time ~2.8h after puck drop (2026-10-19 PIT@UTA),
                    # so 3.5h would stop scanning ~45min early. 2.5h is safe because the
                    # Odds API commence_time filter in build_all_player_props independently
                    # drops any game that has actually started.
                    is_nhl   = "NHL" in ev_ticker.upper()
                    game_dt  = exp_dt_g - _tde(hours=4.0 if is_nba else (2.5 if is_nhl else 3.5))
                except (ValueError, AttributeError):
                    pass
            if game_dt is not None and game_dt <= now_utc:
                continue  # in-progress game

            ev_title = evt.get("title", "") or ""
            try:
                time.sleep(0.15)
                mkts = fetch_event_markets(ev_ticker)
            except Exception:
                continue
            for mkt in mkts:
                prices = kalshi_prices(mkt)
                if prices is None:
                    continue
                yes_bid, yes_ask = prices
                prop_mid = (yes_bid + yes_ask) / 2
                if prop_mid < PROP_MIN_PRICE or prop_mid > PROP_MAX_PRICE:
                    continue
                floor_str = mkt.get("floor_strike")
                try:
                    threshold = float(floor_str) if floor_str is not None else None
                except (TypeError, ValueError):
                    threshold = None
                if threshold is None:
                    continue
                # Pitcher Outs: whole-inning lines only (see OUTS_SCAN_LINES).
                if prop_type == "pitcher_outs" and threshold not in OUTS_SCAN_LINES:
                    continue
                kalshi_props.append({
                    "series":    series,
                    "prop_type": prop_type,
                    "ev_title":  ev_title,
                    "mkt_title": mkt.get("title") or ev_title or "",
                    "ticker":    mkt.get("ticker", ""),
                    "threshold": threshold,
                    "yes_bid":   yes_bid,
                    "yes_ask":   yes_ask,
                    "game_teams": _kp_game_teams,   # canonical team keys — cross-game collision guard
                })

    if not kalshi_props:
        print("  No open Kalshi prop markets found.")
        return [], {}, 0
    print(f"  Kalshi prop markets collected: {len(kalshi_props)}")

    # 2. Build needed-teams set
    needed_teams: set = set()
    for series in prop_series:
        try:
            evts = fetch_kalshi_events(series)
        except Exception:
            continue
        for evt in evts:
            away_raw, home_raw = parse_event_fn(evt.get("event_ticker", ""), abbr_map)
            lu = build_city_lookup(abbr_map)
            for raw in [away_raw, home_raw]:
                if raw:
                    needed_teams.add(_norm(raw))
                    full = lu.get(_norm(raw))
                    if full:
                        needed_teams.add(_norm(full))

    # 3. Fetch Odds API event list
    try:
        odds_events = fetch_odds_events_list(odds_sport)
    except Exception as e:
        print(f"  ERROR — Odds API events list: {e}")
        return [], {}, 0

    # 4. Build player prop consensus index
    player_lookup, credits_spent = build_all_player_props(
        odds_sport, odds_events, needed_teams or None, markets=prop_markets,
        lookahead_hours=lookahead_hours, max_events=max_events,
        retail_fallback_books=retail_fallback_books)
    if not player_lookup:
        print("  No player prop data available — skipping.")
        return [], {}, 0

    # 5. Match Kalshi markets → consensus fair value
    edges:      List[dict] = []
    seen_edges: set        = set()

    for kp in kalshi_props:
        prop_type    = kp["prop_type"]
        search_title = kp["mkt_title"] or kp["ev_title"]

        prop_sublookup = {
            k: v[prop_type]
            for k, v in player_lookup.items()
            if prop_type in v
        }
        if not prop_sublookup:
            continue

        matched = _find_player_in_title(search_title, prop_sublookup)
        if matched is None:
            continue
        # Captured before any reassignment below -- the per-line dicts matched
        # onto in the exact-alternate-line-match step don't carry nb_fit /
        # commence_time (only the top-level entry from build_all_player_props does).
        _nb_fit = matched.get("nb_fit")
        _commence = matched.get("commence_time")
        _pl_game_teams = matched.get("game_teams") or set()
        # Doubleheader name collision (see build_all_player_props) — skip rather
        # than risk pricing this Kalshi market off the other game's line.
        if matched.get("_dh_collision"):
            print(f"  ⚠ prop  {matched.get('player','?'):<25} SKIPPED — doubleheader name collision (can't game-match)")
            continue

        # ── Cross-game name-collision guard (ROOT FIX, 2026-08-04) ───────────
        # The player matched by name must actually be in THIS Kalshi market's
        # game. Without this, when the correct player is absent from the Pinnacle
        # index, the surname fallback silently borrows a same-surnamed pitcher
        # from a DIFFERENT game (Eduardo Rodriguez/AZ priced off Grayson
        # Rodriguez/BAL → fake +13.2% edge). If both games' team keys are known
        # and share no team, reject — the name matched the wrong person.
        _kp_game_teams = kp.get("game_teams") or set()
        if _kp_game_teams and _pl_game_teams and not (_kp_game_teams & _pl_game_teams):
            print(
                f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — game mismatch "
                f"(Kalshi {sorted(_kp_game_teams)} vs Pinnacle {sorted(_pl_game_teams)}) — name collision, wrong player"
            )
            continue

        # ── Exact alternate-line match ───────────────────────────────────────
        # If Pinnacle posts a real line at the Kalshi threshold (incl. alternate
        # 0.5 / 2.5 / 3.5 milestone lines), price off that real number rather than
        # the default main line. No Poisson extrapolation — Pinnacle's posted
        # no-vig price at the exact line IS the fair value. Requires Pinnacle to
        # be present on that line so it stays a true sharp anchor.
        _kthresh    = kp["threshold"]
        _line_ents  = matched.get("lines", {})
        for _Lval, _lent in _line_ents.items():
            if int(_Lval) == int(_kthresh) and "pinnacle" in _lent.get("books_detail", {}):
                matched = _lent
                break

        # ── Ghost-edge safeguard: integer boundary check ─────────────────────
        # Pinnacle uses half-integer lines (4.5, 5.5, 6.5 …).
        # Kalshi stores integer floor_strikes (5, 6, 7 …) where floor_strike=k
        # means the market resolves YES if the stat is ≥ k+1 (i.e. > k, i.e. ≥ k+1).
        # A Pinnacle "over 5.5" line has int(5.5)=5, which matches Kalshi floor_strike=5.
        # A Pinnacle "over 4.5" line has int(4.5)=4, which does NOT match floor_strike=5.
        # The old 0.5 raw-diff tolerance allowed int(4.5)=4 → floor_strike=5 through
        # because abs(4.5-5.0)=0.5 ≤ 0.5. That caused the Canning ghost edge:
        # Pinnacle "over 4.5 Ks" (P(X≥5)) matched to Kalshi "6+" (P(X≥6)), giving a
        # fake 8.9% edge. The integer boundary check is the correct gate: int(line)
        # must equal int(threshold). abs(5.5-5.0)=0.5 would have passed the old check
        # too, but int(5.5)=5 == int(5.0)=5 is the right semantic test.
        pin_line      = matched["line"]
        kalshi_thresh = kp["threshold"]
        # WNBA self-averaging stats may extrapolate off Pinnacle's anchor to a
        # nearby Kalshi rung (see WNBA_EXTRAP_* notes) instead of being rejected.
        # The Poisson fair below is then a genuine extrapolation, not a wrong-line
        # ghost edge. MLB and far/lumpy WNBA lines stay on the strict guard.
        _wnba_extrap = (
            WNBA_EXTRAP_ENABLED
            and mkt_type_label == "wnba_prop"
            and prop_type in WNBA_EXTRAP_PROP_TYPES
            and abs(pin_line - kalshi_thresh) <= WNBA_EXTRAP_MAX_RUNGS
        )
        # NHL saves: priced by the calibrated NB count model, which extrapolates a
        # bounded number of rungs off the anchor (COUNT_MODEL_MAX_RUNGS) with an
        # explicit uncertainty band -- see count_model_fair_band.
        _count_model = (mkt_type_label in ("nhl_prop", "nba_prop") and prop_type in COUNT_MODEL_R)
        if int(pin_line) != int(kalshi_thresh) and not _wnba_extrap and not _count_model:
            print(
                f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — line mismatch  "
                f"pin={pin_line} (int={int(pin_line)})  kalshi_thresh={kalshi_thresh} (int={int(kalshi_thresh)})"
            )
            continue
        # Also catch any remaining large absolute differences (>0.6) as an extra
        # belt-and-suspenders guard in case a book uses full-integer lines.
        if abs(pin_line - kalshi_thresh) > 0.6 and not _wnba_extrap and not _count_model:
            print(
                f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — abs line diff too large  "
                f"pin={pin_line}  kalshi_thresh={kalshi_thresh}  diff={abs(pin_line - kalshi_thresh):.2f}"
            )
            continue
        if _wnba_extrap and int(pin_line) != int(kalshi_thresh):
            print(
                f"  ↝ WNBA extrap  {matched.get('player','?'):<25} "
                f"pin={pin_line} → kalshi={kalshi_thresh}  (Poisson from anchor, Δ={abs(pin_line-kalshi_thresh):.1f} rungs)"
            )
        print(
            f"  → prop line match  {matched.get('player','?'):<25} "
            f"pin={pin_line}  kalshi_thresh={kalshi_thresh}  (int boundary: {int(pin_line)}=={int(kalshi_thresh)})"
        )

        lam       = matched["lambda"]
        threshold = kp["threshold"]
        t_int     = int(threshold)

        if _wnba_extrap:
            # Normal extrapolation off Pinnacle's anchor (see WNBA_EXTRAP_*).
            # Continuity boundaries: P(X >= n) == P(X > n-0.5) == eval at int+0.5.
            _cv = WNBA_EXTRAP_CV.get(prop_type, 0.45)
            _nf = normal_prop_fair_over(int(matched["line"]) + 0.5,
                                        matched["over_prob"],
                                        int(threshold) + 0.5, _cv)
            fair_over = _nf if _nf is not None else (1.0 - poisson_cdf(t_int, lam))
        else:
            fair_over = 1.0 - poisson_cdf(t_int, lam)
        fair_under = 1.0 - fair_over

        # Conservative per-side fair values (default = the point estimate). For the
        # NHL count model each side is judged against the corner of the
        # (de-vig spec x dispersion) band LEAST favorable to that bet.
        fair_over_y  = fair_over
        fair_under_n = fair_under
        _count_band  = None
        if _count_model:
            _ro = (matched.get("raw_odds") or {}).get("pinnacle")
            _corners = {"anchor": matched["over_prob"]}
            if _ro and _ro.get("over") is not None and _ro.get("under") is not None \
                    and matched.get("fair_source", "exact") == "exact":
                _corners = {"proportional": no_vig_prob(_ro["over"], _ro["under"])[0],
                            "power":        power_devig_prob(_ro["over"], _ro["under"])[0]}
            _count_band = count_model_fair_band(pin_line, _corners, threshold,
                                                 count_model_r(prop_type, pin_line),
                                                 count_model_max_rungs(prop_type),
                                                 count_model_bias(prop_type))
            if _count_band is None:
                print(f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — count model cannot price rung "
                      f"pin={pin_line} → kalshi={threshold} (>{count_model_max_rungs(prop_type)} from the line, unfittable, or band >{COUNT_MODEL_MAX_BAND:.0%})")
                continue
            # NBA exact rung (Pinnacle's own line): no extrapolation, so no model
            # error to guard against -- keep the plain de-vigged point estimate
            # computed above instead of shaving it to the proportional/power corner.
            if _count_band["rungs"] > 0 or mkt_type_label != "nba_prop":
                fair_over    = _count_band["point"]
                fair_under   = 1.0 - fair_over
                fair_over_y  = _count_band["lo"]
                fair_under_n = 1.0 - _count_band["hi"]
            if _count_band["rungs"] > 0:
                print(f"  ↝ {sport_label} count-model  {matched.get('player','?'):<25} pin={pin_line} → kalshi={threshold} "
                      f"({_count_band['rungs']} rung(s))  fair={fair_over:.1%}  band=[{_count_band['lo']:.1%}, {_count_band['hi']:.1%}]")

        # ── TB-only: parallel Negative Binomial fair value (diagnostic) ─────
        # Computed alongside the live Poisson fair_over above but NEVER used
        # for fair/edge/raw_edge below -- those stay Poisson-only. Purely for
        # forward comparison against realized outcomes once enough bets
        # accumulate, same "capture now, decide later" pattern as the 2026-
        # 07-15 de-vig study. None when no 2-line fit was available (see
        # fit_neg_binom_two_point) or this isn't a TB prop.
        nb_fair_over  = None
        nb_fair_under = None
        if _nb_fit is not None:
            _nb_mu, _nb_r = _nb_fit
            nb_fair_over  = 1.0 - neg_binom_cdf(t_int, _nb_mu, _nb_r)
            nb_fair_under = 1.0 - nb_fair_over

        # ── Prop lambda sanity check ─────────────────────────────────────────
        # Convert each retail book's lambda to the same Kalshi threshold and
        # compare against Pinnacle. A >12pp gap means Pinnacle's line is likely
        # stale (pre-lineup early price). Shadow the bet rather than flagging.
        _per_book_lams = matched.get("per_book_lambdas", {})
        _retail_lams   = {b: l for b, l in _per_book_lams.items() if b != "pinnacle"}
        _prop_sanity_shadow = False
        if _count_model:
            # Poisson per-book lambdas are the wrong shape for saves; compare the
            # retail books' own de-vigged over at the SAME line, pushed through the
            # same NB model, against the Pinnacle-anchored point fair value.
            _nhl_retail = []
            for _bk, _bp in (matched.get("books_detail") or {}).items():
                if _bk == "pinnacle":
                    continue
                _rb = count_model_fair_band(pin_line, {"b": _bp}, threshold,
                                            count_model_r(prop_type, pin_line),
                                            count_model_max_rungs(prop_type),
                                            count_model_bias(prop_type))
                if _rb is not None:
                    _nhl_retail.append(_rb["point"])
            if "pinnacle" in _per_book_lams and _nhl_retail:
                _avg_retail = sum(_nhl_retail) / len(_nhl_retail)
                if abs(fair_over - _avg_retail) > PROP_LAMBDA_SANITY_GAP:
                    print(f"  ⚠ prop  {matched.get('player','?'):<25} SANITY SHADOW — NB fair={fair_over:.1%} "
                          f"vs retail NB avg={_avg_retail:.1%}")
                    _prop_sanity_shadow = True
        elif "pinnacle" in _per_book_lams and _retail_lams:
            _retail_fairs = [1.0 - poisson_cdf(t_int, l) for l in _retail_lams.values()]
            _avg_retail   = sum(_retail_fairs) / len(_retail_fairs)
            _gap          = abs(fair_over - _avg_retail)
            if _gap > PROP_LAMBDA_SANITY_GAP:
                _retail_str = "  ".join(
                    f"{b}={1.0 - poisson_cdf(t_int, l):.1%}"
                    for b, l in _retail_lams.items()
                )
                print(
                    f"  ⚠ prop  {matched.get('player','?'):<25} "
                    f"SANITY SHADOW — Pinnacle fair={fair_over:.1%} vs retail avg={_avg_retail:.1%} "
                    f"(gap={_gap:.1%} > {PROP_LAMBDA_SANITY_GAP:.0%})  [{_retail_str}]"
                )
                _prop_sanity_shadow = True

        yes_bid, yes_ask = kp["yes_bid"], kp["yes_ask"]
        yes_raw  = fair_over_y  - yes_ask
        no_raw   = fair_under_n - (1.0 - yes_bid)

        yes_fee  = KALSHI_FEE_RATE * fair_over_y  * (1 - yes_ask)
        no_fee   = KALSHI_FEE_RATE * fair_under_n * yes_bid
        yes_adj  = (yes_raw - yes_fee) * (1 - EV_HAIRCUT)
        no_adj   = (no_raw  - no_fee)  * (1 - EV_HAIRCUT)

        best_adj = max(yes_adj, no_adj)

        # Full prop snapshot — capture current Kalshi + Pinnacle for ALL markets
        # regardless of threshold so the UI can show live prices on logged bets
        # even after the edge has closed.
        _snap_ticker = kp.get("ticker", "")
        if _snap_ticker:
            # pin_line / pin_over: Pinnacle's posted line and de-vigged P(over) at THIS scan.
            # The UI records them on open NBA-prop bets so the last pre-tip scan becomes the
            # bet's Pinnacle closing line (see _record_nba_prop_pin_close). Extra keys only.
            _pin_over = matched.get("over_prob")
            _pin_extra = {"pin_line": pin_line,
                          "pin_over": round(_pin_over, 4) if isinstance(_pin_over, (int, float)) else None}
            prop_snapshot[f"{_snap_ticker}|YES"] = {
                "adj_edge": round(yes_adj, 4), "kalshi": round(yes_ask, 4),
                "fair": round(fair_over, 4),   "edge_pct": round(yes_adj * 100, 1), **_pin_extra,
            }
            prop_snapshot[f"{_snap_ticker}|NO"] = {
                "adj_edge": round(no_adj, 4), "kalshi": round(1 - yes_bid, 4),
                "fair": round(fair_under, 4), "edge_pct": round(no_adj * 100, 1), **_pin_extra,
            }

        # TB NO-side experiment: let a slight UNDER edge through even below the
        # global threshold (TB is fully shadowed downstream, so this only builds a
        # risk-free sample — see TB_NO_EXPERIMENT_THRESHOLD).
        _tb_no_exp = (_snap_ticker.upper().startswith("KXMLBTB")
                      and no_adj >= TB_NO_EXPERIMENT_THRESHOLD)

        if best_adj < EDGE_THRESHOLD and not _tb_no_exp:
            continue
        if best_adj > PROP_MAX_EDGE:   # 15% cap — tighter than game-line MAX_EDGE (20%); very large prop edges are almost always a mismatch
            print(
                f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — adj edge {best_adj:.1%} > PROP_MAX_EDGE {PROP_MAX_EDGE:.0%}"
            )
            _log_prop_skip(sport_label, _snap_ticker, matched.get("player", "?"),
                           "YES" if yes_adj >= no_adj else "NO", "over_max_edge", best_adj,
                           yes_ask if yes_adj >= no_adj else 1 - yes_bid,
                           {"pin_line": pin_line, "threshold": threshold, "fair_source": matched.get("fair_source")})
            continue
        # Strikeout-specific hard cap (automation backstop). Real KXMLBKS edges are
        # 2–4%; anything > STRIKEOUT_MAX_EDGE is a collision/stale line, never a
        # genuine edge. This is the last line of defense before a K edge could
        # reach an autonomous order — keep it even though the guards above should
        # already have caught the cause.
        _is_strikeout = (kp.get("ticker", "").upper().startswith("KXMLBKS")
                         or prop_type == "pitcher_strikeouts")
        if _is_strikeout and best_adj > STRIKEOUT_MAX_EDGE:
            print(
                f"  ✗ prop  {matched.get('player','?'):<25} REJECTED — strikeout edge {best_adj:.1%} "
                f"> STRIKEOUT_MAX_EDGE {STRIKEOUT_MAX_EDGE:.0%} (real K edges are 2–4%; large = collision/stale)"
            )
            _log_prop_skip(sport_label, _snap_ticker, matched.get("player", "?"),
                           "YES" if yes_adj >= no_adj else "NO", "over_strikeout_cap", best_adj)
            continue

        # ── Large Pinnacle-only edge → DEFER (wait for retail) ────────────────
        # Pinnacle stays the driver: small edges fund on Pinnacle alone. But a
        # LARGE edge with no retail book posted yet is indistinguishable from a
        # stale/soft early Pinnacle line (the Marte case). Rather than fund a
        # possible fake or shadow a possible real edge, we SKIP it this cycle.
        # On a later scan, once DK/FanDuel post: if they confirm, it funds then;
        # if they disagree, _validate_book_consensus rejects it; if Pinnacle was
        # stale, it corrects and the edge is simply gone. Real early Pinnacle
        # edges survive and get funded; stale ones never do.
        if not _retail_lams and best_adj >= PROP_PIN_ONLY_MAX_EDGE:
            print(
                f"  ⏳ prop  {matched.get('player','?'):<25} "
                f"DEFERRED — Pinnacle-only edge {best_adj:.1%} ≥ {PROP_PIN_ONLY_MAX_EDGE:.0%}, "
                f"waiting for retail (DK/FD) to post & confirm before funding"
            )
            _log_prop_skip(sport_label, _snap_ticker, matched.get("player", "?"),
                           "YES" if yes_adj >= no_adj else "NO", "deferred_pin_only_no_retail", best_adj,
                           yes_ask if yes_adj >= no_adj else 1 - yes_bid,
                           {"pin_line": pin_line, "threshold": threshold, "fair_source": matched.get("fair_source"),
                            "books": sorted((matched.get("books_detail") or {}).keys())})
            continue

        if _tb_no_exp:
            # experiment: force the UNDER side regardless of which side scored best
            side, k_side, f_side, raw_edge, adj_edge = "NO",  1 - yes_bid, fair_under, no_raw,  no_adj
            nb_f_side = nb_fair_under
        elif yes_adj >= no_adj:
            side, k_side, f_side, raw_edge, adj_edge = "YES", yes_ask,     fair_over_y,  yes_raw, yes_adj
            nb_f_side = nb_fair_over
        else:
            side, k_side, f_side, raw_edge, adj_edge = "NO",  1 - yes_bid, fair_under_n, no_raw,  no_adj
            nb_f_side = nb_fair_under

        # Price floor — same rule as game-line scanner
        if k_side < MIN_KALSHI_PRICE:
            _log_prop_skip(sport_label, _snap_ticker, matched.get("player", "?"), side,
                           "below_min_kalshi_price", adj_edge, k_side)
            continue

        matchup   = search_title.split(":")[0].strip() if ":" in search_title else search_title
        dedup_key = (kp["ticker"], side)
        if dedup_key in seen_edges:
            continue
        seen_edges.add(dedup_key)

        books_detail = matched.get("books_detail", {})
        prop_fair_source = matched.get("fair_source", "exact")
        # NHL count model: books_detail holds each book's P(over) at the ANCHOR
        # line, but the consensus check compares it to a Kalshi price at the
        # RUNG. Push every book through the same NB model to the rung first, so
        # the cross-check is like-for-like instead of rubber-stamping extrapolations.
        if _count_model and _count_band and _count_band["rungs"] > 0:
            _bd_rung = {}
            for _bk, _bp in books_detail.items():
                _rb = count_model_fair_band(pin_line, {"b": _bp}, threshold,
                                            count_model_r(prop_type, pin_line),
                                            count_model_max_rungs(prop_type),
                                            count_model_bias(prop_type))
                if _rb is not None:
                    _bd_rung[_bk] = _rb["point"]
            if _bd_rung:
                books_detail = _bd_rung

        # ── Book-consensus validation ─────────────────────────────────────
        consensus_valid, consensus_reason = _validate_book_consensus(
            books_detail, side, k_side, fair_source=prop_fair_source
        )
        if not consensus_valid:
            book_str_rej = "  ".join(f"{b}={p:.1%}" for b, p in sorted(books_detail.items()))
            print(
                f"  ✗ prop  {matched['player']:<25} {side}  "
                f"REJECTED — {consensus_reason}  [{book_str_rej}]"
            )
            _log_prop_skip(sport_label, _snap_ticker, matched.get("player", "?"), side,
                           "consensus_rejected: " + consensus_reason[:90], adj_edge, k_side,
                           {"books": {b: round(p, 4) for b, p in books_detail.items()},
                            "fair_side": round(f_side, 4), "raw_edge_pct": round(raw_edge * 100, 2),
                            "fair_source": prop_fair_source})
            continue

        confidence   = _book_confidence(books_detail)
        book_str     = "  ".join(f"{b}={p:.1%}" for b, p in sorted(books_detail.items()))
        print(
            f"  ✓ prop  {matched['player']:<25} {side}  "
            f"kalshi={k_side:.1%}  fair={f_side:.1%}  "
            f"raw={raw_edge:+.1%}  adj={adj_edge:+.1%}  conf={confidence:.0%}  "
            f"[{book_str}]  [{consensus_reason}]"
        )

        # ── Consensus YES/NO for prop (over = YES side) ─────────────────
        prop_cons_yes = round(matched["over_prob"], 4)
        prop_cons_no  = round(1.0 - matched["over_prob"], 4)
        prop_per_book = _build_per_book_novig(books_detail, side)

        edges.append({
            "ticker":               kp["ticker"],
            "title":                f"{search_title} (line {matched['line']})",
            "kalshi_line":          kp.get("floor_strike"),
            "matchup":              matchup,
            "side":                 side,
            "kalshi":               round(k_side, 4),
            "fair":                 round(f_side, 4),
            "raw_edge":             round(raw_edge, 4),
            "edge":                 round(adj_edge, 4),
            "tb_no_experiment":     _tb_no_exp,   # flagged below global threshold for the TB under-side test
            "confidence":           confidence,
            "mkt_type":             mkt_type_label,
            "commence_time":        _commence,   # Pinnacle game start — CLV freeze needs it (WNBA/NBA tickers omit the time)
            "pin_line":             matched["line"],
            "prop_type":            prop_type,
            "books_used":           matched.get("books_used", []),
            "books_detail":         books_detail,
            "fair_source":          prop_fair_source,
            "fair_band":            ({k: round(v, 4) for k, v in _count_band.items()} if _count_band else None),
            "per_book_novig":       prop_per_book,
            # De-vig study (2026-07-14): TB-ONLY per user directive — Strikeouts
            # left as-is (Shin ≈ proportional on K's centered lines, ~0.1pp, so
            # capturing K adds nothing). For TB (lopsided, favorite-longshot
            # suspect) capture the raw per-book over/under odds at the matched
            # Pinnacle line + line + prop_type. With the Kalshi threshold (in the
            # ticker) this replays the full pipeline offline under proportional/
            # Shin/power for an out-of-sample calibration comparison. Live TB fair
            # above is still proportional — capture is observability only.
            "devig_inputs":         (
                {"line": matched["line"], "prop_type": prop_type,
                 "raw_odds": matched.get("raw_odds", {})}
                if prop_type == "batter_total_bases" else None
            ),
            # Negative Binomial overdispersion diagnostic (2026-07-19), TB-only.
            # Parallel fair value computed from a dispersion parameter fit off
            # Pinnacle's own two independently-posted lines -- NOT used for
            # fair/edge/raw_edge/staking above, which stay Poisson-only. None
            # when fewer than 2 usable lines were posted or the two-line fit
            # found no reliable overdispersion signal (see
            # fit_neg_binom_two_point). Compare against realized outcomes once
            # enough bets accumulate before ever wiring this into live pricing.
            "nb_fair":              round(nb_f_side, 4) if nb_f_side is not None else None,
            "nb_fit_params":        (
                {"mu": round(_nb_fit[0], 4), "r": round(_nb_fit[1], 4)}
                if _nb_fit is not None else None
            ),
            "consensus_yes":        prop_cons_yes,
            "consensus_no":         prop_cons_no,
            "consensus_yes_american": prob_to_american(prop_cons_yes),
            "consensus_no_american":  prob_to_american(prop_cons_no),
            "consensus_prob":       prop_cons_yes,   # legacy alias
            "is_valid_consensus":   True,
            "consensus_reason":     consensus_reason,  # e.g. "Confirmed by Pinnacle + FanDuel"
            "kalshi_price_ts":      now_utc.isoformat(),
            "sanity_shadow":        _prop_sanity_shadow,
        })

    # Sort by confidence × adj_edge, correlation-control, top N
    edges.sort(key=lambda x: x["confidence"] * x["edge"], reverse=True)
    edges = _apply_correlation_control(edges)
    edges = edges[:TOP_BETS_PER_CYCLE]

    if not edges:
        print(f"  No player-prop edges ≥ {EDGE_THRESHOLD:.0%} (adj.) found.")
    else:
        print(f"\n  Top {len(edges)} prop edge(s) — sorted by confidence × adj.EV:")
        print(f"  {'PROP TYPE':<22} {'PLAYER / TITLE':<42} {'SIDE':<4} {'RAW':>6} {'ADJ':>6} {'CONF':>5}")
        for e in edges:
            stars = "★★★" if e["confidence"] >= 0.8 else "★★" if e["confidence"] >= 0.5 else "★"
            print(
                f"  {e['prop_type']:<22} {e['title'][:42]:<42} "
                f"{e['side']:<4} {e['raw_edge']:>+5.1%} "
                f"\033[92m{e['edge']:>+5.1%}\033[0m  {stars}"
            )
    return edges, prop_snapshot, credits_spent


def scan_nba_player_props(lookahead_hours: float = 48.0) -> Tuple[List[dict], dict, int]:
    """Scan Kalshi NBA player-prop markets (points, rebounds, assists, 3s, PRA)."""
    return scan_player_props(
        odds_sport      = "basketball_nba",
        abbr_map        = NBA_ABBR,
        prop_series     = NBA_PROP_SERIES,
        prop_markets    = NBA_PLAYER_PROP_MARKETS,
        sport_label     = "NBA",
        mkt_type_label  = "nba_prop",
        parse_event_fn  = _parse_nba_event,
        lookahead_hours = lookahead_hours,
    )


def scan_nhl_player_props(lookahead_hours: float = 48.0) -> Tuple[List[dict], dict, int]:
    """Scan Kalshi NHL goalie-saves markets (KXNHLSAVE). Priced by the calibrated
    Negative-Binomial count model; DK/FanDuel/etc. fill in via the retail-consensus
    fallback when Pinnacle posts no saves line."""
    return scan_player_props(
        odds_sport      = "icehockey_nhl",
        abbr_map        = NHL_ABBR,
        prop_series     = NHL_PROP_SERIES,
        prop_markets    = NHL_PLAYER_PROP_MARKETS,
        sport_label     = "NHL",
        mkt_type_label  = "nhl_prop",
        parse_event_fn  = _parse_nba_event,   # date-only tickers, same split logic
        lookahead_hours = lookahead_hours,
        retail_fallback_books = NFL_RETAIL_FALLBACK_BOOKS,
    )


def scan_wnba_player_props() -> Tuple[List[dict], dict, int]:
    """Scan Kalshi WNBA player-prop markets (points, rebounds, assists).
    WNBA tickers use the same no-time-component format as NBA — reuse
    _parse_nba_event for team-abbreviation splitting."""
    return scan_player_props(
        odds_sport      = "basketball_wnba",
        abbr_map        = WNBA_ABBR,
        prop_series     = WNBA_PROP_SERIES,
        prop_markets    = WNBA_PLAYER_PROP_MARKETS,
        sport_label     = "WNBA",
        mkt_type_label  = "wnba_prop",
        parse_event_fn  = _parse_nba_event,
    )


# ── MLS (soccer) — moneyline (3-way) + total goals ───────────────────────────
# Added 2026-07-23 with the credits freed by terminating Total Bases. Soccer is
# structurally different from MLB/WNBA (a THIRD moneyline outcome — the draw —
# and low-count Poisson totals), so it gets a dedicated scanner rather than
# threading special-cases through scan_sport (keeps the proven MLB/WNBA path
# untouched). Pinnacle is the sole fair-value anchor, same as every other
# market. Launches SHADOW-first (KXMLS in SHADOW_MARKETS, UI side) until it
# earns a CLV/calibration track record.
#
# Kalshi MLS market shapes (verified live):
#   KXMLSGAME-<date><HOMEAWAY>-<CODE>  three binary markets per game:
#       -<HOMECODE>  YES = home team wins
#       -<AWAYCODE>  YES = away team wins
#       -TIE         YES = draw
#   KXMLSTOTAL-<date><HOMEAWAY>-<n>    over 0.5 / 1.5 / … / 5.5 goals (YES = over)
#
# DOUBLE CHANCE is automatic — it's the NO side of a team/tie market, which the
# YES/NO edge logic already evaluates:
#   NO on away-team market  = home win OR draw   (1X)
#   NO on home-team market  = away win OR draw   (X2)
#   NO on TIE               = either team wins    (12, "no draw")
# Correct 3-way de-vig (fair probs summing to 1) is what makes the NO/DC price
# right, so no separate market wiring is needed.
#
# code → (Pinnacle team name for odds matching, ESPN team id for logos/live).
# All 30 MLS teams; Kalshi codes taken from live KXMLSGAME market tickers.
MLS_TEAMS: Dict[str, Dict[str, str]] = {
    "ATL":  {"pin": "Atlanta United FC",      "espn": "18418"},
    "ATX":  {"pin": "Austin FC",              "espn": "20906"},
    "MTL":  {"pin": "CF Montreal",            "espn": "9720"},
    "CLT":  {"pin": "Charlotte FC",           "espn": "21300"},
    "CHI":  {"pin": "Chicago Fire",           "espn": "182"},
    "COL":  {"pin": "Colorado Rapids",        "espn": "184"},
    "CLB":  {"pin": "Columbus Crew SC",       "espn": "183"},
    "DCU":  {"pin": "D.C. United",            "espn": "193"},
    "CIN":  {"pin": "FC Cincinnati",          "espn": "18267"},
    "DAL":  {"pin": "FC Dallas",              "espn": "185"},
    "HOU":  {"pin": "Houston Dynamo",         "espn": "6077"},
    "MIA":  {"pin": "Inter Miami CF",         "espn": "20232"},
    "LAG":  {"pin": "LA Galaxy",              "espn": "187"},
    "LAFC": {"pin": "Los Angeles FC",         "espn": "18966"},
    "MIN":  {"pin": "Minnesota United FC",    "espn": "17362"},
    "NSH":  {"pin": "Nashville SC",           "espn": "18986"},
    "NE":   {"pin": "New England Revolution", "espn": "189"},
    "NYC":  {"pin": "New York City FC",       "espn": "17606"},
    "NYRB": {"pin": "New York Red Bulls",     "espn": "190"},
    "ORL":  {"pin": "Orlando City SC",        "espn": "12011"},
    "PHI":  {"pin": "Philadelphia Union",     "espn": "10739"},
    "POR":  {"pin": "Portland Timbers",       "espn": "9723"},
    "RSL":  {"pin": "Real Salt Lake",         "espn": "4771"},
    "SD":   {"pin": "San Diego FC",           "espn": "22529"},
    "SJ":   {"pin": "San Jose Earthquakes",   "espn": "191"},
    "SEA":  {"pin": "Seattle Sounders FC",    "espn": "9726"},
    "SKC":  {"pin": "Sporting Kansas City",   "espn": "186"},
    "STL":  {"pin": "St. Louis City SC",      "espn": "21812"},
    "TOR":  {"pin": "Toronto FC",             "espn": "7318"},
    "VAN":  {"pin": "Vancouver Whitecaps FC", "espn": "9727"},
}
_MLS_PIN_TO_CODE = {v["pin"]: k for k, v in MLS_TEAMS.items()}
MLS_MAX_TOTAL_RUNGS = 2.5   # only price Kalshi over-x.5 rungs within this many
                            # goals of Pinnacle's line — the Poisson tail gets
                            # unreliable far out (mild overdispersion), same
                            # guard philosophy as WNBA_EXTRAP_MAX_RUNGS.


# ── Soccer scan schedule (lineup-anchored) ───────────────────────────────────
# Soccer is scanned ONLY at fixed pre-kickoff checkpoints — never earlier, never
# after kickoff. The cluster at 70/55/40 brackets the typical starting-lineup
# announcement (~60-75 min out): we cannot query the real lineup-drop event, and
# its exact timing varies by league/broadcaster, so we bracket the estimate with
# three passes rather than pretend to detect it. 15 catches late Kalshi book
# movement reacting to that news. Tune here, not in the scan loop.
SOCCER_SCAN_CHECKPOINTS = [720, 360, 70, 55, 40, 15]   # minutes before kickoff
SOCCER_CHECKPOINT_TOL_M = 5                            # ± band per checkpoint
# NOTE: the band (2×TOL = 10 min) is deliberately WIDER than the scan cadence
# (~6 min) so a cycle can't step over a checkpoint — which means a band can hold
# two cycles, so _soccer_fired below is required to stop a checkpoint re-firing.
# The bands never overlap each other (nearest pair 70/55 leaves a 5-min gap).
SOCCER_LOOKAHEAD_H = 12   # outer bound for the FREE /events short-circuit — no
                          # game further out than the widest checkpoint matters.

# (game_id, checkpoint) -> cycle_id of the scan that fired it. A checkpoint may
# only fire ONCE per game; entries from the same cycle are allowed through so
# every market loop (moneyline/totals/BTTS) sees the game within that one scan.
#
# PERSISTED to disk so a restart can't re-fire a checkpoint that already ran —
# without this, redeploying while a game sat in a band cost an extra scan. Uses
# the same volume as the rest of the state (/data on Railway, script dir local).
_SOCCER_STATE_DIR = ("/data" if (os.path.isdir("/data") and os.environ.get("RAILWAY_ENVIRONMENT"))
                     else os.path.dirname(os.path.abspath(__file__)))
SOCCER_FIRED_FILE = os.path.join(_SOCCER_STATE_DIR, "ev_soccer_fired.json")


def _load_soccer_fired() -> Dict[Tuple[str, int], str]:
    """Restore fired checkpoints. Stored as [game_id, checkpoint, cycle_id]
    triples because JSON can't key on tuples. A restored cycle_id can never
    equal the current cycle's, which is exactly the behaviour we want: a
    checkpoint fired before the restart stays fired."""
    try:
        import json as _json
        with open(SOCCER_FIRED_FILE, "r") as f:
            rows = _json.load(f)
        return {(str(g), int(c)): str(cy) for g, c, cy in rows}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"  WARNING: could not load soccer checkpoint state: {exc}")
        return {}


def _save_soccer_fired() -> None:
    """Atomic write (temp file + rename) so a crash mid-save can't corrupt it."""
    try:
        import json as _json, tempfile as _tempfile
        rows = [[g, c, cy] for (g, c), cy in _soccer_fired.items()]
        fd, tmp = _tempfile.mkstemp(dir=_SOCCER_STATE_DIR, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            _json.dump(rows, f)
        os.replace(tmp, SOCCER_FIRED_FILE)
    except Exception as exc:
        print(f"  WARNING: could not save soccer checkpoint state: {exc}")


_soccer_fired: Dict[Tuple[str, int], str] = _load_soccer_fired()


# ── Path-B instrumentation: per-checkpoint Pinnacle-fair vs Kalshi-book log ────
# Append-only JSONL time series. At every checkpoint scan we record, for each
# priced soccer market, the sharp de-vigged fair AND the Kalshi bid/ask. This is
# the raw data to answer the open question: when Pinnacle's line moves around the
# lineup (the 70/55/40 cluster), does Kalshi LAG it — and would entering that lag
# have been +EV at settlement? Purely observational; it never affects a bet.
# JSONL (one line per observation) is chosen over the MLB dict-history: it's
# append-only (no read-modify-write of the whole file), naturally a time series,
# and trivial to analyze. Joins to settlement via `ticker`.
SOCCER_LINES_FILE = os.path.join(_SOCCER_STATE_DIR, "ev_soccer_lines.jsonl")
_SOCCER_LINES_MAX_BYTES = 200 * 1024 * 1024   # ~200MB hard cap; stop appending
                                              # rather than grow unbounded (Phase 1
                                              # is a few weeks of collection).


def _log_soccer_line(fair: float, yes_bid: float, yes_ask: float, commence_time,
                     mkt_type: str, ticker: str, title: str, now: datetime) -> None:
    """Append one (Pinnacle fair, Kalshi book) observation. Best-effort — any
    failure is swallowed so instrumentation can never break a scan."""
    try:
        import json as _json
        if os.path.exists(SOCCER_LINES_FILE) and os.path.getsize(SOCCER_LINES_FILE) > _SOCCER_LINES_MAX_BYTES:
            return
        ttk = minutes_to_kickoff(commence_time, now)
        rec = {
            "ts":     now.isoformat(),
            "ttk":    round(ttk, 1) if ttk is not None else None,
            "cp":     soccer_due_checkpoint(commence_time, now),
            "ct":     commence_time,
            "mkt":    mkt_type,
            "ticker": ticker,
            "title":  title,
            "fair":   round(fair, 4),      # sharp de-vigged YES-side probability
            "kbid":   round(yes_bid, 4),   # Kalshi YES bid / ask → mid + spread
            "kask":   round(yes_ask, 4),
        }
        with open(SOCCER_LINES_FILE, "a") as f:   # single-line append: atomic on POSIX
            f.write(_json.dumps(rec) + "\n")
    except Exception:
        pass


def _soccer_game_id(home: str, away: str, commence_time) -> str:
    """Stable per-match key. commence_time leads so stale entries can be pruned
    by parsing it back out. Built from the Odds-API game identity, which is the
    same on both sides (the free /events short-circuit and the matched game)."""
    return f"{commence_time}|{home}|{away}"


def soccer_due_checkpoint(commence_time, now: Optional[datetime] = None) -> Optional[int]:
    """The checkpoint whose band currently contains this game, else None.
    PREGAME ONLY — returns None once minutes-to-kickoff <= 0."""
    ttk = minutes_to_kickoff(commence_time, now)
    if ttk is None or ttk <= 0:
        return None
    for cp in SOCCER_SCAN_CHECKPOINTS:
        if abs(ttk - cp) <= SOCCER_CHECKPOINT_TOL_M:
            return cp
    return None


def soccer_checkpoint_pending(home: str, away: str, commence_time,
                              now: Optional[datetime] = None,
                              cycle_id: Optional[str] = None) -> bool:
    """True if this game sits in a checkpoint band that hasn't fired yet (or
    fired in THIS cycle). Used both by the free /events short-circuit — so a
    paid odds call is only spent when something is genuinely due — and by the
    per-event gate."""
    cp = soccer_due_checkpoint(commence_time, now)
    if cp is None:
        return False
    prev = _soccer_fired.get((_soccer_game_id(home, away, commence_time), cp))
    return prev is None or prev == cycle_id


def _prune_soccer_fired(now: Optional[datetime] = None) -> None:
    """Drop fired-checkpoint records for matches well past kickoff."""
    now = now or datetime.now(timezone.utc)
    for key in [k for k in _soccer_fired
                if (minutes_to_kickoff(k[0].split("|")[0], now) or -9999) < -180]:
        _soccer_fired.pop(key, None)
SOCCER_MIN_KALSHI_PRICE = 0.30   # soccer-only price floor (vs the 0.15 global).
                          # Sub-30¢ longshot rungs are where a 2-3¢ book gap
                          # balloons into a huge % edge AND where the book is
                          # thinnest — they manufacture the inflated edges that
                          # crowd out the real mid-priced edge on the same game
                          # (correlation-collapse keeps one per game). Removing
                          # them is the surgical fix, vs capping MAX_EDGE (which
                          # would also throw away genuine large edges).


def fetch_soccer_odds(odds_key: str, include_corners: bool = False) -> Tuple[List[dict], str]:
    """Fetch Pinnacle h2h (3-way) + totals for a soccer league in one call
    (2 credits). Returns (games, remaining) where each game is:
        {"id", "home", "away", "commence_time",
         "ml": {team_name: shin_fair_prob},   # home & away (draw is separate)
         "draw": shin_fair_prob,
         "total": {"line": L, "over_prob": p} or None,
         "corners": {line: {"over_prob": p, "under_prob": p}, ...} or {}}
    ml/draw are the 3-way Shin de-vigged probabilities (sum to 1). corners is
    left empty here -- see fetch_soccer_corners() below. The Odds API's bulk
    list endpoint used here rejects alternate_totals_corners outright ("Markets
    not supported by this endpoint") even though the same market works fine
    on the per-event endpoint -- alternate-line markets are event-only. Every
    La Liga/EPL scan 500'd on this until fixed 2026-08-25 (caught live, ~30min
    before a real kickoff): the whole function threw and returned nothing, so
    moneyline/total/BTTS were ALSO silently broken, not just corners.
    include_corners is now unused here (kept so callers don't need updating)
    -- corners is fetched lazily per-game in scan_soccer() instead, only for
    whichever game is actually at a checkpoint, which is both correct against
    the endpoint restriction and cheaper (1 credit for the one game being
    priced, not the whole league's slate)."""
    r = requests.get(f"{ODDS_BASE}/sports/{odds_key}/odds", params={
        "apiKey":     ODDS_API_KEY,
        "bookmakers": "pinnacle",
        "markets":    "h2h,totals",
        "oddsFormat": "american",
    }, timeout=15)
    r.raise_for_status()
    remaining = r.headers.get("x-requests-remaining", "?")
    games: List[dict] = []
    for g in r.json():
        home, away = g.get("home_team", ""), g.get("away_team", "")
        if not home or not away:
            continue
        entry: dict = {"id": g.get("id"), "home": home, "away": away,
                       "commence_time": g.get("commence_time"),
                       "ml": {}, "draw": None, "total": None, "corners": {}}
        for bm in g.get("bookmakers", []):
            if bm.get("key") != "pinnacle":
                continue
            for mk in bm.get("markets", []):
                outs = {o["name"]: o["price"] for o in mk.get("outcomes", []) if o.get("price") is not None}
                if mk.get("key") == "h2h" and home in outs and away in outs and "Draw" in outs:
                    ph, pa, pd = shin_devig_multi([american_to_implied(outs[home]),
                                                   american_to_implied(outs[away]),
                                                   american_to_implied(outs["Draw"])])
                    entry["ml"] = {home: ph, away: pa}
                    entry["draw"] = pd
                elif mk.get("key") == "totals":
                    over  = next((o for o in mk.get("outcomes", []) if o.get("name") == "Over"), None)
                    under = next((o for o in mk.get("outcomes", []) if o.get("name") == "Under"), None)
                    if over and under and over.get("point") is not None:
                        io = american_to_implied(over["price"]); iu = american_to_implied(under["price"])
                        if io + iu > 0:
                            entry["total"] = {"line": float(over["point"]), "over_prob": io / (io + iu)}
        if entry["ml"] and entry["draw"] is not None:
            games.append(entry)
    return games, remaining


def _parse_corners_outcomes(outcomes: List[dict]) -> Dict[float, Dict[str, float]]:
    """Shared by fetch_soccer_corners() below: alternate_totals_corners
    outcomes -> {line: {"over_prob": p, "under_prob": p}}."""
    by_line: Dict[float, Dict[str, float]] = {}
    for o in outcomes:
        pt = o.get("point")
        if pt is None or o.get("name") not in ("Over", "Under"):
            continue
        by_line.setdefault(float(pt), {})[o["name"].lower()] = o["price"]
    corners: Dict[float, Dict[str, float]] = {}
    for line, sides in by_line.items():
        if "over" not in sides or "under" not in sides:
            continue
        io = american_to_implied(sides["over"]); iu = american_to_implied(sides["under"])
        if io + iu > 0:
            corners[line] = {"over_prob": io / (io + iu), "under_prob": iu / (io + iu)}
    return corners


def fetch_soccer_corners(odds_key: str, event_id: str) -> Dict[float, Dict[str, float]]:
    """Fetch Pinnacle's alternate_totals_corners for ONE event (1 credit).
    alternate-line markets are only available on the per-event odds endpoint,
    not the bulk list fetch_soccer_odds() uses (see its docstring) -- so this
    is called lazily, once per game actually at a checkpoint in scan_soccer(),
    not for a league's whole slate. Returns {} on any failure (no corners
    edges that cycle; never raises, mirroring fetch_soccer_odds' callers'
    fail-open expectations elsewhere in scan_soccer).
    NOTE: total goals does NOT need an equivalent alternate_totals fetch --
    fit_poisson_lambda already handles Pinnacle's quarter-goal lines correctly
    (see _asian_over_components), so the existing Poisson fit off the bulk-
    fetched single line is both cheaper and has broader rung coverage than an
    exact-match alternative would. Don't re-add one without new evidence."""
    try:
        r = requests.get(f"{ODDS_BASE}/sports/{odds_key}/events/{event_id}/odds", params={
            "apiKey":     ODDS_API_KEY,
            "bookmakers": "pinnacle",
            "markets":    "alternate_totals_corners",
            "oddsFormat": "american",
        }, timeout=15)
        r.raise_for_status()
        for bm in r.json().get("bookmakers", []):
            if bm.get("key") != "pinnacle":
                continue
            for mk in bm.get("markets", []):
                if mk.get("key") == "alternate_totals_corners":
                    return _parse_corners_outcomes(mk.get("outcomes", []))
    except Exception as exc:
        print(f"  ERROR — corners fetch [{odds_key}/{event_id}]: {exc}")
    return {}


def minutes_to_kickoff(commence_time, now: Optional[datetime] = None) -> Optional[float]:
    """Minutes until kickoff from an ISO commence_time (negative once started)."""
    if not commence_time:
        return None
    try:
        dt = datetime.fromisoformat(str(commence_time).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return (dt - (now or datetime.now(timezone.utc))).total_seconds() / 60.0


def soccer_has_upcoming_game(odds_key: str, cycle_id: Optional[str] = None) -> bool:
    """Zero-game short-circuit, checkpoint-aware. Uses the FREE Odds-API /events
    endpoint (0 credits) and returns True only if some game has a checkpoint that
    is BOTH in band and not yet fired — so the paid odds call is spent once per
    checkpoint per game, not on every cycle the band happens to span. Fails OPEN
    on a transient error so a blip never blacks out a live slate."""
    try:
        events = fetch_odds_events_list(odds_key)
    except Exception:
        return True
    now = datetime.now(timezone.utc)
    return any(
        soccer_checkpoint_pending(e.get("home_team", ""), e.get("away_team", ""),
                                  e.get("commence_time"), now, cycle_id)
        for e in events
    )


# ── Generalized soccer matching ──────────────────────────────────────────────
_MONTH3 = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
           "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}

def _soccer_norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _ascii_fold(s or "").lower())

def _soccer_ticker_date(ticker: str):
    """date object from the KX…-26JUL25… token, or None."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", ticker or "")
    if not m or m.group(2) not in _MONTH3:
        return None
    from datetime import date as _date
    return _date(2000 + int(m.group(1)), _MONTH3[m.group(2)], int(m.group(3)))

def _soccer_name_match(kdisp: str, pinname: str) -> bool:
    """True if a Kalshi display name confidently refers to a Pinnacle team.
    Substring either way, or every significant (len>2) Kalshi token present in
    the Pinnacle name. Deliberately conservative — ghost matches are prevented
    at the game level (both teams must match a unique game), so this only needs
    to avoid matching genuinely-different clubs."""
    a, b = _soccer_norm(kdisp), _soccer_norm(pinname)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    ta = [t for t in re.findall(r"[a-z]+", kdisp.lower()) if len(t) > 2]
    tb = set(re.findall(r"[a-z]+", pinname.lower()))
    return bool(ta) and all(t in tb for t in ta)

def _soccer_title_teams(evt: dict) -> Optional[Tuple[str, str]]:
    """Parse the two team display names from a KX soccer event title, uniformly
    across market types: 'Riestra vs Boca Juniors' (GAME, may end ' Winner?'),
    '… : Total Goals', '… : BTTS', '… : Regulation Time BTTS'. Strip a trailing
    ' Winner?' then everything from the ':' suffix on the away side."""
    t = re.sub(r"\s*Winner\??\s*$", "", evt.get("title", "") or "", flags=re.I)
    parts = re.split(r"\s+vs\.?\s+", t, maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return None
    a = parts[0].strip()
    b = re.sub(r":.*$", "", parts[1]).strip()   # drop ': Total Goals' / ': BTTS' / etc.
    return (a, b) if a and b else None

def _soccer_safe_match(kteams: Tuple[str, str], kdate, games: List[dict]) -> Optional[dict]:
    """Match a Kalshi game (two display names + ticker date) to a Pinnacle game.
    SAFE BY CONSTRUCTION: requires BOTH Kalshi teams to name-match, to DIFFERENT
    Pinnacle teams, within ±1 day (absorbs the UTC-vs-local date offset on late
    kickoffs), and returns a match ONLY if it is UNIQUE. Any ambiguity → None
    (no bet). Verified against live Argentina/Brazil slates: 100% precision,
    correctly disambiguating same-city clubs (two Estudiantes, Rosario Central
    vs Central Cordoba, etc.). Games Pinnacle hasn't priced yet return None and
    are simply skipped — there's no line to devig against anyway."""
    if kdate is None:
        return None
    cands = []
    for g in games:
        cd = g.get("commence_time")
        try:
            pdt = datetime.fromisoformat(cd.replace("Z", "+00:00")).date() if cd else None
        except (ValueError, AttributeError):
            pdt = None
        if pdt is None or abs((pdt - kdate).days) > 1:
            continue
        m0 = [n for n in (g["home"], g["away"]) if _soccer_name_match(kteams[0], n)]
        m1 = [n for n in (g["home"], g["away"]) if _soccer_name_match(kteams[1], n)]
        if m0 and m1 and set(m0) != set(m1):
            cands.append(g)
    return cands[0] if len(cands) == 1 else None

def _mls_teams_from_event(evt: dict) -> Optional[Tuple[str, str]]:
    """(home_code, away_code) for a KXMLS event from its non-TIE market ticker
    suffixes (each market ticker ends in its own unambiguous team code)."""
    codes = []
    for m in (evt.get("markets") or []):
        suffix = m.get("ticker", "").split("-")[-1]
        if suffix and suffix != "TIE" and suffix in MLS_TEAMS:
            codes.append(suffix)
    seen: set = set()
    codes = [c for c in codes if not (c in seen or seen.add(c))]
    return (codes[0], codes[1]) if len(codes) == 2 else None


def _soccer_price_market(mkt: dict, fair: float, mkt_type: str, title: str,
                         matchup: str, commence_time, pin_line, threshold,
                         now_utc: datetime) -> Optional[dict]:
    """Shared YES/NO edge builder for all soccer — identical EV math to
    scan_sport (fee then haircut), single Pinnacle anchor. The NO side is where
    double chance lives (NO team = the other team or draw)."""
    prices = kalshi_prices(mkt)
    if prices is None:
        return None
    yes_bid, yes_ask = prices
    # Path-B instrumentation: record the sharp fair vs the Kalshi book for EVERY
    # priced market at this checkpoint — before any floor/threshold filter, so
    # the time series is complete (movement analysis needs the losers too).
    _log_soccer_line(fair, yes_bid, yes_ask, commence_time, mkt_type,
                     mkt.get("ticker", ""), title, now_utc)
    yes_raw = fair - yes_ask
    no_raw  = (1 - fair) - (1 - yes_bid)
    yes_adj = (yes_raw - KALSHI_FEE_RATE * fair       * (1 - yes_ask)) * (1 - EV_HAIRCUT)
    no_adj  = (no_raw  - KALSHI_FEE_RATE * (1 - fair) * yes_bid)       * (1 - EV_HAIRCUT)
    best_adj = max(yes_adj, no_adj)
    if best_adj < EDGE_THRESHOLD or best_adj > MAX_EDGE:
        return None
    if yes_adj >= no_adj:
        side, k_side, f_side, raw_edge, adj = "YES", yes_ask, fair, yes_raw, yes_adj
    else:
        side, k_side, f_side, raw_edge, adj = "NO", 1 - yes_bid, 1 - fair, no_raw, no_adj
    if k_side < SOCCER_MIN_KALSHI_PRICE:   # soccer 30¢ floor (see constant)
        return None
    books_detail = {"pinnacle": round(fair, 4)}
    cons_yes, cons_no = round(fair, 4), round(1 - fair, 4)
    return {
        "ticker": mkt.get("ticker", ""), "title": title, "kalshi_line": threshold,
        "matchup": matchup, "side": side, "kalshi": round(k_side, 4), "fair": round(f_side, 4),
        "raw_edge": round(raw_edge, 4), "edge": round(adj, 4), "confidence": 1.0,
        "mkt_type": mkt_type, "pin_line": pin_line, "fair_source": "exact",
        "books_used": ["pinnacle"], "books_detail": books_detail,
        "per_book_novig": _build_per_book_novig(books_detail, side),
        "consensus_yes": cons_yes, "consensus_no": cons_no,
        "consensus_yes_american": prob_to_american(cons_yes),
        "consensus_no_american": prob_to_american(cons_no),
        "consensus_prob": cons_yes, "is_valid_consensus": True,
        "consensus_reason": "Pinnacle (sole sharp anchor)",
        "kalshi_price_ts": now_utc.isoformat(), "commence_time": commence_time,
    }


def _soccer_event_live_or_expired(evt: dict, now_utc: datetime) -> bool:
    """True if the game has started / the event expired (skip it)."""
    mkts = evt.get("markets") or []
    exp_str = (mkts[0].get("expected_expiration_time") or mkts[0].get("close_time")) if mkts else ""
    game_dt = _parse_ticker_game_time(evt.get("event_ticker", ""))
    if game_dt is None and exp_str:
        try:
            from datetime import timedelta as _tde
            game_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00")) - _tde(hours=2.5)
        except (ValueError, AttributeError):
            game_dt = None
    return game_dt is not None and now_utc >= game_dt


# Soccer moneyline edges retired 2026-08-19 (user call) — every league checked
# so far (MLS, Argentina, Brazil A/B, Liga MX, Sudamericana, Chile, and a live
# EPL sample) came back efficient on moneyline specifically, and La Liga/EPL
# carry MORE market-making attention than the smaller leagues already ruled
# out, not less. h2h is still fetched (fetch_soccer_odds) because BTTS's
# bivariate-Poisson fit needs it as an input — this only stops moneyline from
# producing its own edges, not from being fetched.
SOCCER_SCAN_MONEYLINE = False

# Config-driven soccer leagues. `match`: 'map' = hardcoded code→Pinnacle-name
# map (MLS only — its Kalshi display names are odd abbreviations like
# "Los Angeles G" that name-matching can't resolve). 'name' = the safe runtime
# name-matcher (works wherever Kalshi uses full club names — Argentina, Brazil).
# All launch SHADOW-first (KX* prefixes in SHADOW_MARKETS on the UI side).
# `enabled`: per-league scan gate (defaults True if absent) — lets one league
# stay paused while another runs under the same SOCCER_SCANNING_ENABLED master
# switch. MLS through Chile Primera paused 2026-07-27 (efficient market, no
# proven static edge); La Liga/EPL added 2026-08-19 with a genuinely new market
# (corners) neither had been checked on before.
SOCCER_LEAGUES: List[dict] = [
    {"label": "MLS", "prefix": "mls", "match": "map", "team_map": MLS_TEAMS, "enabled": False,
     "game_series": "KXMLSGAME", "total_series": "KXMLSTOTAL", "btts_series": "KXMLSBTTS",
     "odds_key": "soccer_usa_mls", "espn": "usa.1"},
    {"label": "Argentina Primera", "prefix": "arg", "match": "name", "enabled": False,
     "game_series": "KXARGPREMDIVGAME", "total_series": "KXARGPREMDIVTOTAL", "btts_series": "KXARGPREMDIVBTTS",
     "odds_key": "soccer_argentina_primera_division", "espn": "arg.1"},
    {"label": "Brazil Serie A", "prefix": "bra", "match": "name", "enabled": False,
     "game_series": "KXBRASILEIROGAME", "total_series": "KXBRASILEIROTOTAL", "btts_series": "KXBRASILEIROBTTS",
     "odds_key": "soccer_brazil_campeonato", "espn": "bra.1"},
    {"label": "Liga MX", "prefix": "lmx", "match": "name", "enabled": False,
     "game_series": "KXLIGAMXGAME", "total_series": "KXLIGAMXTOTAL", "btts_series": "KXLIGAMXBTTS",
     "odds_key": "soccer_mexico_ligamx", "espn": "mex.1"},
    {"label": "Brazil Serie B", "prefix": "brb", "match": "name", "enabled": False,
     "game_series": "KXBRASILEIROBGAME", "total_series": "KXBRASILEIROBTOTAL", "btts_series": "KXBRASILEIROBBTTS",
     "odds_key": "soccer_brazil_serie_b", "espn": "bra.2"},
    {"label": "Copa Sudamericana", "prefix": "sud", "match": "name", "enabled": False,
     "game_series": "KXCONMEBOLSUDGAME", "total_series": "KXCONMEBOLSUDTOTAL", "btts_series": "KXCONMEBOLSUDBTTS",
     "odds_key": "soccer_conmebol_copa_sudamericana", "espn": "conmebol.sudamericana"},
    {"label": "Chile Primera", "prefix": "chl", "match": "name", "enabled": False,
     "game_series": "KXCHLLDPGAME", "total_series": "KXCHLLDPTOTAL", "btts_series": "KXCHLLDPBTTS",
     "odds_key": "soccer_chile_campeonato", "espn": "chi.1"},
    {"label": "La Liga", "prefix": "lal", "match": "name", "enabled": True,
     "game_series": "KXLALIGAGAME", "total_series": "KXLALIGATOTAL", "btts_series": "KXLALIGABTTS",
     "corners_series": "KXLALIGACORNERS", "odds_key": "soccer_spain_la_liga", "espn": "esp.1"},
    {"label": "EPL", "prefix": "epl", "match": "name", "enabled": True,
     "game_series": "KXEPLGAME", "total_series": "KXEPLTOTAL", "btts_series": "KXEPLBTTS",
     "corners_series": "KXEPLCORNERS", "odds_key": "soccer_epl", "espn": "eng.1"},
]


def scan_soccer(cfg: dict, games: Optional[List[dict]] = None) -> Tuple[List[dict], str]:
    """Generalized soccer scanner (moneyline 3-way + total goals) for one league
    config. Zero-game short-circuit first (free /events), then one paid Pinnacle
    fetch feeds both markets. Same edge-dict format as scan_sport. Double chance
    is the NO side of team/tie markets (priced automatically by the 3-way fair)."""
    label, prefix = cfg["label"], cfg["prefix"]
    ml_type, tot_type = f"{prefix}_moneyline", f"{prefix}_total"
    remaining = "?"
    # One id per scan invocation: a checkpoint fired by THIS cycle stays visible
    # to every market loop below, while one fired by an earlier cycle blocks.
    cycle_id = f"{label}-{datetime.now(timezone.utc).timestamp()}"
    _prune_soccer_fired()
    _fired_before = dict(_soccer_fired)   # persist only if this cycle changes it

    if games is None:
        if not soccer_has_upcoming_game(cfg["odds_key"], cycle_id):
            print(f"  {label}: no checkpoint due — skip (0 credits)")
            return [], remaining
        try:
            games, remaining = fetch_soccer_odds(cfg["odds_key"], include_corners=bool(cfg.get("corners_series")))
        except Exception as exc:
            print(f"  ERROR — {label} book odds: {exc}")
            return [], remaining

    print(f"\n{'═'*70}\n  {label} — Moneyline (3-way) & Total Goals  —  "
          f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'═'*70}")
    print(f"  Pinnacle {label} games: {len(games)}")

    is_map = cfg["match"] == "map"
    tmap = cfg.get("team_map") or {}
    index = {frozenset({g["home"], g["away"]}): g for g in games} if is_map else {}
    now_utc = datetime.now(timezone.utc)
    edges: List[dict] = []

    def _locate_game(evt: dict) -> Optional[dict]:
        if is_map:
            codes = _mls_teams_from_event(evt)
            if not codes:
                # Total / BTTS events carry no per-team market suffix — parse the
                # team segment from the event ticker itself (series-agnostic). The
                # event ticker ENDS at the segment (e.g. KXMLSTOTAL-26JUL25SJLAG),
                # so the segment runs to end-of-string, not to a trailing dash.
                m = re.search(r"-\d{2}[A-Z]{3}\d{2}([A-Z]+)", evt.get("event_ticker", "").upper())
                if not m:
                    return None
                seg, found = m.group(1), None
                for n in (4, 3, 2):
                    a, h = seg[:n], seg[n:]
                    if a in tmap and h in tmap:
                        found = (a, h); break
                if not found:
                    return None
                codes = found
            hp, ap = tmap.get(codes[0], {}).get("pin"), tmap.get(codes[1], {}).get("pin")
            return index.get(frozenset({hp, ap})) if hp and ap else None
        # name strategy — teams from the event title, safe unique match
        tt = _soccer_title_teams(evt)
        if not tt:
            return None
        return _soccer_safe_match(tt, _soccer_ticker_date(evt.get("event_ticker", "")), games)

    def find_game(evt: dict) -> Optional[dict]:
        g = _locate_game(evt)
        # Pre-kickoff scan windows only (12h / 6h / 1h ± tolerance). This both
        # drops games that haven't reached the first checkpoint (no polling days
        # out) and — critically — drops them the instant kickoff passes, so an
        # in-play market is never priced off a pregame line. Gated on the
        # accurate Pinnacle commence_time (soccer tickers carry no start time).
        if g is None:
            return None
        # Lineup-anchored checkpoint gate. Fires each checkpoint at most once per
        # match (the band spans more than one cycle by design), and returns None
        # once kickoff passes or outside every band — so an in-play market is
        # never reachable from the scan pool at all.
        ct = g.get("commence_time")
        cp = soccer_due_checkpoint(ct, now_utc)
        if cp is None:
            return None
        key = (_soccer_game_id(g["home"], g["away"], ct), cp)
        prev = _soccer_fired.get(key)
        if prev is not None and prev != cycle_id:
            return None                      # this checkpoint already fired
        _soccer_fired[key] = cycle_id
        return g

    def outcome_fair(mkt: dict, game: dict):
        """(fair_prob, title) for a moneyline market, or None."""
        suffix = mkt.get("ticker", "").split("-")[-1]
        if suffix == "TIE":
            return (game["draw"], "Draw (match ends level)")
        if is_map:
            name = tmap.get(suffix, {}).get("pin")
            if name and name in game["ml"]:
                return (game["ml"][name], f"{name} to win")
            return None
        disp = mkt.get("yes_sub_title", "")
        for name in (game["home"], game["away"]):
            if _soccer_name_match(disp, name):
                return (game["ml"][name], f"{name} to win")
        return None

    # ── Moneyline (retired — see SOCCER_SCAN_MONEYLINE) ──────────────────────
    if SOCCER_SCAN_MONEYLINE:
        try:
            ml_events = fetch_kalshi_events(cfg["game_series"])
        except Exception as e:
            print(f"  ERROR — Kalshi {cfg['game_series']}: {e}")
            ml_events = []
        for evt in ml_events:
            if _soccer_event_live_or_expired(evt, now_utc):
                continue
            game = find_game(evt)
            if not game:
                continue
            matchup = f"{game['away']} @ {game['home']}"
            for mkt in (evt.get("markets") or []):
                of = outcome_fair(mkt, game)
                if not of or of[0] is None:
                    continue
                e = _soccer_price_market(mkt, of[0], ml_type, of[1], matchup,
                                         game.get("commence_time"), None, None, now_utc)
                if e:
                    edges.append(e)

    # ── Total goals (Poisson off Pinnacle's line) ────────────────────────────
    # fit_poisson_lambda already handles Pinnacle's quarter-goal lines
    # correctly (see _asian_over_components: a stake-weighted decomposition
    # into the two adjacent clean legs, e.g. 2.25 = ½·over2.0 + ½·over2.5) --
    # a spurious +5pp "edge" on 2026-08-25 turned out to be a bug in a
    # one-off verification script that skipped that decomposition, not in
    # this fit. Briefly replaced this block with an alternate_totals exact-
    # match (mirroring corners) on that false premise; reverted since the
    # original was already correct and cheaper (0 extra credits vs +1/game/
    # checkpoint for a per-event alternate_totals fetch) with broader rung
    # coverage (extrapolates within MLS_MAX_TOTAL_RUNGS vs only Pinnacle's
    # exact posted alternate lines).
    try:
        tot_events = fetch_kalshi_events(cfg["total_series"])
    except Exception as e:
        print(f"  ERROR — Kalshi {cfg['total_series']}: {e}")
        tot_events = []
    for evt in tot_events:
        if _soccer_event_live_or_expired(evt, now_utc):
            continue
        game = find_game(evt)
        if not game or not game.get("total"):
            continue
        lam = fit_poisson_lambda(game["total"]["line"], game["total"]["over_prob"])
        if lam is None:
            continue
        matchup = f"{game['away']} @ {game['home']}"
        for mkt in (evt.get("markets") or []):
            m = re.search(r"([0-9]+\.5)", mkt.get("yes_sub_title", "") or mkt.get("title", ""))
            if not m:
                continue
            line = float(m.group(1))
            if abs(line - game["total"]["line"]) > MLS_MAX_TOTAL_RUNGS:
                continue
            e = _soccer_price_market(mkt, poisson_over_prob(line, lam), tot_type,
                                     f"Over {line} goals", matchup,
                                     game.get("commence_time"), game["total"]["line"],
                                     line, now_utc)
            if e:
                edges.append(e)

    # ── BTTS (both teams to score) — priced from the bivariate-Poisson model ──
    # Derived from the h2h+totals we ALREADY fetched (no extra credits): fit
    # (λ_H, λ_A) from the Shin moneyline split + total, then P(both score). This
    # is the split-dependent market the single-λ total model can't produce.
    btts_type = f"{prefix}_btts"
    if cfg.get("btts_series"):
        try:
            btts_events = fetch_kalshi_events(cfg["btts_series"])
        except Exception as e:
            print(f"  ERROR — Kalshi {cfg['btts_series']}: {e}")
            btts_events = []
        for evt in btts_events:
            if _soccer_event_live_or_expired(evt, now_utc):
                continue
            game = find_game(evt)
            if not game or not game.get("total"):
                continue
            fit = fit_bivariate_poisson(game["ml"].get(game["home"]), game["draw"],
                                        game["ml"].get(game["away"]),
                                        game["total"]["line"], game["total"]["over_prob"])
            if not fit:
                continue
            btts_yes = bivariate_market_probs(*fit)["btts_yes"]
            matchup = f"{game['away']} @ {game['home']}"
            for mkt in (evt.get("markets") or []):
                if mkt.get("ticker", "").split("-")[-1] != "BTTS":
                    continue
                e = _soccer_price_market(mkt, btts_yes, btts_type, "Both teams to score",
                                         matchup, game.get("commence_time"), None, None, now_utc)
                if e:
                    # Persist the per-team rates so an in-play BTTS can be
                    # re-priced later (P(team scores again) needs λ_H/λ_A, which
                    # can't be recovered from the single stored BTTS fair).
                    e["lambda_home"], e["lambda_away"] = round(fit[0], 4), round(fit[1], 4)
                    edges.append(e)

    # ── Corners (direct match — Pinnacle's alternate_totals_corners posts a
    # real quote at each line, so this is priced like TB/Outs' exact-line
    # match, not fitted to a distribution). Only run for leagues with a
    # corners_series configured. Fetched lazily per-game below via
    # fetch_soccer_corners() — 1 credit only for whichever game is actually
    # at a checkpoint this cycle, not the whole league's slate (the bulk
    # endpoint doesn't support this market at all — see fetch_soccer_odds()).
    #
    # Kalshi's corners floor_strike is "at least N" (verified against the live
    # market's own rules_primary text: floor_strike=9 resolves YES on "9+"
    # corners, i.e. corners >= 9) -- that's Pinnacle's Over (N-0.5) line, NOT
    # Over N or Over (N+0.5). This is the OPPOSITE offset from MLB player props
    # (floor_strike=k there means strictly-greater, k+0.5) -- different Kalshi
    # product line, different convention, don't assume they match. Reading
    # floor_strike directly (not regexing "N+ corners" out of the title, which
    # has no ".5" in it at all -- that was the first version's bug).
    corners_type = f"{prefix}_corners"
    if cfg.get("corners_series"):
        try:
            corners_events = fetch_kalshi_events(cfg["corners_series"])
        except Exception as e:
            print(f"  ERROR — Kalshi {cfg['corners_series']}: {e}")
            corners_events = []
        for evt in corners_events:
            if _soccer_event_live_or_expired(evt, now_utc):
                continue
            game = find_game(evt)
            if not game or not game.get("id"):
                continue
            # Fetched lazily here, once per game actually at a checkpoint (not
            # for the whole league's slate) -- see fetch_soccer_corners().
            corners = fetch_soccer_corners(cfg["odds_key"], game["id"])
            if not corners:
                continue
            matchup = f"{game['away']} @ {game['home']}"
            for mkt in (evt.get("markets") or []):
                floor_n = mkt.get("floor_strike")
                if floor_n is None:
                    continue
                line = float(floor_n) - 0.5   # Kalshi "N+" -> Pinnacle "Over N-0.5"
                cl = corners.get(line)
                if not cl:
                    continue   # Pinnacle didn't post this exact line — no fair value to use
                e = _soccer_price_market(mkt, cl["over_prob"], corners_type,
                                         f"{int(floor_n)}+ corners", matchup,
                                         game.get("commence_time"), line, line, now_utc)
                if e:
                    edges.append(e)

    # Correlation control — one best edge per (game, market group). The 3 ML
    # outcomes are mutually exclusive and adjacent rungs correlate, so each group
    # (moneyline / total / btts / corners) keeps only its single best edge per game.
    edges.sort(key=lambda x: x["edge"], reverse=True)
    best: Dict[Tuple[str, str], dict] = {}
    for e in edges:
        grp = "total" if e["mkt_type"].endswith("_total") else (
              "btts" if e["mkt_type"].endswith("_btts") else (
              "corners" if e["mkt_type"].endswith("_corners") else "moneyline"))
        best.setdefault((e["matchup"], grp), e)
    edges = sorted(best.values(), key=lambda x: x["edge"], reverse=True)
    if _soccer_fired != _fired_before:
        _save_soccer_fired()   # checkpoint(s) fired this cycle — survive restarts
    print(f"  {label} edges ≥{EDGE_THRESHOLD:.0%}: {len(edges)}")
    return edges, remaining


def scan_mls(mls_index: Optional[List[dict]] = None) -> Tuple[List[dict], str]:
    """Back-compat wrapper — MLS is SOCCER_LEAGUES[0]."""
    return scan_soccer(SOCCER_LEAGUES[0], games=mls_index)


# ── Tennis (ATP/WTA moneyline) ────────────────────────────────────────────────
# Structurally a binary win/loss market (no draw), so it reuses the existing
# 2-way de-vig (no_vig_prob) — no new probability model. The only genuinely
# tennis-specific pieces are: (1) player-name matching (tennis_names.py, a
# pair-first, side-verified fuzzy matcher that refuses to guess on ambiguity),
# and (2) the Odds-API sport keys are TOURNAMENT-SPECIFIC and rotate weekly
# (tennis_atp_washington_open, …), so we discover the active keys each scan via
# the FREE /sports catalog rather than hardcoding one. Launches SHADOW-first.
# Settlement (retirement/walkover) needs no special code: Kalshi settles those
# to a non-yes/no result (observed 'scalar' on DC withdrawals), which the
# existing _check_resolutions void path books as a VOID (no win/loss) — see
# requirement #4. Main tour only for phase 1 (Odds-API has no challenger/ITF
# keys); coverage drops off below tour level and the safe matcher skips anything
# Pinnacle doesn't price.
try:
    from tennis_names import (
        canonicalize as _tn_canon,
        resolve_match as _tn_resolve,
        extract_players_from_kalshi_event as _tn_extract,
    )
    _TENNIS_MATCHER_OK = True
except Exception as _tn_exc:                       # never let a missing module crash the scanner
    _TENNIS_MATCHER_OK = False
    print(f"  tennis matcher unavailable — tennis scanning disabled: {_tn_exc}")

TENNIS_LEAGUES: List[dict] = [
    {"label": "ATP", "prefix": "atp", "kalshi_match": "KXATPMATCH", "odds_prefix": "tennis_atp_"},
    {"label": "WTA", "prefix": "wta", "kalshi_match": "KXWTAMATCH", "odds_prefix": "tennis_wta_"},
]
TENNIS_LOOKAHEAD_H = 14   # only spend the paid odds call when a match commences
                          # within this window (tennis start times slip a lot, so
                          # a wide-ish pregame window rather than tight checkpoints).


def discover_tennis_odds_keys(odds_prefix: str) -> List[str]:
    """Active Odds-API tennis sport keys for a tour. They rotate weekly by
    tournament, so we DISCOVER them (never hardcode) — FREE /sports catalog call."""
    try:
        r = requests.get(f"{ODDS_BASE}/sports", params={"apiKey": ODDS_API_KEY}, timeout=15)
        r.raise_for_status()
        return [s["key"] for s in r.json()
                if s.get("key", "").startswith(odds_prefix) and s.get("active")]
    except Exception:
        return []


def tennis_has_upcoming_match(odds_prefix: str, within_h: int = TENNIS_LOOKAHEAD_H) -> bool:
    """Zero-cost short-circuit: any Pinnacle-tour match commencing within the
    window? Uses only FREE endpoints (/sports + /events). Fails OPEN on error."""
    keys = discover_tennis_odds_keys(odds_prefix)
    if not keys:
        return False
    from datetime import timedelta as _td
    now = datetime.now(timezone.utc)
    hi = now + _td(hours=within_h)
    for key in keys:
        try:
            for e in fetch_odds_events_list(key):
                ct = e.get("commence_time")
                if not ct:
                    continue
                try:
                    dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    continue
                if now <= dt <= hi:
                    return True
        except Exception:
            continue
    return False


def fetch_tennis_candidates(odds_keys: List[str]) -> Tuple[List[dict], str]:
    """Pinnacle h2h across the active tournament keys → resolve_match candidates:
    {"players": (a, b), "novig": {canonical_full: prob}, "commence_time"}.
    2-way proportional de-vig (no_vig_prob) — the same binary method as MLB/WNBA
    moneylines."""
    cands: List[dict] = []
    remaining = "?"
    for key in odds_keys:
        try:
            r = requests.get(f"{ODDS_BASE}/sports/{key}/odds", params={
                "apiKey": ODDS_API_KEY, "bookmakers": "pinnacle",
                "markets": "h2h", "oddsFormat": "american",
            }, timeout=15)
            r.raise_for_status()
            remaining = r.headers.get("x-requests-remaining", remaining)
            games = r.json()
        except Exception as exc:
            print(f"  ERROR — tennis odds {key}: {exc}")
            continue
        for g in games:
            for bm in g.get("bookmakers", []):
                if bm.get("key") != "pinnacle":
                    continue
                mk = next((m for m in bm.get("markets", []) if m.get("key") == "h2h"), None)
                if not mk:
                    continue
                outs = [o for o in mk.get("outcomes", []) if o.get("price") is not None]
                if len(outs) != 2:
                    continue
                pa, pb = no_vig_prob(outs[0]["price"], outs[1]["price"])
                cands.append({
                    "players": (outs[0]["name"], outs[1]["name"]),
                    "novig": {_tn_canon(outs[0]["name"]).ascii_full: pa,
                              _tn_canon(outs[1]["name"]).ascii_full: pb},
                    "commence_time": g.get("commence_time"),
                })
    return cands, remaining


def _tennis_price_market(mkt: dict, fair: float, mkt_type: str, title: str,
                         matchup: str, commence_time, now_utc: datetime) -> Optional[dict]:
    """Binary YES/NO edge builder — same EV math (fee then haircut) and same
    global thresholds/floor as every other market. NO on a player = the opponent
    wins (the two players' markets are mutually exclusive; collapsed to one bet
    per match by the caller)."""
    prices = kalshi_prices(mkt)
    if prices is None:
        return None
    yes_bid, yes_ask = prices
    yes_raw = fair - yes_ask
    no_raw  = (1 - fair) - (1 - yes_bid)
    yes_adj = (yes_raw - KALSHI_FEE_RATE * fair       * (1 - yes_ask)) * (1 - EV_HAIRCUT)
    no_adj  = (no_raw  - KALSHI_FEE_RATE * (1 - fair) * yes_bid)       * (1 - EV_HAIRCUT)
    best_adj = max(yes_adj, no_adj)
    if best_adj < EDGE_THRESHOLD or best_adj > MAX_EDGE:
        return None
    if yes_adj >= no_adj:
        side, k_side, f_side, raw_edge, adj = "YES", yes_ask, fair, yes_raw, yes_adj
    else:
        side, k_side, f_side, raw_edge, adj = "NO", 1 - yes_bid, 1 - fair, no_raw, no_adj
    if k_side < MIN_KALSHI_PRICE:
        return None
    books_detail = {"pinnacle": round(fair, 4)}
    cons_yes, cons_no = round(fair, 4), round(1 - fair, 4)
    return {
        "ticker": mkt.get("ticker", ""), "title": title, "kalshi_line": None,
        "matchup": matchup, "side": side, "kalshi": round(k_side, 4), "fair": round(f_side, 4),
        "raw_edge": round(raw_edge, 4), "edge": round(adj, 4), "confidence": 1.0,
        "mkt_type": mkt_type, "pin_line": None, "fair_source": "exact",
        "books_used": ["pinnacle"], "books_detail": books_detail,
        "per_book_novig": _build_per_book_novig(books_detail, side),
        "consensus_yes": cons_yes, "consensus_no": cons_no,
        "consensus_yes_american": prob_to_american(cons_yes),
        "consensus_no_american": prob_to_american(cons_no),
        "consensus_prob": cons_yes, "is_valid_consensus": True,
        "consensus_reason": "Pinnacle (sole sharp anchor)",
        "kalshi_price_ts": now_utc.isoformat(), "commence_time": commence_time,
    }


def scan_tennis(cfg: dict, candidates: Optional[List[dict]] = None) -> Tuple[List[dict], str]:
    """Scan one tennis tour's Kalshi match-winner markets (KXATPMATCH /
    KXWTAMATCH) against Pinnacle's 2-way de-vigged probabilities. Player matching
    via tennis_names.resolve_match (pair-first, side-verified, refuses ambiguity).
    Same edge-dict format as everything else. Shadow-first (UI side)."""
    label, prefix = cfg["label"], cfg["prefix"]
    ml_type = f"{prefix}_moneyline"
    remaining = "?"
    if not _TENNIS_MATCHER_OK:
        return [], remaining
    if candidates is None:
        if not tennis_has_upcoming_match(cfg["odds_prefix"]):
            print(f"  {label}: no match within {TENNIS_LOOKAHEAD_H}h — skip (0 credits)")
            return [], remaining
        candidates, remaining = fetch_tennis_candidates(discover_tennis_odds_keys(cfg["odds_prefix"]))

    print(f"\n{'═'*70}\n  {label} — Match Winner (moneyline)  —  "
          f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'═'*70}")
    print(f"  Pinnacle {label} matches: {len(candidates)}")
    now_utc = datetime.now(timezone.utc)
    edges: List[dict] = []

    try:
        events = fetch_kalshi_events(cfg["kalshi_match"])
    except Exception as e:
        print(f"  ERROR — Kalshi {cfg['kalshi_match']}: {e}")
        events = []

    for evt in events:
        try:
            pa_name, pb_name, yes_by_ticker = _tn_extract(evt)
        except ValueError:
            continue   # not a clean binary pair — skip loudly-safe
        # candidate window: same tournament week, ±1 day of the Kalshi ticker date
        kdate = _parse_ticker_date(evt.get("event_ticker", ""))
        cand_window = candidates
        if kdate:
            from datetime import date as _date
            try:
                kd = _date.fromisoformat(kdate)
                cand_window = [c for c in candidates
                               if c.get("commence_time")
                               and abs((datetime.fromisoformat(c["commence_time"].replace("Z", "+00:00")).date() - kd).days) <= 1]
            except (ValueError, AttributeError):
                cand_window = candidates
        if not cand_window:
            continue
        matchup = f"{pa_name} vs {pb_name}"
        for mkt in (evt.get("markets") or []):
            yes_player = yes_by_ticker.get(mkt.get("ticker", ""))
            if not yes_player:
                continue
            dec = _tn_resolve((pa_name, pb_name), yes_player, cand_window)
            if not dec.is_bettable or dec.yes_pinnacle_prob is None:
                continue
            # PREGAME ONLY: never price a match that has started (no reliable
            # in-play model, and Kalshi live prices ≠ pregame).
            ct = (dec.pinnacle_match or {}).get("commence_time")
            if ct:
                try:
                    if datetime.fromisoformat(ct.replace("Z", "+00:00")) <= now_utc:
                        continue
                except (ValueError, AttributeError):
                    pass
            e = _tennis_price_market(mkt, dec.yes_pinnacle_prob, ml_type,
                                     f"{yes_player} to win", matchup, ct, now_utc)
            if e:
                edges.append(e)

    # One bet per match: the two players' markets (and their NO sides) are the
    # same mutually-exclusive event, so keep only the single best edge per match.
    edges.sort(key=lambda x: x["edge"], reverse=True)
    best: dict = {}
    for e in edges:
        best.setdefault(e["ticker"].rsplit("-", 1)[0], e)   # event ticker w/o -PLAYER suffix
    edges = sorted(best.values(), key=lambda x: x["edge"], reverse=True)
    print(f"  {label} edges ≥{EDGE_THRESHOLD:.0%}: {len(edges)}")
    return edges, remaining


# ── Main ──────────────────────────────────────────────────────────────────────
def run_once() -> int:
    mlb_edges, _ = scan_sport(
        label         = "MLB — Run Line & Totals",
        spread_series = "KXMLBSPREAD",
        total_series  = "KXMLBTOTAL",
        odds_sport    = "baseball_mlb",
        abbr_map      = MLB_ABBR,
        spread_std    = MLB_SPREAD_STD,
        total_std     = MLB_TOTAL_STD,
    )
    nba_edges, _ = scan_sport(
        label         = "NBA — Spread & Totals",
        spread_series = "KXNBASPREAD",
        total_series  = "KXNBATOTAL",
        odds_sport    = "basketball_nba",
        abbr_map      = NBA_ABBR,
        spread_std    = NBA_SPREAD_STD,
        total_std     = NBA_TOTAL_STD,
    )
    total = len(mlb_edges) + len(nba_edges)
    print(f"\n  Total edges flagged (adj. ≥{EDGE_THRESHOLD*100:.0f}%): {total}")
    return total


def analyze_soccer_lines(path: str = None) -> None:
    """Phase-B read-out over the logged (Pinnacle-fair, Kalshi-book) series.
    For each market, walk its checkpoint observations in order and measure, per
    step, how far Pinnacle's fair MOVED and whether Kalshi's mid FOLLOWED. The
    signal we're hunting: steps where |ΔPinnacle| is large but |ΔKalshi-mid| is
    small (Kalshi lagging a sharp move) — and whether the resulting fair-vs-Kalshi
    gap is big enough to bet. Purely descriptive; run whenever data accrues."""
    import json as _json
    from collections import defaultdict
    path = path or SOCCER_LINES_FILE
    try:
        rows = [_json.loads(l) for l in open(path) if l.strip()]
    except FileNotFoundError:
        print(f"  no log yet at {path}"); return
    by_mkt = defaultdict(list)
    for r in rows:
        by_mkt[(r["ticker"])].append(r)
    n_steps = lag_events = 0
    pin_moves = []; kalshi_follow = []; lag_gaps = []
    for tk, obs in by_mkt.items():
        obs.sort(key=lambda x: x["ts"])
        for a, b in zip(obs, obs[1:]):
            dpin = b["fair"] - a["fair"]
            amid = (a["kbid"] + a["kask"]) / 2; bmid = (b["kbid"] + b["kask"]) / 2
            dk = bmid - amid
            n_steps += 1; pin_moves.append(abs(dpin)); kalshi_follow.append(abs(dk))
            if abs(dpin) >= 0.03:   # Pinnacle moved ≥3pp between checkpoints
                lag = abs(dpin) - abs(dk)          # unfollowed portion
                gap = abs(b["fair"] - bmid)        # resulting fair-vs-Kalshi gap
                if lag >= 0.02:
                    lag_events += 1; lag_gaps.append(gap)
    print(f"\n  Soccer line-lag read-out — {len(rows)} obs across {len(by_mkt)} markets, {n_steps} checkpoint steps")
    if n_steps:
        import statistics as _st
        print(f"    mean |ΔPinnacle| per step : {_st.mean(pin_moves)*100:.2f}pp")
        print(f"    mean |ΔKalshi mid| per step: {_st.mean(kalshi_follow)*100:.2f}pp")
        print(f"    sharp moves (≥3pp) where Kalshi lagged ≥2pp: {lag_events}")
        if lag_gaps:
            print(f"    → resulting fair-vs-Kalshi gap on those: mean {_st.mean(lag_gaps)*100:.1f}pp, "
                  f"max {max(lag_gaps)*100:.1f}pp   (this is the exploitable signal)")
        else:
            print(f"    → no lag events yet — either no sharp moves logged, or Kalshi tracks in step")


def main():
    parser = argparse.ArgumentParser(description="Kalshi EV scanner — MLB & NBA")
    parser.add_argument(
        "--loop", type=int, default=0, metavar="SECONDS",
        help="Re-run every N seconds (0 = run once)",
    )
    parser.add_argument(
        "--analyze-soccer-lines", action="store_true",
        help="Print the Path-B Pinnacle-vs-Kalshi line-lag read-out and exit",
    )
    args = parser.parse_args()

    if args.analyze_soccer_lines:
        analyze_soccer_lines()
        return

    print("╔══════════════════════════════════════════════════════════════════╗")
    print("║          Kalshi EV Scanner  —  MLB & NBA  (v2)                  ║")
    print("║  Sources : Pinnacle (70%) + DraftKings (20%) + FanDuel (10%)    ║")
    print(f"║  EV      : raw edge × {1-EV_HAIRCUT:.0%} haircut ≥ {EDGE_THRESHOLD*100:.0f}% to flag              ║")
    print(f"║  Output  : Top {TOP_BETS_PER_CYCLE} bets, max {MAX_BETS_PER_GROUP} per game group                      ║")
    print("║  Markets : KXMLBSPREAD, KXMLBTOTAL, KXNBASPREAD, KXNBATOTAL    ║")
    print("╚══════════════════════════════════════════════════════════════════╝")

    if args.loop <= 0:
        run_once()
    else:
        print(f"  Loop mode: every {args.loop}s  (Ctrl-C to stop)\n")
        try:
            while True:
                run_once()
                print(f"\n  Sleeping {args.loop}s…\n")
                time.sleep(args.loop)
        except KeyboardInterrupt:
            print("\n  Stopped.")


if __name__ == "__main__":
    main()
