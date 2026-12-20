#!/usr/bin/env python3
"""
Kalshi EV Scanner — Web UI
Run:  python3 kalshi_ev_ui.py
Open: http://localhost:8000
"""

import json
import os
import sys
import traceback
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import List, Optional

from dotenv import load_dotenv

# ── Railway-only guard ────────────────────────────────────────────────────────
# All scanning resources must go to Railway. Running locally double-bills
# Odds API credits from the same key and pollutes the paper portfolio.
# Set ALLOW_LOCAL_RUN=1 only for one-off debugging sessions.
if not os.environ.get("RAILWAY_ENVIRONMENT") and not os.environ.get("ALLOW_LOCAL_RUN"):
    print("=" * 60)
    print("  BLOCKED: This scanner is Railway-only.")
    print("  Running locally wastes Odds API credits.")
    print("  To override for debugging: ALLOW_LOCAL_RUN=1 python3 kalshi_ev_ui.py")
    print("=" * 60)
    sys.exit(1)

# ── Portable base directory — works on Mac and any Linux VPS ─────────────────
# On Railway a persistent volume is mounted at /data — use it for all data files
# so they survive service restarts/redeploys.  Falls back to script directory locally.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RAILWAY_DATA = "/data"
BASE_DIR  = _RAILWAY_DATA if os.path.isdir(_RAILWAY_DATA) and os.environ.get("RAILWAY_ENVIRONMENT") else _SCRIPT_DIR
DATA_DIR  = BASE_DIR   # data files (bets, history, keys) — persistent on Railway
print(f"  [startup] DATA_DIR={DATA_DIR}  RAILWAY_ENVIRONMENT={os.environ.get('RAILWAY_ENVIRONMENT','not set')}")
print(f"  [startup] /data exists={os.path.isdir(_RAILWAY_DATA)}")
load_dotenv(os.path.join(_SCRIPT_DIR, ".env"))   # .env lives next to the script always

# ── Import scanner logic ──────────────────────────────────────────────────────
sys.path.insert(0, BASE_DIR)
from kalshi_clv_mid import restate_bet as _restate_bet_mid, mid_clv as _mid_clv
from kalshi_ev_scanner import (
    scan_sport,
    scan_player_props,
    scan_wnba_player_props,
    scan_soccer,
    SOCCER_LEAGUES,
    scan_tennis,
    TENNIS_LEAGUES,
    MLS_TEAMS,
    total_market_resolved,
    poisson_live_over_prob,
    fit_poisson_lambda,
    minutes_to_kickoff,
    SOCCER_SCAN_CHECKPOINTS,
    SOCCER_CHECKPOINT_TOL_M,
    kalshi_get,
    EV_HAIRCUT, KALSHI_FEE_RATE,
    fetch_orderbook_snapshot,
    scan_nba_player_props,
    scan_nhl_player_props,
    fetch_game_scores,
    fetch_odds_index,
    validate_bet,
    MLB_SPREAD_STD, MLB_TOTAL_STD,
    NBA_SPREAD_STD, NBA_TOTAL_STD,
    WNBA_SPREAD_STD, WNBA_TOTAL_STD,
    NFL_SPREAD_STD, NFL_TOTAL_STD,
    NCAAF_SPREAD_STD, NCAAF_TOTAL_STD, NCAAF_ABBR,
    NFL_RETAIL_FALLBACK_BOOKS,
    MLB_ABBR, NBA_ABBR, WNBA_ABBR, NFL_ABBR, NHL_ABBR,
    NFL_PROP_SERIES, NFL_PLAYER_PROP_MARKETS,
    _parse_nfl_event,
    EDGE_THRESHOLD,
    _parse_ticker_start_time,
    _parse_ticker_date,
    LAST_ODDS_USAGE,
)
import kalshi_freshness_watcher as _freshness
import kalshi_mma_watcher as _mma

PORT = int(os.environ.get("PORT", 8000))   # Railway injects PORT; falls back to 8000 locally
# ── Refresh cadence (credit budget) ──────────────────────────────────────────
# Two independent loops:
#   ODDS_REFRESH  : fetches Pinnacle/DK/FD lines  — costs 2 credits (MLB + NBA)
#   KALSHI_REFRESH: re-scans Kalshi prices only    — costs 0 credits (uses cache)
#
# Monthly credit math (20k budget):
#   Odds refresh : 2 credits × 48/day × 30 days  =  2,880
#   Props scan   : 10 games  ×  8/day × 30 days  =  2,400
#   Kalshi scans : 0 credits (cached odds)        =      0
#   ─────────────────────────────────────────────────────
#   Total                                         =  5,280  (74% under budget)
# Odds refresh is adaptive — faster during game hours, slow overnight.
# MLB games run roughly noon–midnight ET. Pinnacle lines move most in
# the 2–3 hrs before first pitch, so that window gets the tightest refresh.
# Credit budget: ~168 refreshes/day × 2 credits = ~336/day = ~10,080/month
#   • Pre-game peak  (11 AM–10 PM ET, 11h): every 4 min  → 165 refreshes
#   • Overnight      (10 PM–11 AM ET, 13h): every 20 min →  39 refreshes
#   Total: ~204/day × 2 = 408 credits/day = ~12,240/month (well under 20k)
def _et_offset_hours() -> int:
    """Return the current US Eastern offset from UTC as a positive integer.
    EDT (UTC-4): April 1 – October 31  (covers entire MLB/NBA season)
    EST (UTC-5): November 1 – March 31
    Uses the same rule as _parse_ticker_start_time so ET conversions are always consistent.
    """
    return 4 if 4 <= datetime.now(timezone.utc).month <= 10 else 5

def _et_hour() -> int:
    """Return the current hour in US Eastern Time (0–23)."""
    from datetime import timedelta as _td
    return (datetime.now(timezone.utc) - _td(hours=_et_offset_hours())).hour

def _pdt_hour() -> int:
    """Return the current hour in US Pacific Daylight Time (PDT = UTC-7).
    PDT is active April–October, covering the full MLB season.
    Used for all scheduling windows — keeps scanner aligned with West Coast game times.
    """
    from datetime import timedelta as _td
    return (datetime.now(timezone.utc) - _td(hours=7)).hour

def _all_games_commenced() -> bool:
    """Return True when all MLB games for the current slate have commenced.

    Uses Pinnacle's game count as a proxy: once all games go live Pinnacle
    drops them from the upcoming-odds feed, pushing _odds_game_count to 0.

    IMPORTANT: uses _last_odds_cache_success (not _last_odds_refresh) so
    this only activates after at least one confirmed successful Pinnacle fetch.
    Using _last_odds_refresh would false-trigger on boot if the first fetch
    fails or returns 0 games, locking the scanner into 15-min Sleep intervals.
    """
    with _odds_cache_lock:
        return _last_odds_cache_success > 0 and _odds_game_count == 0

# MLB master switch -- OFF 2026-10-20 (user call): World Series only, ~1-2
# games/day, no edge found there; ~14.3k credits/mo (MLB Totals) + Outs
# reallocated to NBA. Gates the Pinnacle totals refresh loop, the Outs props
# scan, and the MLB scan_sport call. Code, settled records and open-bet
# settlement/CLV capture (free, Kalshi-only) are untouched. Flip to True at
# spring training (late Feb) -- nothing else needs restoring.
MLB_SCANNING_ENABLED = False

def _odds_refresh_interval() -> int:
    """Return seconds until next Pinnacle odds refresh (PDT context-aware schedule).

    Credit costs (MLB only — spreads+totals, no alternates):
      MLB odds call: 2 credits/call (measured against the live Odds API 2026-07-10;
      prior comment claiming 4 credits was wrong — no alternate lines are requested,
      see fetch_book_odds() in kalshi_ev_scanner.py).

    Operating windows (PDT = UTC-7):
      Early Morning 06:00–09:00 PDT (3h): 90s  — overnight line gaps, Kalshi slow to reprice
      Discovery     09:00–13:00 PDT (4h):  3min — morning line-setting, lower cadence
      Peak Trading  13:00–22:00 PDT (9h): 2min — live game hours, line capture
      Sleep         22:00–06:00 PDT (8h): 15min — overnight, minimal market movement

    Peak slowed 75s -> 2min on 2026-07-10: CLV-by-window analysis showed Peak
    bets carry the HIGHEST true CLV of any window (1.39pp, t=2.84, n=44) so the
    window itself isn't low-value — but bet density was only 5.4 bets/window-hr
    vs Discovery's 14.0 despite Peak's odds cadence running 2.4x faster than
    Discovery's. That gap is redundant scanning, not edge capture; matching
    Discovery's cadence removes the redundancy without touching bet quality.

    Game-slate short-circuit: if all MLB games have commenced — or there are
    none scheduled at all today (rainout, All-Star break) — automatically
    drops to Sleep rates to conserve credits. Checked across the whole day,
    not just Peak Trading, so a fully dark day (e.g. the 2026-07-13..16
    All-Star break) doesn't keep polling at Early Morning/Discovery cadence
    for games that don't exist.

    Odds credit budget:
      Early Morning (40/hr ×  3h × 2):   240/day
      Discovery     (20/hr ×  4h × 2):   160/day
      Peak Trading  (30/hr ×  9h × 2):   540/day
      Sleep          (4/hr ×  8h × 2):    64/day
      Total odds: ~1,004/day  (less on any day the short-circuit fires early)
    """
    if not MLB_SCANNING_ENABLED:
        return 60 * 60       # Paused -- loop just idles; _run_odds_refresh no-ops
    h = _pdt_hour()
    if _all_games_commenced():
        return 15 * 60       # Slate over, or no games today at all — Sleep rate
    if 6  <= h <  9:
        return 90            # Early Morning: 90s — best window for overnight line gaps
    if 9  <= h < 13:
        return  3 * 60       # Discovery: 3min
    if 13 <= h < 22:
        return  2 * 60       # Peak Trading: 2min (was 75s — see docstring)
    return 15 * 60           # Sleep: 15min

# ── WNBA scheduling (added 2026-07-10) ───────────────────────────────────────
# WNBA runs a single evening window, not MLB's four-window day — the slate is
# small (6 games on a typical day, verified against live Kalshi/Odds API data)
# and concentrated in prime time. Observed tip-offs today: ~16:40-19:10 PDT;
# 15:00-22:00 PDT gives buffer on both ends.
#
# Sized to fit inside the ~13,700/month headroom freed by the Peak Trading
# slowdown (see _odds_refresh_interval() docstring), since WNBA has zero
# track record and shouldn't risk pushing the whole scanner over its 100k/mo
# Odds API budget. A first pass at 5min odds / 30min props left only a 1.1%
# total-budget margin (98,880/100,000) against the combined MLB+WNBA total —
# too thin given real day-to-day variance in game counts, so widened to
# 6min/40min for a real buffer (~2,000-4,000/month depending on slate size):
#   Odds  (2 credits/call,  6min): 7h × 10/hr × 2                =   140/day
#   Props (3 credits/market × ~6 games, 40min): 7h × 1.5/hr × 18  =   157/day
#   Total: ~297/day -> ~8,900/month (up to ~11,760/month on an 8-game slate)
WNBA_WINDOW_START_H = 15   # 3pm PDT
WNBA_WINDOW_END_H   = 22   # 10pm PDT

# ── NBA scheduling (props re-added 2026-10-02, user call) ────────────────────
# NBA removed entirely 2026-05/06-2026, but confirmed via git history to be a
# CREDIT-BUDGET decision ("Fade NBA entirely, reallocate credits to 1-min MLB
# peak scans" — was 4 of 8 credits per refresh), not a calibration finding —
# no accuracy problem on record, unlike Total Bases. Re-added PROPS ONLY
# (points/rebounds/assists/threes/PRA via NBA_PROP_SERIES); game lines
# deliberately left at the permanent nba=[] placeholder below (user call:
# props first). Shadow-first via SHADOW_MARKETS regardless of this flag,
# same bar every other market here had to clear before funding.
#
# Reuses WNBA's evening-window hours as a starting estimate (NBA tip-offs run
# a very similar 4-10pm PT range) — unverified for NBA specifically, retune
# once live data shows actual game-time distribution. No zero-game short-
# circuit yet (unlike WNBA/MLB): NBA plays most days of the season so the
# payoff is lower than WNBA's multi-day gaps; revisit if credit data says
# otherwise. Credit estimate (5 markets, ~10 games on a full slate, 30min
# cadence over the 7h window): ~700 credits/day -> ~21,000/month (was ~12,600
# at 3 markets) — above NFL props' ~14.7k, affordable only because MLB's
# post-season volume drops; drop any market that shows no Pinnacle coverage.
# UNVERIFIED — retune against the live credit readout (/api/scan ->
# credit_by_component) once a real week has run, same pattern as every prior
# sport addition.
# 2026-10-20 (opening night) retune: the 3pm-PDT placeholder start missed the
# noon-PDT BOS@DET tip entirely and gave the 4pm game only two scans. Start
# moved to 9am PDT (covers noon-ET weekend matinees), and the scan now only
# prices games tipping within NBA_PROPS_LOOKAHEAD_HOURS -- scan_nba_player_props
# was using scan_player_props' default 48h lookahead, so a full slate filled
# the 15-event cap with tomorrow's games too (cost is per event per market, so
# that roughly doubled spend vs the estimate above). Early-day scans now cost
# nothing until a game is inside the lookahead. Still UNVERIFIED against live
# credit_by_component -- recheck after the first full week.
NBA_PROPS_ENABLED        = True
NBA_WINDOW_START_H       = 9    # 9am PDT
NBA_WINDOW_END_H         = 22   # 10pm PDT -- last tips ~7:30pm PDT
NBA_PROPS_REFRESH_SECONDS = 20 * 60   # base cadence once a game is inside the lookahead
NBA_PROPS_NEAR_TIP_REFRESH_SECONDS = 10 * 60
NBA_PROPS_NEAR_TIP_MINUTES = 90
NBA_PROPS_LOOKAHEAD_HOURS = 6.0

# 2026-10-20: MLB scanning switched off (see MLB_SCANNING_ENABLED), freeing
# ~14k+ credits/mo, so NBA props cadence is now driven by REAL tip times
# (ESPN's free scoreboard) instead of a fixed clock: 10min inside 90min of the
# next tip -- where Kalshi lags Pinnacle on late injury/lineup news -- 20min
# while a game is inside the 6h lookahead, and no scan at all when nothing
# tips inside it (also skips the free Kalshi/Odds-events calls). UNVERIFIED:
# the near-tip bump is a prior, not a measured finding; recheck CLV by
# minutes-to-tip and credit_by_component after a couple of weeks.
_espn_tip_caches: dict = {}   # sport path -> {"ts": float, "tips": list|None}

def _espn_upcoming_tip_minutes(sport_path: str) -> Optional[list]:
    """Minutes until each not-yet-started game on ESPN's current scoreboard for
    `sport_path` (e.g. "basketball/nba", "hockey/nhl"), cached 10 min. None if
    ESPN is unreachable and nothing is cached."""
    cache = _espn_tip_caches.setdefault(sport_path, {"ts": 0.0, "tips": None})
    now = time.time()
    if cache["tips"] is not None and now - cache["ts"] < 600:
        tips = cache["tips"]
    else:
        try:
            import urllib.request as _ur
            from datetime import timedelta as _td
            # ESPN's DEFAULT scoreboard can still be showing yesterday's finished
            # slate in the morning (seen 2026-10-20 for NHL), which would read as
            # "no upcoming games" and silently disable scanning. Ask for explicit
            # Eastern dates (today + tomorrow) instead.
            et_now = datetime.now(timezone.utc) - _td(hours=_et_offset_hours())
            tips = []
            for dd in (et_now, et_now + _td(days=1)):
                with _ur.urlopen(f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/"
                                 f"scoreboard?dates={dd.strftime('%Y%m%d')}", timeout=5) as r:
                    data = json.loads(r.read())
                for ev in data.get("events", []):
                    if ((ev.get("status") or {}).get("type") or {}).get("state") != "pre":
                        continue
                    tips.append(datetime.fromisoformat(ev["date"].replace("Z", "+00:00")))
            cache.update(ts=now, tips=tips)
        except Exception:
            if cache["tips"] is None:
                return None
            tips = cache["tips"]
    nowdt = datetime.now(timezone.utc)
    return [m for m in ((t - nowdt).total_seconds() / 60 for t in tips) if m > 0]

def _nba_upcoming_tip_minutes() -> Optional[list]:
    return _espn_upcoming_tip_minutes("basketball/nba")

def _tip_driven_interval(mins: Optional[list], lookahead_h: float, near_min: int,
                         base_s: int, near_s: int) -> int:
    if mins is None:
        return base_s                              # ESPN down: fall back to base cadence
    if not mins or min(mins) > lookahead_h * 60:
        return 10 ** 9                             # nothing tips inside the lookahead
    return near_s if min(mins) <= near_min else base_s

def _nba_props_refresh_interval() -> int:
    if not NBA_PROPS_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    if not (NBA_WINDOW_START_H <= h < NBA_WINDOW_END_H):
        return 10 ** 9
    return _tip_driven_interval(_nba_upcoming_tip_minutes(), NBA_PROPS_LOOKAHEAD_HOURS,
                                NBA_PROPS_NEAR_TIP_MINUTES, NBA_PROPS_REFRESH_SECONDS,
                                NBA_PROPS_NEAR_TIP_REFRESH_SECONDS)

# ── NHL goalie saves (added 2026-10-20, shadow-first) ────────────────────────
# Kalshi's only NHL player-stat series with a Pinnacle-comparable stat is
# KXNHLSAVE (goalie saves; no shots-on-goal series exists on Kalshi). One
# threshold per goalie, listed ~11am PT on game day, so the window opens at
# 10am PT. Cadence follows real puck-drop times from ESPN like NBA props. Cost
# is 1 credit/event/market -> ~11 credits per full-slate scan, and the scan is
# free when Kalshi has no open KXNHLSAVE markets. Fair values come from the
# calibrated Negative-Binomial count model (kalshi_ev_scanner.count_model_fair_band),
# NOT Poisson (saves variance/mean ~2.0). Whole KXNHL prefix is in SHADOW_MARKETS.
# UNVERIFIED live: whether Pinnacle posts NHL saves via the Odds API at all --
# first slate's "Pinnacle coverage" log line answers it; without Pinnacle the
# edges can only come from the shadow-forced retail-consensus fallback.
NHL_PROPS_ENABLED                  = False  # STOPPED 2026-11-30 (user call): 0/12 on shadow saves bets, mean 6.4 saves under the line; settled record kept, open bets still resolve
NHL_WINDOW_START_H                 = 10
NHL_WINDOW_END_H                   = 22
NHL_PROPS_REFRESH_SECONDS          = 20 * 60
NHL_PROPS_NEAR_TIP_REFRESH_SECONDS = 10 * 60
NHL_PROPS_NEAR_TIP_MINUTES         = 90
NHL_PROPS_LOOKAHEAD_HOURS          = 6.0

def _nhl_props_refresh_interval() -> int:
    if not NHL_PROPS_ENABLED:
        return 10 ** 9
    if not (NHL_WINDOW_START_H <= _pdt_hour() < NHL_WINDOW_END_H):
        return 10 ** 9
    return _tip_driven_interval(_espn_upcoming_tip_minutes("hockey/nhl"), NHL_PROPS_LOOKAHEAD_HOURS,
                                NHL_PROPS_NEAR_TIP_MINUTES, NHL_PROPS_REFRESH_SECONDS,
                                NHL_PROPS_NEAR_TIP_REFRESH_SECONDS)

# ── WNBA scanning — paused 2026-07-14, GAME LINES resumed 2026-07-17 ─────────
# Three days of live scanning (2026-07-10 to -13) found zero player-prop edges;
# root cause was Pinnacle posting only one line per player with no alternates
# for basketball props, so it could only match Kalshi's multi-rung ladder by
# luck (~5-6 of 18 players/scan). A DraftKings+FanDuel retail-consensus
# fallback was drafted to work around that but scrapped before shipping. That
# root cause is UNCHANGED — props stay off via the separate flag below.
#
# WNBA_SCANNING_ENABLED now gates spread/total (KXWNBASPREAD/KXWNBATOTAL) only
# — those match on a direct Pinnacle line the same way MLB spread/total do and
# never showed the prop-ladder matching failure. Re-enabled 2026-07-17 in shadow
# mode, then UN-shadowed 2026-07-20 (user call) — WNBA now funds and grows a real
# track record with live stakes instead of shadow-first (KXWNBA removed from
# SHADOW_MARKETS below).
#
# WNBA_PROPS_ENABLED re-enabled 2026-07-22 — the "real fix" the pause was waiting
# for shipped: line-extrapolation for points/rebounds/assists (see WNBA_EXTRAP_*
# in kalshi_ev_scanner.py). Pinnacle's single line is now fit and evaluated at
# nearby Kalshi rungs instead of dropping ~2/3 of the ladder on line mismatch, so
# the 3-day zero-edge result no longer applies. CREDIT NOTE: regular WNBA prop
# scanning adds ~3-4k credits/month — watch the 100k Odds API cap (running near
# it). Funds live (not shadow, user call); the calibration penalty auto-halves it
# if it runs overconfident.
WNBA_SCANNING_ENABLED = False   # PAUSED 2026-09-01 (user call) -- scrapped to reallocate
                                 # credits to NFL. No open WNBA positions at pause time
                                 # (checked live); settled record stays as-is.
WNBA_PROPS_ENABLED    = False

def _all_wnba_games_commenced() -> bool:
    """Return True when a confirmed fetch shows zero WNBA games today — either
    the day's slate has fully tipped off, or none are scheduled at all (e.g.
    the WNBA's own All-Star break, 2026-07-23..27). Mirrors _all_games_commenced()
    for MLB. Deliberately date-agnostic — reacts to the real game count instead
    of hardcoding break dates, so it self-corrects the day play resumes."""
    with _odds_cache_lock:
        return _last_wnba_cache_success > 0 and _wnba_game_count == 0

def _wnba_odds_refresh_interval() -> int:
    """Seconds until next WNBA Pinnacle odds refresh. Single evening window;
    returns a very large number (effectively off) outside it.

    Zero-game short-circuit: if the last fetch (within the window) confirmed
    no WNBA games today, slow to a 30min check instead of going fully silent —
    unlike MLB's odds loop, WNBA's background loop skips the fetch entirely
    when the interval is >= 10**9 (see _background_wnba_odds_loop), so a fully
    "off" return here would never re-check and could get stuck past the break."""
    if not WNBA_SCANNING_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    if not (WNBA_WINDOW_START_H <= h < WNBA_WINDOW_END_H):
        return 10 ** 9
    if _all_wnba_games_commenced():
        return 30 * 60
    return 6 * 60

def _wnba_props_refresh_interval() -> int:
    """Seconds between WNBA props scans. Same evening window as odds, slower
    cadence since props cost 1.5x more per event than the 2-market MLB cost.

    Gated on WNBA_PROPS_ENABLED specifically (not just WNBA_SCANNING_ENABLED)
    — game lines resumed 2026-07-17 but props stay off; the Pinnacle thin-line
    problem that caused the original pause is unfixed. See WNBA_SCANNING_ENABLED
    comment above.

    Zero-game short-circuit: safe to go fully off here (unlike the odds
    function above) — this is polled inline from the always-running main
    scan loop, not a dedicated skip-the-fetch background thread, so it
    re-opens on its own the next cycle after the odds refresh above detects
    play has resumed."""
    if not WNBA_SCANNING_ENABLED or not WNBA_PROPS_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    if _all_wnba_games_commenced():
        return 10 ** 9
    if WNBA_WINDOW_START_H <= h < WNBA_WINDOW_END_H:
        return 40 * 60
    return 10 ** 9

# ── Soccer scheduling (MLS + Argentina + Brazil, added 2026-07-23) ───────────
# The real cost gate is the FREE /events zero-game short-circuit inside
# scan_soccer (0 credits when a league has no game within 12h) -- that's what
# actually conserves credits on days with no match, regardless of the clock
# window below, which is just a coarse "don't even bother checking overnight"
# bound sized to whoever is actually enabled.
SOCCER_SCANNING_ENABLED = False   # PAUSED 2026-09-01 (user call) -- scrapped entirely
                                  # (La Liga/EPL included) to reallocate credits to NFL.
                                  # No open La Liga/EPL positions at pause time (checked
                                  # live). Per-league "enabled" flags in SOCCER_LEAGUES
                                  # (kalshi_ev_scanner.py) are now moot underneath this
                                  # master switch, left as-is rather than touched too.
# Window re-tuned 2026-08-19 for La Liga/EPL specifically -- the only leagues
# actually enabled right now. Real kickoff times pulled live from the Odds API
# (21 EPL + 15 La Liga upcoming fixtures, Aug 24 - Sep 6) run 4:30am-12:30pm
# PDT, not the old 8am-11pm Americas-tuned window. That old window actively
# MISSED the closest, most valuable checkpoint (1h before kickoff) for every
# early Saturday match, since 1h before a 4:30am kickoff is 3:30am -- before
# the window opened. 3am-6pm covers every observed kickoff's 1h/6h/12h
# checkpoints with real margin, and drops ~5 hours/day of pointless free
# short-circuit polling after the last possible European checkpoint. If
# Americas leagues (MLS/Argentina/Brazil) are ever re-enabled alongside these,
# this window needs widening back out or splitting per-league -- it no longer
# covers US evening kickoffs.
SOCCER_WINDOW_START_H   = 3    # 3am PDT (covers the 1h-before check for a 4:30am kickoff)
SOCCER_WINDOW_END_H     = 18   # 6pm PDT (covers the 12h-before check for next day's earliest game)

def _soccer_refresh_interval() -> int:
    """Seconds between soccer scan sweeps (all leagues). Broad daytime→night
    window; the per-league free-events short-circuit inside scan_soccer skips
    leagues with no upcoming game at zero credit cost."""
    if not SOCCER_SCANNING_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    if SOCCER_WINDOW_START_H <= h < SOCCER_WINDOW_END_H:
        return 6 * 60
    return 10 ** 9

# ── Tennis scheduling (ATP/WTA moneyline, added 2026-07-27) ──────────────────
# Like soccer, the real cost gate is FREE: scan_tennis's tennis_has_upcoming_match
# short-circuit (only /sports + /events, 0 credits) returns fast when no match is
# within TENNIS_LOOKAHEAD_H. Odds keys rotate weekly by tournament and are
# discovered dynamically. Tour matches run nearly around the clock (US day →
# European overnight during the majors), so the window is wide; the free
# short-circuit does the precise gating. Only when a tour has a match inside the
# window does it spend one 1-credit Pinnacle h2h call per tick. Shadow-first.
TENNIS_SCANNING_ENABLED = False   # PAUSED 2026-07-27, same day as launch — the build did its
                                  # job (confirmed tennis moneyline is efficient, ~2% off
                                  # Pinnacle on nearly every match, like soccer). Running it on
                                  # shadow indefinitely (~6-9k credits/mo) to re-confirm zero
                                  # static edge is a poor credit trade against the 100k cap.
                                  # Code intact + reversible; re-enable for a latency experiment,
                                  # not the static scan. Settled records frozen.
TENNIS_WINDOW_START_H   = 3    # 3am PDT (European/Asian tour mornings)
TENNIS_WINDOW_END_H     = 23   # 11pm PDT (US night sessions)

def _tennis_refresh_interval() -> int:
    """Seconds between tennis scan sweeps (both tours). The free upcoming-match
    short-circuit inside scan_tennis skips at zero cost when nothing is close."""
    if not TENNIS_SCANNING_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    if TENNIS_WINDOW_START_H <= h < TENNIS_WINDOW_END_H:
        return 8 * 60
    return 10 ** 9

REFRESH_SECONDS       = 30         # re-scan Kalshi every 30 sec   (0 credits)
# Monthly credit math (20k budget):
#   Odds refresh : 2 × 144/day × 30 =  8,640
#   Props scan   : 10 × 8/day × 30  =  2,400
#   Kalshi scans : 0 credits (cached) =     0
#   ─────────────────────────────────────────
#   Total                            = 11,040  (45% under 20k budget)
HISTORY_FILE    = os.path.join(DATA_DIR, "ev_history.json")
BETS_FILE       = os.path.join(DATA_DIR, "ev_bets.json")
PIN_PRICES_FILE = os.path.join(DATA_DIR, "ev_pin_prices.json")
CREDIT_USAGE_FILE = os.path.join(DATA_DIR, "ev_credit_usage.json")  # Odds API daily-spend baselines
COMPONENT_CREDIT_FILE = os.path.join(DATA_DIR, "ev_credit_by_component.json")  # per-sport/market spend,
                                       # added 2026-09-21 -- see _record_component_credit
MAX_HISTORY     = 500       # cap stored scan snapshots
PERF_BANKROLL        = 1000.0    # bankroll for ROI % display

# ── Paper trading portfolio ────────────────────────────────────────────────────
PAPER_START_BALANCE  = 1000.0    # starting virtual bankroll
PAPER_START_DATE     = "2026-06-08"  # V2.0 reset — pre-throttle + Jun 7 bad-pipeline bets archived
PAPER_KELLY_FRACTION = 0.25     # quarter-Kelly base fraction (default for all markets)
PAPER_KELLY_CAP      = 0.03     # max 3% of current balance per bet (validation-phase cap)

# ── Order-book forward-capture (2026-09-28) ───────────────────────────────────
# Groundwork for the limit-order-fill simulation (top un-shipped profit lever
# per project memory — monetizes CLV via resting limits instead of always
# taking market price). The retrospective version is blocked: no bet has ever
# stored bid/ask/depth, only a single flag-time price, and Kalshi has no
# historical order-book API — so this has to accumulate forward before the sim
# can be built. Observability only; never read by pricing/staking/edge logic.
# 5s is a placeholder guess at signal-to-execution latency, not a measured
# number — revisit once kalshi_execution.py's real order-placement latency is
# known, or once enough captures exist to see if 5s materially differs from
# the flag-time book.
ORDERBOOK_LATENCY_CAPTURE_SECONDS = 5
# Per-market Kelly override (user calls, 2026-07-29):
#  • Strikeouts (KXMLBKS) → HALF Kelly. It's the one validated edge (calibrated
#    +3.1pp, real hold), so size it up 2x vs the base; keeps the 3% disaster cap.
#  • MLB totals moved BACK to quarter-Kelly (was full Kelly 2026-07-26). The
#    full-Kelly experiment was an aggressive bet on a small (n≈12) sample; totals
#    now just use the default, no special case.
# FORWARD-ONLY: settled bets keep the fraction/cap stamped at placement
# (kelly_fraction_applied/_cap), so this never re-sizes historical P&L.
STRIKEOUT_KELLY_FRACTION = 0.50

def _kelly_params(ticker: str):
    """(fraction, per-bet cap) for a market. Strikeouts → half-Kelly (validated
    edge); everything else (incl MLB totals) → quarter-Kelly defaults. Used by
    BOTH live staking and the performance-tracker recompute so they never drift."""
    if (ticker or "").upper().startswith("KXMLBKS"):
        return STRIKEOUT_KELLY_FRACTION, PAPER_KELLY_CAP
    return PAPER_KELLY_FRACTION, PAPER_KELLY_CAP
# Total Bases: the 2026-07-07 investigation found the model's win-rate gap vs.
# expectation concentrates in HIGH raw-edge bets (n=23, gap=-24.3pp, p=0.018) —
# a big "edge" on a TB longshot line is exactly where the Poisson-on-compound-
# stat mismatch is most likely to overstate confidence. Gates on raw_edge_pct
# (pre-haircut), not edge_pct (post-haircut) — the EV_HAIRCUT compresses
# edge_pct enough that gating on it almost never fires where the signal
# actually lives. Retroactive check on 51 settled TB bets (2026-07-08): gating
# on edge_pct >= 7 caught 2 bets; raw_edge_pct >= 7 caught 9, matching the
# group the original investigation flagged.
#
# 2026-07-08: started as a tighter stake cap (1.5% vs the general 3%) rather
# than touching the probability estimate — flagged then as not resolving the
# underlying question, just limiting the damage.
# 2026-07-10: escalated to a full shadow ($0 stake, still tracked) for this
# raw_edge_pct >= 7.0 slice specifically. A Kelly-vs-flat-betting counterfactual
# on the full book showed this exact subgroup (n=9 now) at an 11.1% win rate
# with Kelly staking MORE on its losses than its wins — the stake cap wasn't
# enough, the edge-weighting itself was compounding the problem. Low-edge TB
# (<7%) is unaffected: its win rate (41.3% vs 44.0% implied) isn't
# significantly miscalibrated, so it keeps normal quarter-Kelly sizing.
TB_HIGH_EDGE_THRESHOLD = 7.0     # pp, on raw_edge_pct — matches the original prop edge-floor design

# Pitcher Outs (KXMLBOUTS): precautionary, NOT a calibration finding like TB's —
# n=11 settled is nowhere near enough for a reliability curve or the general
# _CALIB_PENALTY_MIN_SAMPLE=20 bucket check to even evaluate this market yet.
# Added 2026-08-09 after a single bet (Davis Martin, 8.5% raw edge) came in
# nearly double every other OUTS edge seen so far (cluster sits at 4.0-4.8%;
# only two bets have ever exceeded that: Alcantara 7.3% won, Davis Martin 8.5%).
# Outs Recorded is at least as compound as TB (strikeouts + contact outs +
# double plays) plus a factor TB doesn't have: the manager's bullpen hook can
# cap a start regardless of performance — a plausible extra source of exactly
# the "big stated edge, model overconfident" failure mode TB already showed.
# Same threshold and shadow mechanism as TB_HIGH_EDGE_THRESHOLD (no OUTS-
# specific data to justify a different number) — revisit once OUTS has a real
# settled sample; this is pattern-based caution, not a proven finding.
OUTS_HIGH_EDGE_THRESHOLD = 7.0   # pp, on raw_edge_pct

# TB calibration band (2026-07-14 diagnostic, n=57). TB was the best CLV market
# yet the worst P&L (20-37). Four diagnostics found the fault is the baseline
# win-prob ESTIMATE, not edge detection: the reliability curve was ~calibrated
# for side model-fair in [0.35,0.45) (err -2.9pp) but badly OVERCONFIDENT at
# [0.45,0.55) (-16.7pp) and [0.55,1) (-23.5pp) — overconfidence grows with model
# confidence. Interim patch: shadow (log, don't bet) TB whose side model-fair is
# at/above this ceiling — stop betting the overconfident tail — while keeping the
# calibrated lower band. This is a single threshold, NOT a fitted per-bucket
# curve (that approach was rejected as overfit at this n). Deliberately does NOT
# touch the Poisson-from-line pricing or the de-vig method — that's the proper
# fix, done separately. TB-only; Strikeouts et al. untouched. On the pre-fix 57
# this ceiling would have shadowed ~68% (39/57) of TB volume.
TB_CAL_FAIR_CEILING = 0.45       # shadow TB bets with side model-fair >= this (overconfident tail)
# NOTE: the live daily-exposure CAP was removed 2026-07-29 (user call) — it never
# bound in practice at quarter/half Kelly on a $1k bank. This constant is retained
# only as (a) the notional ceiling for the WNBA HYPOTHETICAL shadow-P&L sizing and
# (b) a reference figure in the /api/paper readout. It no longer $0-s any funded bet.
DAILY_EXPOSURE_CAP   = 0.15

# ── Shadow markets ─────────────────────────────────────────────────────────────
# Markets listed here are fully tracked (logged, CLV captured, win/loss recorded)
# but staked at $0 and excluded from paper balance, Kelly P&L, and summary pills.
# Move a ticker prefix here to validate a new market before committing real stakes.
SHADOW_MARKETS: list[str] = [
    # Home runs were retired 2026-06-24 (longshot de-vig overstated edge).
    # WNBA is NOT blanket-shadowed: only EXTRAPOLATED props run hypothetical (see
    # _wnba_hypo) — exact-match props + game lines fund normally (2026-07-22).
    "KXMLBGAME",  # MLB moneyline added 2026-07-14 — real series (KXMLBML never
                  # resolved), h2h fetch + team-parsing + same-game-double-bet
                  # guard newly wired. Zero track record; shadow until it earns
                  # its own CLV evidence like WNBA/TB did.
    "KXMLS",      # MLS moneyline (3-way Shin de-vig) + total goals (Poisson),
                  # added 2026-07-23 with credits freed by terminating TB. New
                  # market, unvalidated soccer pricing — shadow until it earns a
                  # calibration/CLV track record. Covers KXMLSGAME + KXMLSTOTAL.
    "KXARGPREMDIV",   # Argentina Primera (KXARGPREMDIVGAME/TOTAL) — added
                      # 2026-07-23, safe name-matched. Shadow-first.
    "KXBRASILEIRO",   # Brazil Serie A (KXBRASILEIROGAME/TOTAL) — added
                      # 2026-07-23, safe name-matched. Shadow-first. NOTE: this
                      # prefix also covers Brazil Serie B (KXBRASILEIROB*).
    "KXLIGAMX",       # Liga MX (KXLIGAMXGAME/TOTAL) — added 2026-07-23.
    "KXCONMEBOLSUD",  # Copa Sudamericana (KXCONMEBOLSUDGAME/TOTAL) — 2026-07-23.
    "KXCHLLDP",       # Chile Primera (KXCHLLDPGAME/TOTAL) — added 2026-07-26.
    "KXATPMATCH",     # ATP match-winner (moneyline) — added 2026-07-27. Binary
                      # 2-way de-vig, fuzzy player-name matched (tennis_names.py).
                      # Shadow-first until it has a clean settled sample (walkover/
                      # retirement void handling verified) and CLV/win-rate read.
    "KXWTAMATCH",     # WTA match-winner (moneyline) — added 2026-07-27. Same.
    "KXNHL",          # NHL goalie saves (2026-10-20): shadow-first, calibrated NB count model
    "KXNBA",          # NBA player props re-added 2026-10-02 (user call) — props-
                      # first, game lines deliberately NOT touched. NBA was
                      # removed 2026-05/06-2026 for CREDIT BUDGET reasons
                      # ("Fade NBA entirely, reallocate credits to 1-min MLB
                      # peak scans") — no calibration/accuracy finding on record,
                      # unlike TB. Treated as a fresh, unvalidated market anyway:
                      # shadow-first until it earns its own CLV/calibration
                      # record, same bar every other market here had to clear.
                      # UPDATE 2026-11-20: OFF-LINE props graduated to LIVE (see
                      # _nba_offline_live); exact-line props + all pre-2026-11-20
                      # bets stay shadow.
                      # Covers KXNBAPTS/REB/AST/3PT/PRA (series verified against
                      # Kalshi's public /series list 2026-10-06). Game lines
                      # (KXNBAGAME/SPREAD/TOTAL) are NOT scanned -- the KXNBA
                      # prefix would shadow them too if ever enabled.
    "KXLALIGA",       # La Liga (KXLALIGAGAME/TOTAL/BTTS/CORNERS) — added 2026-08-19.
                      # Corners is a genuinely new market type (never priced before on
                      # any league here), moneyline/total/BTTS are the same math the
                      # paused leagues used. Shadow-first until it earns its own record.
    "KXEPL",          # EPL (KXEPLGAME/TOTAL/BTTS/CORNERS) — added 2026-08-19. Same.
    "KXNFLGAME", "KXNFLSPREAD", "KXNFLTOTAL",
                      # NFL GAME LINES ONLY — added 2026-09-03 shadow, still
                      # shadow: zero qualifying edges ever across a full week
                      # of live scanning (near-misses consistently -1% to -3%),
                      # matching the same "gets arbed fast" pattern every other
                      # sport's game lines showed this session. No evidence
                      # yet that funding this side would do anything but lose
                      # the fee on every bet.
                      #
                      # NFL PROPS graduated off shadow 2026-09-11 (user call):
                      # found 2 real qualifying edges in the first week
                      # (Jadarian Price +2.8% WON, Colby Parkinson +2.2% open)
                      # plus a live +3.5% (Drake London) the day this was
                      # decided — thin, but the same kind of early real signal
                      # every other market here graduated on. Both existing
                      # prop bets keep their originally-stamped shadow=True
                      # per freeze-settled-bets; only NEW prop bets fund live
                      # from here. KXNFLPASSYDS/RSHYDS/RECYDS/REC/PASSTDS are
                      # deliberately NOT in this list.
    "KXNCAAF",        # College football (KXNCAAFGAME/SPREAD/TOTAL) — added
                      # 2026-09-09. Game lines only, no player props exist on
                      # Kalshi for CFB. A live spot check found Kalshi's CFB
                      # moneylines meaningfully less efficiently priced than
                      # NFL's (4/62 side-comparisons cleared 2%+ raw edge vs
                      # zero ever on NFL game lines) -- genuinely promising,
                      # but one week of evidence on a much higher-variance
                      # sport. Shadow-first until it earns its own record.
    # KXMLBOUTS (pitcher outs) is NOT shadowed — user never wanted it shadow-first
    # (my call when I added it; reversed 2026-07-29). It funds like any other MLB
    # prop (2% floor, ¼-Kelly, 3% cap). The one already-settled shadow bet
    # (Alcantara, won) stays frozen per freeze-settled-bets unless explicitly
    # overridden — it has shadow=true stamped, so this removal doesn't touch it.
]

def _is_shadow(ticker: str) -> bool:
    return any(ticker.upper().startswith(s) for s in SHADOW_MARKETS)


# ── NBA off-line props: LIVE from 2026-11-20 (user call) ─────────────────────
# KXNBA stays in SHADOW_MARKETS (so every historical NBA bet, incl. the April game
# lines, keeps its classification — settled bets are frozen). New NBA PROP bets
# priced by the count model OFF Pinnacle's posted line (fair_band.rungs > 0) are
# carved out of that prefix rule and fund like any other market (quarter-Kelly,
# 3% cap). Exact-line NBA props (rungs == 0) stay shadow: 57 bets, calibration gap
# -11.5pp (t=-2.0), CLV ~0 — no edge shown. Evidence for off-line at go-live
# (n=135 settled shadow): CLV +2.42c (t=5.4), flat units +43.4 (t=2.2), calibration
# gap +3.6pp (model NOT overconfident). Forward-only: bets stamped before this
# instant stay shadow (their stored shadow=True also wins in every check below).
NBA_OFFLINE_LIVE_FROM = "2026-11-20T00:00:00+00:00"
_NBA_PROP_PREFIXES = ("KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT", "KXNBAPRA")
# 2026-11-22 (user call): off-line NBA bets with raw edge >= this many pp are shadowed
# ($0, still tracked), same rule/threshold as OUTS_HIGH_EDGE_THRESHOLD. Trigger: the
# first live off-line bet (Zion Williamson 4+ REB NO, +11.3% adj, 3%-cap $38.59) lost.
# Of 140 settled off-line bets, the 10 with raw >= 7pp won 4 vs ~5.3 expected (units
# -1.0) while the other 130 made +42.2u: big model-vs-market gaps weren't paying more.
# Small sample, precautionary like the Outs gate. Forward-only, applied at creation.
NBA_OFFLINE_HIGH_EDGE_THRESHOLD = 7.0   # pp, on raw_edge_pct
# 2026-11-30: off-line NBA props more than this many counts from Pinnacle's posted line
# ("rungs" in fair_band) are shadowed ($0, still tracked). Backfilled Pinnacle-close study
# of the 141 off-line bets: 1-rung bets won 43 vs 26.9 expected at price (+16.1, z~3.8),
# 2+-rung bets won 17 vs 19.5 (-2.4); difference z=3.4, same direction in all 5 stat types.
# Pinnacle CLV can't see this (the count model prices both the flag and the close), so
# extrapolation error only shows up in realized wins. Forward-only, applied at creation;
# stored bets keep their shadow flag. Raise to 2 to fund 2-rung bets again.
# 2026-12-20 (user call): rung cap REMOVED -- every off-line NBA prop that clears the
# normal edge floor funds, however many counts from Pinnacle's line. This overrides the
# 2026-11-30 study above (2+-rung bets: 17 wins vs 19.5 expected; 1-rung: 43 vs 26.9).
# The scanner's own per-stat distance limits (COUNT_MODEL_MAX_RUNGS_BY_TYPE) still decide
# what gets priced at all. Side effect: the 3PT 2-rung shadow test cohort
# (_nba_far_test_cohort) no longer tags new bets. The 7pp high-edge shadow rule is unchanged.
NBA_OFFLINE_MAX_LIVE_RUNGS = 99


def _is_nba_offline(b: dict) -> bool:
    """NBA prop priced by the count model off Pinnacle's posted line. Works on edge
    dicts and stored bets (both carry fair_band)."""
    if not (b.get("ticker") or "").upper().startswith(_NBA_PROP_PREFIXES):
        return False
    try:
        return float((b.get("fair_band") or {}).get("rungs") or 0) > 0
    except (TypeError, ValueError):
        return False


def _nba_far_rung(b: dict) -> bool:
    """Off-line NBA prop priced MORE than NBA_OFFLINE_MAX_LIVE_RUNGS counts from
    Pinnacle's line -- shadowed at creation (see the constant's comment)."""
    if not _is_nba_offline(b):
        return False
    try:
        return float((b.get("fair_band") or {}).get("rungs") or 0) > NBA_OFFLINE_MAX_LIVE_RUNGS
    except (TypeError, ValueError):
        return False


# 2026-12-14 (user-approved): forward-only SHADOW test of 2-rung off-line 3PT props.
# The 1-rung rule above already shadows these (they stay $0), so nothing changes in
# staking -- this only TAGS new 2-rung threes bets (`far_rung_test`) so the cohort is
# cleanly separable and pre-registered. Why threes: best NBA market; only 7 settled
# 2-rung threes existed when the rule went in (2 wins, +1.2u, t=0.2) -- far too few to
# say the rule is wrong for this stat. Cohort starts with bets flagged AFTER this ships
# (the Jabari Smith 4+ threes winner of 2026-12-11 is deliberately excluded: it was
# picked out because it won). PROMOTE only if, at >= NBA_FAR_TEST_PROMOTE_N settled
# bets, flat units > 0 AND wins beat the price-implied expectation with z >= 1;
# otherwise the rule stands. Report: nba_far_rung_test.py. Promotion = a deliberate,
# separate change (per-stat max rungs), never automatic.
NBA_FAR_TEST_TAG = "3pt_2rung_20261214"
NBA_FAR_TEST_PROMOTE_N = 30


def _nba_far_test_cohort(b: dict) -> bool:
    """New 2-rung off-line threes bet (the shadow test cohort). Works on edge dicts."""
    if not _is_nba_offline(b) or not (b.get("ticker") or "").upper().startswith("KXNBA3PT"):
        return False
    try:
        return float((b.get("fair_band") or {}).get("rungs") or 0) == NBA_OFFLINE_MAX_LIVE_RUNGS + 1
    except (TypeError, ValueError):
        return False


def _is_nba_prop(b: dict) -> bool:
    """Any NBA player prop (exact-line OR off-line). Game lines are not props."""
    return (b.get("ticker") or "").upper().startswith(_NBA_PROP_PREFIXES)


def _nba_offline_live(b: dict, new: bool = False) -> bool:
    """True if this NBA prop is funded rather than shadow. `new=True` for a fresh edge
    being logged now; for stored bets, those flagged at/after the go-live instant, or
    retro-funded by the 2026-12-20 migration (`nba_retro_funded`).
    2026-12-20 (user call): applies to EXACT-line props too, not just off-line ones
    (name kept for the call sites). The 7pp high-edge shadow rule is separate and
    still only applies to off-line props."""
    if not _is_nba_prop(b):
        return False
    return new or bool(b.get("nba_retro_funded")) or (b.get("flagged_at") or "") >= NBA_OFFLINE_LIVE_FROM


def _wnba_hypo(b: dict) -> bool:
    """True for a WNBA prop priced by line EXTRAPOLATION — Pinnacle's posted line
    doesn't line up with the Kalshi rung. These run HYPOTHETICAL: $0 real stake,
    excluded from all aggregate metrics, but per-bet hypo Kelly P&L + units shown.
    Exact-match WNBA props (Kalshi rung == Pinnacle implied rung) and WNBA game
    lines price directly off Pinnacle and fund normally. Works on both edge dicts
    (pin_line) and stored bets (pin_line_at_flag), so classification is dynamic and
    doesn't depend on a stored shadow flag."""
    tk = b.get("ticker", "").upper()
    if not (tk.startswith("KXWNBAPTS") or tk.startswith("KXWNBAREB")
            or tk.startswith("KXWNBAAST")):
        return False   # game lines / non-props: direct Pinnacle line, fund normally
    pin = b.get("pin_line_at_flag")
    if pin is None:
        pin = b.get("pin_line")
    try:
        thr = int(tk.split("-")[-1])          # Kalshi rung, e.g. "10+" → 10
        return thr != int(pin) + 1            # exact match: rung == floor(pin)+1
    except (ValueError, IndexError, TypeError):
        return True    # can't verify exact match → treat as hypothetical (safe)

# ── Time-to-matchup Kelly multiplier ─────────────────────────────────────────
# FLATTENED to 1.0× on 2026-06-23. The previous 4-bucket multiplier was
# calibrated on win-rate deltas from ~71 bets — a signal we later proved is pure
# noise at that sample size (it had fully inverted by Jun 23). A CLV-by-time-
# bucket test showed pin_drift (true CLV) is flat across every bucket
# (-0.25 to 0.00pp, all indistinguishable), i.e. time-to-game does NOT predict
# edge quality. With no CLV basis to size buckets differently, we treat them
# equally: full quarter-Kelly, no time adjustment. Risk is controlled by the 3%
# per-bet cap and 15% daily exposure cap. Kept as a function (returning a
# constant) so the call sites and any future re-introduction stay trivial.
def _time_kelly_mult(game_time_iso: str | None) -> float:
    """Time-to-matchup Kelly multiplier. Flattened to 1.0× — no CLV evidence
    that time-to-first-pitch predicts edge quality (see comment above)."""
    return 1.0

# ── Shared state (updated by background thread) ───────────────────────────────
_lock    = threading.Lock()
_state   = {
    "edges":           [],
    "edges_cache":     [],     # last non-empty scan result — served during off-peak/sleep windows
    "last_scan":       None,   # ISO string
    "scanning":        False,
    "error":           None,
    "last_scan_stats": None,   # diagnostic counters from last scan_sport call
    "market_snapshot": {},     # {ticker|side: {adj_edge, kalshi, fair, edge_pct}} — all scanned markets
    "odds_credits":    None,    # {used, remaining, cap, pct, today, days:{d:spend}} — Odds API budget
    "credit_by_component": None,  # {since, days_counted, by_component:{label:cr}, total} — real per-sport/market spend
}

# Tracks first-seen and last-seen YES price for each edge key (for staleness + CLV)
# Persisted to PIN_PRICES_FILE so Pinnacle prices survive server restarts.
_edge_history_lock = threading.Lock()

def _load_pin_prices() -> dict:
    try:
        with open(PIN_PRICES_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_pin_prices():
    try:
        import tempfile as _tempfile
        with _edge_history_lock:
            snapshot = dict(_edge_price_history)
        fd, tmp = _tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(snapshot, f)
        os.replace(tmp, PIN_PRICES_FILE)
    except Exception as exc:
        print(f"  WARNING: could not save pin prices: {exc}")


def _update_credit_tracker() -> Optional[dict]:
    """Fold the latest Odds API usage counters into a daily-spend record and
    return a summary for the dashboard. The API's x-requests-used/remaining are
    authoritative month-to-date counters (used + remaining = plan cap), so we
    only derive TODAY's spend ourselves by diffing against the first reading of
    the current UTC day. Persists a rolling 14-day baseline to CREDIT_USAGE_FILE.
    Returns None until at least one Odds API call has been observed."""
    used = LAST_ODDS_USAGE.get("used")
    remaining = LAST_ODDS_USAGE.get("remaining")
    if used is None and remaining is None:
        return None
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with open(CREDIT_USAGE_FILE, "r") as f:
            rec = json.load(f)
    except Exception:
        rec = {}
    days = rec.get("days", {})
    if used is not None:
        d = days.get(today)
        if d is None:
            days[today] = {"first": used, "last": used}
        else:
            # first can only go DOWN if the billing period rolled over mid-day
            # (used reset) — guard so today's spend never goes negative.
            if used < d["first"]:
                d["first"] = used
            d["last"] = used
        # keep the most recent 14 days
        for k in sorted(days.keys())[:-14]:
            days.pop(k, None)
    rec["days"] = days
    try:
        import tempfile as _tempfile
        fd, tmp = _tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, CREDIT_USAGE_FILE)
    except Exception as exc:
        print(f"  WARNING: could not save credit usage: {exc}")
    cap = (used + remaining) if (used is not None and remaining is not None) else None
    today_spend = None
    if today in days:
        today_spend = days[today]["last"] - days[today]["first"]
    day_spends = {k: v["last"] - v["first"] for k, v in sorted(days.items())}
    return {
        "used": used, "remaining": remaining, "cap": cap,
        "pct": round(100 * used / cap, 1) if (cap and used is not None) else None,
        "today": today_spend, "days": day_spends,
        "at": LAST_ODDS_USAGE.get("at"),
    }


_component_credit_lock = threading.Lock()

def _record_component_credit(component: str, credits: Optional[int]) -> None:
    """Attribute real Odds API spend to a named sport/market component,
    persisted per UTC day to COMPONENT_CREDIT_FILE (same atomic-write pattern
    as CREDIT_USAGE_FILE). Added 2026-09-21: a credit report built from
    log archaeology alone (real per-call costs x real observed cadence)
    couldn't be reconciled against the account's own month-to-date total --
    roughly 40-50k credits/month were unaccounted for. Rather than keep
    guessing, this tags spend at the source so the report becomes exact
    going forward. Game-line callers pass the value read from
    LAST_ODDS_USAGE["last_cost"] right after their fetch_odds_index() call
    (safe: single-shot fetch, no other credit-spending call runs between the
    fetch and this read on the same thread). Prop callers pass the
    credits_spent value scan_player_props() now returns directly, since that
    call internally loops over many per-event fetches and a single
    LAST_ODDS_USAGE read afterward would only capture the last one."""
    if not credits:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _component_credit_lock:
        try:
            with open(COMPONENT_CREDIT_FILE, "r") as f:
                rec = json.load(f)
        except Exception:
            rec = {}
        days = rec.setdefault("days", {})
        day = days.setdefault(today, {})
        day[component] = day.get(component, 0) + credits
        # keep the most recent 45 days -- enough for a full month plus margin
        for k in sorted(days.keys())[:-45]:
            days.pop(k, None)
        try:
            import tempfile as _tempfile
            fd, tmp = _tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f)
            os.replace(tmp, COMPONENT_CREDIT_FILE)
        except Exception as exc:
            print(f"  WARNING: could not save component credit usage: {exc}")


def _get_component_credit_report(since_days: int = 30) -> dict:
    """Sum per-component credit spend over the last `since_days` days.
    Returns {"since": iso_date, "days_counted": n, "by_component": {label:
    total}, "total": N} sorted by spend descending."""
    try:
        with open(COMPONENT_CREDIT_FILE, "r") as f:
            rec = json.load(f)
    except Exception:
        rec = {}
    days = rec.get("days", {})
    from datetime import timedelta as _td
    cutoff = (datetime.now(timezone.utc) - _td(days=since_days)).strftime("%Y-%m-%d")
    totals: dict = {}
    counted = 0
    for d, comps in days.items():
        if d < cutoff:
            continue
        counted += 1
        for comp, cr in comps.items():
            totals[comp] = totals.get(comp, 0) + cr
    ordered = dict(sorted(totals.items(), key=lambda kv: -kv[1]))
    return {
        "since": cutoff, "days_counted": counted,
        "by_component": ordered, "total": sum(ordered.values()),
    }


_edge_price_history: dict = _load_pin_prices()
print(f"  Loaded {len(_edge_price_history)} Pinnacle price entries from disk")


# ── Cached book-odds indices (populated by slow 30-min thread) ────────────────
# The fast 2-min Kalshi scan reads these without spending Odds API credits.
# None = not yet fetched; scan_sport falls back to inline fetch on first run.
_odds_cache_lock  = threading.Lock()
_cached_mlb_index: Optional[dict] = None
_cached_nba_index: Optional[dict] = None
_cached_wnba_index: Optional[dict] = None
_last_odds_refresh: float        = 0.0   # epoch seconds of last ATTEMPT (success or fail)
_last_odds_cache_success: float  = 0.0   # epoch seconds of last SUCCESSFUL index population
_odds_game_count: int            = 0     # number of Pinnacle matchups in the cached index

# WNBA runs its own separate cache/scheduling — single evening window, not
# MLB's four-window day. Added 2026-07-10.
_last_wnba_odds_refresh: float   = 0.0
_last_wnba_cache_success: float  = 0.0
_wnba_game_count: int            = 0
_last_wnba_props_scan: float     = 0.0
_last_nba_props_scan: float      = 0.0   # NBA props re-added 2026-10-02
_last_nhl_props_scan: float      = 0.0   # NHL goalie saves added 2026-10-20

# ── validate_bet result cache (saves 1 credit per click) ─────────────────────
# validate_bet() calls fetch_book_odds() — 1 Odds API credit per call.
# Cache per (ticker, side) for 5 minutes so repeated clicks don't burn credits.
_validate_cache: dict = {}          # {(ticker, side): (result_dict, expire_epoch)}
_VALIDATE_CACHE_TTL = 5 * 60        # 5 minutes

# ── History (persisted to HISTORY_FILE) ──────────────────────────────────────
def _load_history() -> list:
    try:
        with open(HISTORY_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []

def _save_history(history: list):
    try:
        import tempfile, os as _os
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with _os.fdopen(fd, "w") as f:
            json.dump(history[-MAX_HISTORY:], f)
        _os.replace(tmp, HISTORY_FILE)
    except Exception as exc:
        print(f"  WARNING: could not save history: {exc}")

_history = _load_history()

# ── Bet tracker (persisted to BETS_FILE) ──────────────────────────────────────
def _load_bets() -> list:
    try:
        with open(BETS_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        # ── Volume migration: seed from repo copy on first boot ───────────────
        # If DATA_DIR ≠ _SCRIPT_DIR (i.e. /data volume just mounted and empty),
        # copy the repo's ev_bets.json into the volume so history is preserved.
        _seed_path = os.path.join(_SCRIPT_DIR, "ev_bets.json")
        if DATA_DIR != _SCRIPT_DIR and os.path.exists(_seed_path):
            try:
                with open(_seed_path, "r") as _sf:
                    bets = json.load(_sf)
                _save_bets(bets)
                print(f"  Volume seed: copied {len(bets)} bets from repo → {BETS_FILE}")
                return bets
            except Exception as _seed_exc:
                print(f"  Volume seed failed: {_seed_exc}")
        # ── EV_BETS_SEED env var fallback (base64-encoded JSON) ───────────────
        seed = os.environ.get("EV_BETS_SEED")
        if seed:
            try:
                import base64 as _b64, gzip as _gz
                raw = _b64.b64decode(seed)
                # Support both gzip+b64 and plain b64
                try:
                    bets = json.loads(_gz.decompress(raw).decode())
                except Exception:
                    bets = json.loads(raw.decode())
                _save_bets(bets)
                return bets
            except Exception:
                pass
        return []

def _save_bets(bets: list) -> bool:
    """Save bets to disk. Returns True on success, False on failure."""
    try:
        import tempfile, os as _os
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with _os.fdopen(fd, "w") as f:
            json.dump(bets, f, indent=2)
        _os.replace(tmp, BETS_FILE)
        return True
    except Exception as exc:
        print(f"  WARNING: could not save bets to {BETS_FILE}: {exc}")
        # Fire a Discord alert once per session — silent disk failure = data loss on next restart
        global _save_bets_alerted
        if not _save_bets_alerted:
            _save_bets_alerted = True
            try:
                send_discord(None, f"🚨 **Bet save failure** — `{exc}`\nPath: `{BETS_FILE}` | DATA_DIR: `{DATA_DIR}`\nBets are in memory but NOT persisting. Check Railway volume mount.")
            except Exception:
                pass
        return False

# ── Daily data backup (2026-11-30) ─────────────────────────────────────────────
# ev_bets.json is the immutable track record and lives on ONE volume. Once per UTC day
# (and on startup if today's is missing) copy the key data files, gzipped, to
# DATA_DIR/backups/<YYYY-MM-DD>/ and keep the last BACKUP_KEEP_DAYS. This protects
# against corruption / a bad write / a bad deploy -- NOT against losing the volume itself
# (enable Railway volume backups and pull periodic off-volume copies for that).
# Never raises; ev_bets.json is only backed up if it parses as JSON.
BACKUP_KEEP_DAYS = 14
_BACKUP_FILES = ("ev_bets.json", "ev_history.json", "ev_pin_prices.json", "ev_alerted_keys.json",
                 "ev_credit_usage.json", "ev_credit_by_component.json", "freshness_watch.json",
                 "mma_watch.json", "ev_best_edge_log.jsonl", "ev_prop_skip_log.jsonl")
_backup_failed_alerted = False

def _run_data_backup() -> bool:
    global _backup_failed_alerted
    import gzip, shutil, re
    try:
        root = os.path.join(DATA_DIR, "backups")
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        dest = os.path.join(root, day)
        if os.path.isdir(dest) and os.path.exists(os.path.join(dest, "ev_bets.json.gz")):
            return True   # today's already done
        tmp = dest + ".partial"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        for name in _BACKUP_FILES:
            src = os.path.join(DATA_DIR, name)
            if not os.path.isfile(src):
                continue
            if name == "ev_bets.json":
                with open(src) as f:
                    json.load(f)   # raises if truncated/corrupt -> abort, keep old backups
            with open(src, "rb") as fi, gzip.open(os.path.join(tmp, name + ".gz"), "wb") as fo:
                shutil.copyfileobj(fi, fo)
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(tmp, dest)
        for old in sorted(d for d in os.listdir(root) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))[:-BACKUP_KEEP_DAYS]:
            shutil.rmtree(os.path.join(root, old), ignore_errors=True)
        print(f"  [backup] saved {day} to {dest}")
        return True
    except Exception as exc:
        try:
            shutil.rmtree(os.path.join(DATA_DIR, "backups", datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".partial"), ignore_errors=True)
        except Exception:
            pass
        print(f"  [backup] FAILED: {exc}")
        if not _backup_failed_alerted:
            _backup_failed_alerted = True
            try:
                send_discord(None, f"🚨 **Daily data backup failed** — `{exc}`")
            except Exception:
                pass
        return False

def _backup_loop() -> None:
    while True:
        _run_data_backup()
        time.sleep(30 * 60)   # re-check twice an hour; the date check makes it once per UTC day


_bets: list = _load_bets()
print(f"  Bet store loaded: {len(_bets)} bets from {BETS_FILE}")
_bets_lock = threading.RLock()   # reentrant — _add_new_bets holds this while calling _paper_kelly_stake → _compute_paper_balance

# --- One-time backfill: ensure every bet has closing_yes_pct, closing_pin_pct, clv, clv_source ---
_backfilled = False
for _b in _bets:
    if _b.get("closing_yes_pct") is None and _b.get("kalshi_yes_at_flag") is not None:
        _b["closing_yes_pct"] = _b["kalshi_yes_at_flag"]
        _backfilled = True
    if _b.get("clv") is None:
        _b["clv"] = 0.0
        _backfilled = True
    if "closing_pin_pct" not in _b:
        _b["closing_pin_pct"] = None
        _backfilled = True
    if "clv_source" not in _b:
        # Infer source from existing data
        if _b.get("closing_pin_pct") is not None:
            _b["clv_source"] = "pin"
        elif _b.get("clv", 0.0) != 0.0:
            _b["clv_source"] = "kalshi"
        else:
            _b["clv_source"] = "none"
        _backfilled = True
    # Upgrade "none" bets that have pin_prob_at_flag: use it as the best available
    # Pinnacle proxy (better than Kalshi drift or missing data).
    if _b.get("clv_source") == "none" and _b.get("pin_prob_at_flag") is not None:
        entry_k = (_b.get("kalshi_price") or 0) * 100
        if entry_k:
            _b["clv"] = round(_b["pin_prob_at_flag"] - entry_k, 1)
            _b["clv_source"] = "pin_entry"
            _b["closing_pin_pct"] = _b["pin_prob_at_flag"]
            _backfilled = True
if _backfilled:
    _save_bets(_bets)
    print(f"  Backfilled CLV fields on {len(_bets)} bet(s)")

# --- One-time data corrections for known bad values ---
_data_fixed = False

# DET@ORL Game 4: bet was pre-game (flagged 5:11 PM ET, tipoff ~7:30 PM ET).
# Was incorrectly purged. NO won 182 vs 214.5. Restore to Railway volume if missing.
_detorl_id = "KXNBATOTAL-26APR27DETORL-214|NO"
if not any(b.get("id") == _detorl_id for b in _bets):
    _bets.append({
        "id": _detorl_id,
        "ticker": "KXNBATOTAL-26APR27DETORL-214",
        "matchup": "Detroit Pistons @ Orlando Magic",
        "title": "Detroit @ Orlando Total Points (>214.5)",
        "side": "NO",
        "mkt_type": "total",
        "edge_pct": 6.8,
        "kalshi_price": 0.43,
        "kalshi_yes_at_flag": 57.0,
        "pin_prob_at_flag": 49.8,
        "flagged_at": "2026-04-27T21:11:00+00:00",
        "status": "won",
        "resolved_at": "2026-04-28T03:05:42+00:00",
        "resolved_by": "kalshi",
        "pnl": 50.4,
        "paper_stake": 38.02,
        "paper_pnl": 50.4,
        "kelly_bet_pct": 2.982,
        "kelly_bet_dollars": 38.02,
        "kelly_pnl": 0.02982,
        "kelly_pnl_pct": 2.982,
        "kelly_pnl_dollars": 50.4,
        "clv_mult_applied": 1.0,
        "closing_yes_pct": None,
        "clv": 0.0,
        "closing_pin_pct": None,
        "clv_source": "none",
        "_note": "kalshi_price ~0.43 estimated — REST API has no historical orderbook snapshots",
    })
    _data_fixed = True
    print("  Restored DET@ORL NO bet (pre-game find, NO won 182 vs 214.5)")

for _b in _bets:
    # NYY@TEX Apr 27: game was NYY 4 TEX 2 = 6 total, YES on >7.5 = LOST.
    # Kalshi ticker said APR28 (next day UTC) so auto-resolver never caught it.
    if _b.get("id") == "KXMLBTOTAL-26APR282005NYYTEX-8|YES" and _b.get("status") == "open":
        stake = _b.get("paper_stake", 13.44)
        kpct  = _b.get("kelly_bet_pct", 1.127)
        kdol  = _b.get("kelly_bet_dollars", 11.27)
        _b["status"]            = "lost"
        _b["resolved_at"]       = "2026-04-28T03:00:00+00:00"
        _b["resolved_by"]       = "manual"
        _b["pnl"]               = round(-stake, 2)
        _b["paper_pnl"]         = round(-stake, 2)
        _b["kelly_pnl"]         = round(-kpct / 100, 5)
        _b["kelly_pnl_pct"]     = round(-kpct, 3)
        _b["kelly_pnl_dollars"] = round(-kdol, 2)
        _b["_note"]             = "Resolved manually: Apr 27 NYY 4 TEX 2 = 6 total, under 7.5. Ticker APR28 = UTC date mismatch, auto-resolver missed it."
        _data_fixed = True
        print("  Resolved NYY@TEX YES as LOST (Apr 27 game: 6 total vs 7.5 line)")

# LAA@CWS Apr 27: 2-5 = 7 total. YES on >9.5 lost.
# CHC@SD Apr 28: total over 7.5. NO (under) lost.
# MIN@DEN Apr 27: DEN 125, MIN 113 = 238 total. NO on >222.5 lost.
_late_losses = {
    "KXMLBTOTAL-26APR271940LAACWS-10|YES": ("2026-04-28T04:00:00+00:00", "LAA 2 CWS 5 = 7 total, YES on >9.5 lost"),
    "KXMLBTOTAL-26APR282140CHCSD-8|NO":    ("2026-04-29T05:00:00+00:00", "CHC@SD total over 7.5, NO (under) lost"),
    "KXNBATOTAL-26APR27MINDEN-223|NO":     ("2026-04-28T03:30:00+00:00", "DEN 125 MIN 113 = 238 total, NO on >222.5 lost"),
}
for _b in _bets:
    _ll = _late_losses.get(_b.get("id",""))
    if _ll and _b.get("status") == "open":
        _rat, _note = _ll
        _ps  = _b.get("paper_stake", 0)
        _kp  = _b.get("kelly_bet_pct", 0)
        _kd  = _b.get("kelly_bet_dollars", 0)
        _b["status"]             = "lost"
        _b["resolved_at"]        = _rat
        _b["resolved_by"]        = "manual"
        _b["pnl"]               = round(-_ps, 2)
        _b["paper_pnl"]         = round(-_ps, 2)
        _b["kelly_pnl"]         = round(-_kp / 100, 5)
        _b["kelly_pnl_pct"]     = round(-_kp, 3)
        _b["kelly_pnl_dollars"] = round(-_kd, 2)
        _b["_note"]             = _note
        _data_fixed = True
        print(f"  Resolved {_b['id']} as LOST")

# Donovan Mitchell NO: TOR@CLE Apr 29, under 3.5 assists → NO won.
# NBA props were eliminated so Kalshi won't auto-resolve; manual fix required.
_mitchell_id = "KXNBAAST-26APR29TORCLE-CLEDMITCHELL45-4|NO"
for _b in _bets:
    if _b.get("id") == _mitchell_id and _b.get("status") == "open":
        _ps = _b.get("paper_stake", 59.6)
        _k  = _b.get("kalshi_price", 0.31)
        _kd = _b.get("kelly_bet_dollars", 50.0)
        _kp = _b.get("kelly_bet_pct", 5.0)
        _b["status"]             = "won"
        _b["resolved_at"]        = "2026-04-30T03:00:00+00:00"
        _b["resolved_by"]        = "manual"
        _b["pnl"]               = round(_ps * (1 - _k) / _k, 2)
        _b["paper_pnl"]         = round(_ps * (1 - _k) / _k, 2)
        _b["kelly_pnl"]         = round(_kp * (1 - _k) / _k / 100, 5)
        _b["kelly_pnl_pct"]     = round(_kp * (1 - _k) / _k, 3)
        _b["kelly_pnl_dollars"] = round(_kd * (1 - _k) / _k, 2)
        _b["_note"]             = "Resolved manually: TOR@CLE Apr 29, Mitchell under 3.5 assists. NO won."
        _data_fixed = True
        print("  Resolved Mitchell NO as WON (under 3.5 assists TOR@CLE Apr 29)")

# --- 2026-07-14: three Strikeout bets that Kalshi settled with result="scalar"
#     (not yes/no) were booked as LOSSES by the pre-void-fix resolver (which
#     treated any non-yes/no result as a loss). Confirmed mis-bookings by the
#     Strikeout settlement audit; the void-fix shipped earlier today now handles
#     this class going forward, but these three settled before it went live.
#     User-authorized retroactive correction (explicit override of the usual
#     freeze-settled-bets rule for this specific bug): re-log as VOID — no
#     win/loss, no P&L, stake freed — matching the forward void-fix's fields.
#     Idempotent: the status=="lost" gate stops it re-firing once voided.
_scalar_void_ids = {
    "KXMLBKS-26JUN211420TORCHC-CHCSIMANAGA18-5|NO",
    "KXMLBKS-26JUN171845TORBOS-TORMSCHERZER31-4|YES",
    "KXMLBKS-26JUN141340DETCLE-CLEGWILLIAMS32-8|YES",
}
for _b in _bets:
    if _b.get("id") in _scalar_void_ids and _b.get("status") == "lost":
        _b["status"]      = "void"
        _b["resolved_by"] = "kalshi_void"
        _b["pnl"]         = 0.0
        _b["paper_pnl"]   = 0.0
        _b["void_result"] = "scalar"
        _b["_note"]       = "Retroactive void 2026-07-14: Kalshi result=scalar, mis-booked as loss by the pre-void-fix resolver."
        _data_fixed = True
        print(f"  Voided scalar-settled bet {_b['id']} (was lost → void, stake freed)")

for _b in _bets:
    # TB @ PIT: paper_pnl was set incorrectly via manual_correction
    if _b.get("id") == "KXMLBTOTAL-26APR181605TBPIT-8|YES" and _b.get("paper_pnl") != 25.03:
        _b["paper_pnl"] = 25.03
        _b["pnl"]       = 25.03
        _data_fixed = True
    # Spurs @ Blazers: CLV was calculated from in-game 4¢ price (-42.0 → +3.1 via pin_entry)
    if _b.get("id") == "KXNBATOTAL-26APR26SASPOR-218|YES":
        if _b.get("clv") != 3.1:
            _b["clv"]             = 3.1
            _b["clv_source"]      = "pin_entry"
            _b["closing_pin_pct"] = 49.1
            _data_fixed = True
    # Marcus Smart: closing_yes_pct was in-game (88¢), CLV -33.0 → +4.8 via pin_entry
    if _b.get("id") == "KXNBAAST-26APR26LALHOU-LALMSMART36-5|NO":
        if _b.get("clv") != 4.8:
            _b["closing_yes_pct"] = 55.0   # reset to entry (true pre-game close unknown)
            _b["clv"]             = 4.8
            _b["clv_source"]      = "pin_entry"
            _b["closing_pin_pct"] = 49.8
            _data_fixed = True
    # NYY @ HOU: had pin_prob_at_flag but used Kalshi drift (-1.0 → +7.8 via pin_entry)
    if _b.get("id") == "KXMLBTOTAL-26APR242010NYYHOU-9|NO":
        if _b.get("clv") != 7.8:
            _b["clv"]             = 7.8
            _b["clv_source"]      = "pin_entry"
            _b["closing_pin_pct"] = 52.8
            _data_fixed = True
    # LAD @ SF: had pin_prob_at_flag but used Kalshi drift (-1.0 → +8.1 via pin_entry)
    if _b.get("id") == "KXMLBTOTAL-26APR231545LADSF-7|NO":
        if _b.get("clv") != 8.1:
            _b["clv"]             = 8.1
            _b["clv_source"]      = "pin_entry"
            _b["closing_pin_pct"] = 49.1
            _data_fixed = True

# --- Kalshi-to-Kalshi CLV: 6 early spread bets (Apr 3–4) where closing_yes
#     was a real capture (differs from entry). No Pinnacle data available.
_kalshi_clv_map = {
    "KXMLBSPREAD-26APR042105NYMSF-SF2|NO":   (70.0, 66.0),
    "KXMLBSPREAD-26APR042138SEALAA-LAA2|NO": (76.0, 75.0),
    "KXMLBSPREAD-26APR041905MIANYY-MIA2|NO": (75.0, 79.0),
    "KXMLBSPREAD-26APR041610SDBOS-SD3|NO":   (79.0, 77.0),
    "KXMLBSPREAD-26APR041610SDBOS-SD4|NO":   (86.0, 84.0),
    "KXMLBSPREAD-26APR041310STLDET-STL4|NO": (87.0, 84.0),
}
for _b in _bets:
    _pair = _kalshi_clv_map.get(_b.get("id", ""))
    if _pair and _b.get("clv_source") == "none":
        _ey, _cy = _pair
        _b["clv"]        = round(_ey - _cy, 1)   # all NO bets: entry_yes - close_yes
        _b["clv_source"] = "kalshi"
        _data_fixed = True

# --- WNBA CLV bug retroactive correction (2026-07-17) ---
# closing_yes_pct was captured from LIVE in-game Kalshi prices, not a real
# pre-game closing line, because WNBA tickers don't encode start time and
# game_time was stored as None on every WNBA bet — this silently broke the
# CLV freeze-trigger (see _capture_clv_prices / commence_time root-cause fix,
# same commit). Re-derived from Kalshi's own 1-min candlestick history: the
# last stable pre-tipoff price immediately before the in-game price break.
# WSHTOR verified against the real commence_time from the Odds API (23:02:59Z
# — matches the break starting 23:04:00Z exactly); LAATL's date fell outside
# the Odds API's lookback window, so it's confirmed via the price-behavior
# regime change itself (flat ~52-56c through 23:07, breaks at 23:12). The true
# PINNACLE closing value was never captured for either bet (same root-cause
# bug, Pinnacle side) and is NOT recoverable — the Odds API has no historical-
# odds endpoint — so CLV is recomputed Kalshi-only (entry vs corrected close,
# same instrument); clv_source relabeled "kalshi" (was misleadingly "pin").
# Both bets side=NO: clv = entry_yes - close_yes. Shadow bets, $0 staked —
# correction affects the CLV evidence pool only, not P&L.
_wnba_clv_fix = {
    # id: (corrected closing_yes_pct, corrected clv)
    "KXWNBATOTAL-26JUL14WSHTOR-171|NO": (54.0, 1.0),   # was 12.0 / +43.0 (in-game collapse)
    "KXWNBATOTAL-26JUL13LAATL-180|NO":  (55.0, 0.0),   # was 90.0 / -35.0 (in-game spike)
}
for _b in _bets:
    _fix = _wnba_clv_fix.get(_b.get("id", ""))
    if _fix and _b.get("clv") != _fix[1]:
        _cy, _clv = _fix
        _ek = (_b.get("kalshi_price") or 0) * 100
        _b["closing_yes_pct"] = _cy
        _b["clv"]             = _clv
        _b["clv_pct"]         = round((_clv / _ek) * 100, 2) if _ek else None
        _b["clv_source"]      = "kalshi"
        _b["_note"]           = ("Retroactive correction 2026-07-17: closing_yes_pct was an "
                                  "in-game price (CLV freeze-trigger broken by missing "
                                  "game_time), re-derived from Kalshi candlestick history at "
                                  "the true pre-tipoff price.")
        _data_fixed = True
        print(f"  Corrected WNBA CLV bug: {_b['id']} closing_yes_pct -> {_cy}, clv -> {_clv:+.1f}")

# --- Systemic fix: upgrade clv_source="kalshi" → "pin_entry" for any bet
#     that has pin_prob_at_flag but no true Pinnacle close captured yet ---
for _b in _bets:
    if (_b.get("clv_source") == "kalshi"
            and _b.get("pin_prob_at_flag") is not None
            and _b.get("closing_pin_pct") is None):
        _ek = (_b.get("kalshi_price") or 0) * 100
        if _ek:
            _b["clv"]             = round(_b["pin_prob_at_flag"] - _ek, 1)
            _b["clv_source"]      = "pin_entry"
            _b["closing_pin_pct"] = _b["pin_prob_at_flag"]
            _data_fixed = True

# Fix: Mark total bets whose CLV used wrong Pinnacle game (UTC/ET date collision pre-fix).
#      clv_source="pin" totals flagged before 2026-05-20 had 27% win rate — wrong Pinnacle
#      game matched due to date collision bug (fixed 2026-05-20). Only applies to pre-fix bets.
for _b in _bets:
    if ("TOTAL" in _b.get("ticker", "") and _b.get("clv_source") == "pin"
            and _b.get("flagged_at", "9999") < "2026-05-20"):
        _b["clv_source"] = "corrupted_utc"
        _data_fixed = True
# Restore post-fix total bets wrongly marked corrupted_utc (missing date guard before this fix)
for _b in _bets:
    if (_b.get("clv_source") == "corrupted_utc"
            and "TOTAL" in _b.get("ticker", "")
            and _b.get("flagged_at", "") >= "2026-05-20"):
        _b["clv_source"] = "pin"
        _data_fixed = True

# Fix: Remove bets with wrong Pinnacle game match (ticker mismatch → fake edge)
_bad_match_ids = {
    "KXMLBTOTAL-26MAY152140SFATH-8|NO",            # SF@ATH matched to SF@LAD Pinnacle data → 12.1% fake edge
    "KXMLBTOTAL-26MAY152138LADLAA-8|NO",            # LAD@LAA matched to SF@LAD Pinnacle data
    "KXMLBSPREAD-26MAY152138LADLAA-LAD2|NO",        # LAD@LAA spread matched to SF@LAD
    "KXMLBKS-26MAY192140LADSD-SDGCANNING17-6|YES",  # Canning ghost edge: Pinnacle "over 4.5 Ks" (P(X≥5)) matched to Kalshi "6+" (P(X≥6)) — line mismatch int(4.5)=4 ≠ kalshi_thresh=5
    "KXMLBTOTAL-26MAY202040LADSD-9|YES",             # Suspected floor_strike mismatch: scanner fair=46% but Pinnacle over 8.5 = +151 (~40%) — quarantined pending total-diag log verification
    "KXMLBTB-26JUL012140SFAZ-AZKMARTE4-2|NO",        # Stale Pinnacle line: scanner cached NO=63.9% but live Pinnacle=50.2% (Kalshi 53c → actually -EV). Fake 8.4% edge; kept re-flagging from stale prop cache. Permanently suppressed.
    "KXMLBTB-26JUL071840ATHDET-ATHMMUNCY3-2|YES",    # Player-name collision: two real players named "Max Muncy" (Athletics infielder, Dodgers 3B/1B) both scanned same day for batter_total_bases. build_all_player_props() keys player_lookup by name only (no team) and overwrites on collision (kalshi_ev_scanner.py _norm_player/line ~2331); target_events sorted by commence_time put the earlier-starting ATH game first, so the later-processed LAD Muncy's Pinnacle/DK line likely won the shared key. Same ATH-matched-to-LAD-data failure mode as the SF@ATH entry above. Compounded by MLB_ABBR missing an "ATH" entry (only has "OAK") — Athletics team-name resolution is broken on the backend post-2025 rebrand, weakening the needed_teams game filter for this team specifically. 9.1% edge, lost. Permanently suppressed pending a team-aware player-matching fix.
    "KXMLBGAME-26JUL302140SFSD-SF|YES",              # Phantom moneyline edge from the same-first-word team misparse (SF vs SD both "San"): the Giants market was tagged with San Diego's 59.3% favorite prob (Giants were a +141 underdog, true fair ~40.7%), manufacturing a ~14% edge vs Kalshi's correct 42c. Root cause fixed in kalshi_ev_scanner.py _parse_moneyline_team (bidirectional city-in-name match), commit 663e6cd; this removes the open bug-artifact bet it had already logged. Won't re-flag — SF now prices at ~0.41, no edge.
    "KXMLBKS-26AUG042140SDAZ-AZERODRIGUEZ57-6|YES",  # Phantom strikeout edge from cross-game name collision (2026-08-04): Eduardo Rodriguez (AZ, SD@AZ) was absent from the Pinnacle index, so _find_player_in_title's surname fallback borrowed Grayson Rodriguez's (BAL) "over 5.5" line → fake fair 41.0% vs Kalshi's correct 25c (Eduardo's true 6+ ≈ 25%, his real line is over 3.5) → bogus +13.2% edge. Verified against the Odds API. Root cause fixed in kalshi_ev_scanner.py: game/team-match guard in scan_player_props + surname-ambiguity refuse in _find_player_in_title + STRIKEOUT_MAX_EDGE 8% cap. Removes the open artifact bet; won't re-flag.
    "KXNBAREB-26NOV22OKCMIA-MIADMITCHELL2-4|YES",    # Same-game same-surname collision (2026-11-22): Pinnacle's NBA rebounds list had only Ajay Mitchell (OKC), so the surname fallback priced Davion Mitchell (MIA, same game, passes the game/team guard) off Ajay's 4.5 line. Davion's real line is ~2.5; Kalshi's 36c for 4+ was right. Fake +13.2% (16.2 raw) edge, auto-shadowed by the 7pp gate. Fixed in _find_player_in_title (_first_name_contradicts); removes the open $0 artifact bet.
}
_bets = [_b for _b in _bets if _b.get("id") not in _bad_match_ids]
_data_fixed = True

# Fix: ATL@SEA May 6 game was incorrectly marked correlated with May 5 game.
# Same matchup/type/side but different days — not correlated.
_atlsea_may6_id = "KXMLBTOTAL-26MAY061610ATLSEA-9|YES"
for _b in _bets:
    if _b.get("id") == _atlsea_may6_id and _b.get("correlated") is True:
        _b["correlated"] = False
        _data_fixed = True

# Fix: Francisco Alvarez TB (Jun 22) was falsely marked correlated by a shadow
# HR bet that claimed its slot — before the shadow-slot fix shipped. It's the
# only real Alvarez position that day, so it should count. Stake/pnl already
# computed; just clear the flag.
_falsecorr_id = "KXMLBTB-26JUN221910CHCNYM-NYMFALVAREZ4-2|YES"
for _b in _bets:
    if _b.get("id") == _falsecorr_id and _b.get("correlated") is True:
        _b["correlated"] = False
        _data_fixed = True

# Fix: Grant Holmes 5+ Ks (Jul 8) — NO flagged 14:33 UTC was kept live and the
# later YES (flagged 19:55 UTC, same exact ticker/line) was marked correlated —
# backwards. Pinnacle moved from 51.3% to 56.9% between the two flags, i.e. the
# sharp market reversed toward YES; the NO bet's rationale was stale by the time
# YES was flagged. Per the same-ticker-opposite-side reversal rule (now applied
# going forward in _add_new_bets), demote the stale NO and promote the fresh YES.
_gholmes_stale_id     = "KXMLBKS-26JUL081840ATLPIT-ATLGHOLMES66-5|NO"
_gholmes_fresh_id     = "KXMLBKS-26JUL081840ATLPIT-ATLGHOLMES66-5|YES"
for _b in _bets:
    if _b.get("id") == _gholmes_stale_id and not _b.get("correlated"):
        _b["correlated"] = True
        _b["correlation_reason"] = "Superseded by opposite-side edge on the same market — Pinnacle reversed toward YES after this bet was flagged"
        _data_fixed = True
    if _b.get("id") == _gholmes_fresh_id and _b.get("correlated"):
        _b["correlated"] = False
        _b.pop("correlation_reason", None)
        _data_fixed = True

# Fix: Tarik Skubal 9+ Ks (Jul 18) — same bug that hit Grant Holmes above, same
# root cause: the reversal logic in _add_new_bets() correctly demoted the stale
# NO (flagged 15:02 UTC) and promoted the fresh YES (flagged 17:52 UTC, Pinnacle
# moved 42.1%->49.2% toward YES between flags), but a server restart re-ran the
# "highest Kalshi price wins" open-bet dedup block below, which has no awareness
# of the reversal and flipped it back (NO was priced higher, 53c vs 45c). Root
# cause fixed below (that block now skips bets a reversal already decided); this
# restores the two open Skubal bets to the reversal logic's original call.
_skubal_stale_id = "KXMLBKS-26JUL182207DETLAA-DETTSKUBAL29-9|NO"
_skubal_fresh_id  = "KXMLBKS-26JUL182207DETLAA-DETTSKUBAL29-9|YES"
for _b in _bets:
    if _b.get("id") == _skubal_stale_id and not _b.get("correlated"):
        _b["correlated"] = True
        _b["correlation_reason"] = "Superseded by opposite-side edge on the same market — Pinnacle reversed toward YES after this bet was flagged"
        _data_fixed = True
    if _b.get("id") == _skubal_fresh_id and _b.get("correlated"):
        _b["correlated"] = False
        _b.pop("correlation_reason", None)
        _data_fixed = True

# Fix: duplicate Braves moneyline (Jul 29) — the ATL@NYM game-1 moneyline was
# logged twice as the SAME position: YES on the -ATL market (4.5%) and NO on the
# -NYM market (2.7%). In a 2-way market those are identical ("Braves win"). Dedup
# missed it (keyed on side, and shadow bets skip the correlation slot); fixed
# going forward in _best_edge_per_game + _add_new_bets (one moneyline bet per
# game). Keep the higher-edge ATL-YES; mark the NYM-NO duplicate correlated so it
# drops out of every count. Both are settled shadow losses — win/loss/PnL frozen,
# this only de-duplicates the ledger.
for _b in _bets:
    if (_b.get("ticker") == "KXMLBGAME-26JUL291310ATLNYM-NYM"
            and _b.get("side") == "NO" and not _b.get("correlated")):
        _b["correlated"] = True
        _b["correlation_reason"] = ("Duplicate of the ATL-YES moneyline on the same 2-way game "
                                    "(YES-on-ATL == NO-on-NYM); de-duplicated 2026-07-29")
        _data_fixed = True

# Fix: Jesús Luzardo 7+ Ks (Jul 18) — ticker-encoded game time (20:05 UTC) was
# a full hour later than the real MLB-scheduled start (19:05 UTC, verified
# against statsapi.mlb.com's own game feed). The CLV freeze mechanism trusts
# the ticker time as its "stop treating this as pre-game" boundary, so it kept
# polling and overwriting closing_yes_pct for an extra hour into the actual
# live game before finally freezing at 20:05 UTC — the previously-recorded
# close (75c) is real Kalshi price data, but it reflects the market reacting
# to Luzardo's actual in-game strikeouts, not a genuine pre-game closing line.
# Corrected (not just excluded) using Kalshi's own public candlestick history
# for this settled market: price was flat in the 53-55c band the entire
# pre-game window, sitting at yes_ask=53c (bid=52c) right at the REAL game
# start (19:05 UTC) — essentially unchanged from the 53c entry. Live-game
# volatility (52->38->75c on heavy volume) only starts after 19:11 UTC,
# confirming the 75c figure was captured well into the game. Scoped
# 2026-07-19 across all 181 settled MLB prop bets with a parseable ticker
# time: this is the only one with a >=15min ticker-vs-real-schedule mismatch
# (one other candidate, JR Ritchie, was a false positive from a doubleheader
# disambiguation bug in the scoping script itself) — isolated, not systemic.
# Win/loss and P&L untouched (correctly won, +$10.79); only closing_yes_pct
# and the derived true-CLV figure needed correcting. closing_pin_pct is left
# as-is (57.1, the last legitimate pre-game Pinnacle reading) — no verified
# historical Pinnacle price exists to improve on it the way Kalshi's
# candlesticks did for the Kalshi side.
_luzardo_fix_id = "KXMLBKS-26JUL181605NYMPHI-PHIJLUZARDO44-7|YES"
for _b in _bets:
    if _b.get("id") == _luzardo_fix_id and _b.get("closing_yes_pct") != 53.0:
        _b["clv_source"] = "pin"
        _b["closing_yes_pct"] = 53.0   # verified via Kalshi candlesticks: yes_ask at 19:05 UTC (real game start)
        _data_fixed = True

# Fix: Josh Lowe 2+ TB (Jul 8), still open at deploy time — resize to the new
# TB_HIGH_EDGE_CAP (1.5%) now that the high-edge TB cap has shipped. Was staked
# at the general 3% cap ($24.64 off a lower live balance); recomputed here on
# the flat PAPER_START_BALANCE basis used by the resize convention below.
_jlowe_id = "KXMLBTB-26JUL082005LAATEX-LAAJLOWE3-2|YES"
for _b in _bets:
    if _b.get("id") == _jlowe_id and _b.get("status") == "open" and _b.get("paper_stake", 0) != 15.0:
        _b["paper_stake"] = 15.0
        _data_fixed = True

# Fix: Davis Martin 16+ Outs (Aug 9), still open at deploy time — shadow it
# under the new OUTS_HIGH_EDGE_THRESHOLD now that the cap has shipped. This is
# the exact bet that prompted the fix: 8.5% raw edge, nearly double every other
# Pitcher Outs bet seen so far (cluster sits at 4.0-4.8%). Was staked $34.72 at
# the general 3% cap before the guard existed.
_dmartin_id = "KXMLBOUTS-26AUG091410CLECWS-CWSDMARTIN65-16|YES"
for _b in _bets:
    if _b.get("id") == _dmartin_id and _b.get("status") == "open" and not _b.get("shadow"):
        _b["shadow"]      = True
        _b["paper_stake"] = 0.0
        _data_fixed = True

# Fix: Retroactively mark all KXMLBHR bets logged before shadow mode was added
# (2026-06-17) as shadow and zero their stakes/pnl so they don't drag Kelly P&L.
for _b in _bets:
    if _b.get("ticker", "").upper().startswith("KXMLBHR") and not _b.get("shadow"):
        _b["shadow"]      = True
        _b["paper_stake"] = 0.0
        if _b.get("status") in ("won", "lost"):
            _b["paper_pnl"] = 0.0
        _data_fixed = True
        print(f"  Shadow-backfill: zeroed stake/pnl on {_b.get('id','?')}")

# WNBA reconcile 2026-07-22: only EXTRAPOLATED props run hypothetical shadow;
# exact-match props + game lines fund normally. Fix any OPEN WNBA bet mis-flagged
# by the earlier blanket shadow — extrapolated ones stay shadow ($0), exact-match
# ones get un-shadowed and a real stake restored. OPEN ONLY (settled = freeze).
for _b in _bets:
    if not _b.get("ticker", "").upper().startswith("KXWNBA") or _b.get("status") != "open":
        continue
    if _wnba_hypo(_b):
        if not _b.get("shadow") or (_b.get("paper_stake") or 0) != 0:
            _b["shadow"] = True; _b["paper_stake"] = 0.0; _data_fixed = True
            print(f"  WNBA extrapolated → hypothetical shadow: {_b.get('id','?')}")
    elif _b.get("shadow") or (_b.get("paper_stake") or 0) == 0:
        # exact-match prop / game line → fund; restore a stake if the blanket shadow zeroed it
        _e = (_b.get("edge_pct") or 0) / 100.0
        _k = _b.get("kalshi_price") or 0
        if _k and 0 < _k < 1 and _e > 0:
            _b["paper_stake"] = round(min(_e / (1 - _k) * PAPER_KELLY_FRACTION,
                                          PAPER_KELLY_CAP) * PAPER_START_BALANCE, 2)
        _b["shadow"] = False; _data_fixed = True
        print(f"  WNBA exact-match → funded: {_b.get('id','?')} stake ${_b.get('paper_stake',0):.2f}")

# EXPLICIT FREEZE EXCEPTION (2026-07-29, user-directed). The Sandy Alcantara
# pitcher-outs bet was flagged $0 shadow ONLY because KXMLBOUTS was briefly in
# SHADOW_MARKETS — a classification the user never requested (it was my call when
# I added pitcher_outs, reversed the same session). It settled WON before the
# reversal. The user explicitly directed funding it as a logged exception ("was
# never supposed to be shadow") — an outcome-independent misclassification fix,
# not a cherry-pick. This is a DELIBERATE, one-off override of freeze-settled-bets
# (which otherwise stands: no other settled bet is ever retroactively re-staked).
# Reconstructed on the standard flat-$1000 / quarter-Kelly / 3%-cap correction
# basis (matches the bet's stamped kelly_fraction_applied 0.25): edge 5.1% @ 0.37
# → stake $20.24; won → pnl +$34.46. Idempotent (guarded on shadow still True).
_alcantara_outs_id = "KXMLBOUTS-26JUL281840PHIMIA-MIASALCANTARA22-19|YES"
for _b in _bets:
    if _b.get("id") == _alcantara_outs_id and _b.get("shadow"):
        _e = (_b.get("edge_pct") or 0) / 100.0
        _k = _b.get("kalshi_price") or 0
        if 0 < _k < 1 and _e > 0:
            _stake = round(min(_e / (1 - _k) * PAPER_KELLY_FRACTION,
                               PAPER_KELLY_CAP) * PAPER_START_BALANCE, 2)
            if _b.get("status") == "won":
                _pnl = round(_stake * (1 - _k) / _k, 2)
            elif _b.get("status") == "lost":
                _pnl = round(-_stake, 2)
            else:
                _pnl = _b.get("pnl")
            _b["paper_stake"]      = _stake
            _b["shadow"]           = False
            _b["pnl"]              = _pnl
            _b["paper_pnl"]        = _pnl
            _b["freeze_exception"] = "unshadow_20260729_user_directed"
            _data_fixed = True
            print(f"  FREEZE EXCEPTION (user-directed): funded Alcantara pitcher-outs "
                  f"— stake ${_stake:.2f}, pnl ${_pnl:+.2f} (was $0 shadow)")

# EXPLICIT FREEZE EXCEPTION #2 (2026-08-31, user-directed). Ethan Pecko's
# pitcher-outs bet (7.5% raw edge) auto-shadowed on OUTS_HIGH_EDGE_THRESHOLD
# (>=7.0pp raw) -- the same guard built after Davis Martin's 8.5% outlier.
# Investigated before knowing the outcome (game was live, Pecko at 12/15 outs,
# genuinely undecided) rather than after: correct threshold match (floor_strike
# 14.5 == pin_line_at_flag), THREE independent books agreeing (books_used:
# fanduel+draftkings+pinnacle, not a lone Pinnacle anomaly), and a completely
# normal start (4 clean innings, no early exit) -- none of the red flags Davis
# Martin had. The user directed funding it as a case-by-case override of the
# high-edge gate, not a change to the gate itself (OUTS_HIGH_EDGE_THRESHOLD
# stays 7.0 -- this doesn't touch it), AND directed half-Kelly (0.5) rather
# than the quarter-Kelly this bet originally stamped (0.25).
#
# CORRECTED 2026-09-01 (user call: "apply the same logic as anyone else"):
# the first pass of this exception computed stake as fraction-and-cap only
# (edge/(1-k) * 0.5, capped at 3%) and got $30.00/+$32.50 -- but every other
# bet's sizing also multiplies in time_mult_applied and clv_mult_applied, and
# this bet's own stamped clv_mult_applied is 0.5 (the current Pitcher Outs
# calibration bucket's CLV-confidence discount -- a market-wide adjustment
# from the bucket's own recent record, not anything specific to Pecko).
# Skipping that factor was the inconsistency, not the 2.5%/$25 kelly_bet_pct
# reading it was flagged against -- that number was already right. With
# time_mult_applied (1.0) and clv_mult_applied (0.5) included: edge 5.2% @
# 0.48 * half-Kelly * 1.0 * 0.5 = 2.5% (well under the 3% cap, not hitting
# it) -> stake $25.00; won -> pnl +$27.08. Matches kelly_bet_dollars/
# kelly_pnl_dollars exactly, which is the actual bar for "same logic as
# anyone else" -- those were never wrong, only paper_stake/pnl were.
#
# freeze_exception is also read by _std_kelly_frac() as a bypass for the
# TB/Outs high-edge zero-out, so the Kelly-P&L readouts count this bet instead
# of silently re-deriving 0% from the raw edge alone -- setting shadow=False
# here isn't enough on its own, that function doesn't look at shadow at all.
# Idempotent (guarded on paper_stake != the corrected $25.00, not on shadow or
# kelly_fraction_applied -- both are already set from the first pass).
_pecko_outs_id = "KXMLBOUTS-26AUG301510HOUNYM-HOUEPECKO70-15|YES"
for _b in _bets:
    if _b.get("id") == _pecko_outs_id and _b.get("paper_stake") != 25.0:
        _e = (_b.get("edge_pct") or 0) / 100.0
        _k = _b.get("kalshi_price") or 0
        if 0 < _k < 1 and _e > 0:
            _tmult = _b.get("time_mult_applied", 1.0) or 1.0
            _cmult = _b.get("clv_mult_applied", 1.0) or 1.0
            _stake = round(min(_e / (1 - _k) * 0.5 * _tmult * _cmult,
                               PAPER_KELLY_CAP) * PAPER_START_BALANCE, 2)
            if _b.get("status") == "won":
                _pnl = round(_stake * (1 - _k) / _k, 2)
            elif _b.get("status") == "lost":
                _pnl = round(-_stake, 2)
            else:
                _pnl = _b.get("pnl")
            _b["paper_stake"]         = _stake
            _b["shadow"]              = False
            _b["pnl"]                 = _pnl
            _b["paper_pnl"]           = _pnl
            _b["kelly_fraction_applied"] = 0.5
            _b["kelly_cap_applied"]      = PAPER_KELLY_CAP
            _b["freeze_exception"]    = "unshadow_halfkelly_20260901_user_directed"
            _data_fixed = True
            print(f"  FREEZE EXCEPTION (user-directed): funded Pecko pitcher-outs at half-Kelly "
                  f"— stake ${_stake:.2f}, pnl ${_pnl:+.2f} (was $0 shadow)")

# EXPLICIT FREEZE EXCEPTION #3 (2026-12-20, user-directed): retro-fund past NBA props.
# The user directed funding EVERY past NBA prop bet that the current rules would have
# funded (exact-line + off-line, any rung) -- a deliberate, bulk override of
# freeze-settled-bets, knowingly applied to settled results (outcome-dependent: the
# user has seen the results). "Current rules" = what a new bet gets at creation:
# still shadow if sanity_shadow, or off-line with raw edge >= NBA_OFFLINE_HIGH_EDGE_THRESHOLD.
# One funded prop per player per game (earliest-flagged wins, matching the settled-bet
# live behavior); the others in that slot stay $0 shadow, not correlated -- set
# NBA_RETRO_ONE_PER_SLOT = False to fund every one of them instead. Sizing mirrors the
# Pecko exception: edge/(1-k) x kelly fraction x stamped time/clv mults, 3% cap, on the
# flat $1000 basis; pnl = stake*(1-k)/k if won, -stake if lost. Idempotent: guarded by
# the nba_retro_funded stamp, and a bet that fails a predicate is simply skipped again.
NBA_RETRO_ONE_PER_SLOT = True
_retro_slots_funded = set()
for _b in _bets:   # slots already holding a real (funded, non-correlated) NBA prop
    if (_is_nba_prop(_b) and not _b.get("shadow") and not _b.get("correlated")
            and (_b.get("paper_stake") or 0) > 0):
        _retro_slots_funded.add((_b.get("matchup", ""), _parse_ticker_date(_b.get("ticker", ""))))
_retro_n = 0
for _b in sorted((x for x in _bets if _is_nba_prop(x)), key=lambda x: x.get("flagged_at", "")):
    if (not _b.get("shadow") or _b.get("nba_retro_funded") or _b.get("correlated")
            or _b.get("clv_source") == "corrupted_utc" or _b.get("sanity_shadow")
            or _b.get("status") not in ("open", "won", "lost")):
        continue
    if _is_nba_offline(_b) and (_b.get("raw_edge_pct") or 0) >= NBA_OFFLINE_HIGH_EDGE_THRESHOLD:
        continue   # same high-edge gate a new bet faces
    _slot = (_b.get("matchup", ""), _parse_ticker_date(_b.get("ticker", "")))
    if NBA_RETRO_ONE_PER_SLOT and _slot in _retro_slots_funded:
        continue
    _e = (_b.get("edge_pct") or 0) / 100.0
    _k = _b.get("kalshi_price") or 0
    if not (0 < _k < 1 and _e > 0):
        continue
    _stake = round(min(_e / (1 - _k)
                       * (_b.get("kelly_fraction_applied") or PAPER_KELLY_FRACTION)
                       * (_b.get("time_mult_applied") or 1.0)
                       * (_b.get("clv_mult_applied") or 1.0),
                       (_b.get("kelly_cap_applied") or PAPER_KELLY_CAP)) * PAPER_START_BALANCE, 2)
    if _b.get("status") == "won":
        _pnl = round(_stake * (1 - _k) / _k, 2)
    elif _b.get("status") == "lost":
        _pnl = round(-_stake, 2)
    else:
        _pnl = _b.get("pnl")
    _b["paper_stake"]       = _stake
    _b["shadow"]            = False
    _b["pnl"]               = _pnl
    _b["paper_pnl"]         = _pnl
    _b["nba_retro_funded"]  = True
    _b["freeze_exception"]  = "unshadow_nba_20261220_user_directed"
    _retro_slots_funded.add(_slot)
    _retro_n += 1
    _data_fixed = True
    print(f"  FREEZE EXCEPTION (user-directed): retro-funded NBA prop {_b.get('id','?')} "
          f"[{_b.get('status')}] stake ${_stake:.2f} pnl {_pnl if _pnl is None else f'${_pnl:+.2f}'}")
if _retro_n:
    print(f"  NBA retro-funding: {_retro_n} past bets funded")

# Fix: bets silently halved by the retroactive-resize migration (now removed
# above). That migration was a one-time historical correction for the June
# 2026 time-Kelly-multiplier flip (_time_kelly_mult() -> flat 1.0x), but kept
# running on every restart and re-applied its OLD <4h-to-game 0.50x bracket to
# any bet without a _resize_version stamp -- which is every new bet, since
# creation never sets that field. Every deploy re-caught whatever had been
# flagged since the last one. Found by scanning the full book for stakes
# exactly half of what a 1.0x recompute gives for that bet's edge/price;
# excludes the 2026-07-08..10 Total Bases high-raw-edge bets, which were
# legitimately capped at 1.5% (not a bug) before being escalated to full
# shadow on 2026-07-10. 87 bets affected (85 settled + 2 caught mid-flight on
# the 2026-07-12 WNBA-fix deploys, already corrected once while open).
# Correcting these makes the paper track record $27.72 WORSE, not better --
# confirms this is a genuine bug fix, not outcome tuning.
_HALVED_BY_STALE_MIGRATION = {
    "KXMLBKS-26JUL011235CWSBAL-CWSNSCHULTZ75-4|NO": (8.47, -8.47),
    "KXMLBKS-26JUL011335DETNYY-DETTMELTON52-5|NO": (11.76, -11.76),
    "KXMLBKS-26JUL011915STLATL-STLMMCGREEVY36-4|YES": (12.08, -12.08),
    "KXMLBKS-26JUL012010CINMIL-MILSDROHAN73-5|NO": (12.9, -12.9),
    "KXMLBKS-26JUL012040MIACOL-COLKFREELAND21-5|YES": (9.38, 16.68),
    "KXMLBKS-26JUL031845PITWSH-PITMKELLER23-4|NO": (9.32, 13.41),
    "KXMLBKS-26JUL051400CWSCLE-CLETBIBEE28-5|NO": (10.42, 15.63),
    "KXMLBKS-26JUL061840NYYTB-NYYCSCHLITTLER31-7|YES": (10.16, 18.06),
    "KXMLBKS-26JUL061845HOUWSH-WSHMMIKOLAS36-3|NO": (10.32, -10.32),
    "KXMLBKS-26JUL072145TORSF-SFTMCDONALD72-5|YES": (17.91, -17.91),
    "KXMLBKS-26JUL081835CHCBAL-CHCCREA53-5|YES": (7.94, -7.94),
    "KXMLBKS-26JUL081840ATLPIT-ATLGHOLMES66-5|YES": (23.5, 23.5),
    "KXMLBKS-26JUL091235ATLPIT-PITMKELLER23-4|NO": (9.65, 12.79),
    "KXMLBKS-26JUL091410BOSCWS-CWSAKAY18-5|YES": (11.02, -11.02),
    "KXMLBKS-26JUL092145COLSF-COLRFELTNER18-5|YES": (8.33, -8.33),
    "KXMLBKS-26JUL111605NYYWSH-NYYCSCHLITTLER31-7|YES": (12.27, -12.27),
    "KXMLBKS-26JUL111610BOSNYM-NYMFPERALTA51-6|YES": (11.5, 11.5),
    "KXMLBKS-26JUL121335KCBAL-KCSLUGO67-5|YES": (11.5, 11.5),
    "KXMLBKS-26JUL121435HOUTEX-TEXMGORE1-5|YES": (10.5, None),
    "KXMLBKS-26JUN091835SEABAL-BALTROGERS28-6|YES": (12.93, -12.93),
    "KXMLBKS-26JUN102040CHCCOL-COLMLORENZEN24-4|YES": (11.06, 11.98),
    "KXMLBKS-26JUN121840MIAPIT-MIASALCANTARA22-5|NO": (15.43, -15.43),
    "KXMLBKS-26JUN121915ATLNYM-ATLSSTRIDER99-6|NO": (8.77, 11.63),
    "KXMLBKS-26JUN131507NYYTOR-NYYCSCHLITTLER31-6|YES": (8.62, 11.9),
    "KXMLBKS-26JUN131610DETCLE-DETTSKUBAL29-6|NO": (10.5, 10.5),
    "KXMLBKS-26JUN141337NYYTOR-NYYWWARREN98-5|YES": (13.02, -13.02),
    "KXMLBKS-26JUN141340DETCLE-CLEGWILLIAMS32-8|YES": (14.58, -14.58),
    "KXMLBKS-26JUN141410HOUKC-HOUSARRIGHETTI41-5|NO": (14.09, -14.09),
    "KXMLBKS-26JUN141410HOUKC-KCSKOLEK32-4|YES": (16.33, 15.69),
    "KXMLBKS-26JUN141920TEXBOS-BOSCEARLY71-6|YES": (14.06, -14.06),
    "KXMLBKS-26JUN161845TORBOS-BOSPTOLLE70-6|YES": (10.27, 13.07),
    "KXMLBKS-26JUN171845TORBOS-BOSJBENNETT64-4|YES": (11.25, 16.88),
    "KXMLBKS-26JUN171915SFATL-ATLJRITCHIE60-4|NO": (11.61, -11.61),
    "KXMLBKS-26JUN181410CLEMIL-MILSDROHAN73-6|YES": (10.1, -10.1),
    "KXMLBKS-26JUN181610BALSEA-BALSBAZ34-6|YES": (9.05, 12.5),
    "KXMLBKS-26JUN191840CWSDET-DETTSKUBAL29-7|NO": (11.73, -11.73),
    "KXMLBKS-26JUN192040PITCOL-COLKFREELAND21-5|YES": (13.71, 22.37),
    "KXMLBKS-26JUN211340CWSDET-DETKMONTERO54-4|YES": (17.0, -17.0),
    "KXMLBKS-26JUN211340SFMIA-MIARGUSTO65-4|YES": (13.3, 11.79),
    "KXMLBKS-26JUN211340SFMIA-SFLWEBB62-6|YES": (12.5, -12.5),
    "KXMLBKS-26JUN211340WSHTB-TBNMARTINEZ28-5|YES": (9.77, 17.37),
    "KXMLBKS-26JUN211410CLEHOU-CLESCECCONI44-5|YES": (10.32, -10.32),
    "KXMLBKS-26JUN211435SDTEX-TEXNEOVALDI17-6|NO": (12.04, -12.04),
    "KXMLBKS-26JUN241840KCTB-KCNCAMERON65-5|YES": (13.21, 14.9),
    "KXMLBKS-26JUN251235SEAPIT-PITBCHANDLER36-6|YES": (8.47, -8.47),
    "KXMLBKS-26JUN251235SEAPIT-SEABMILLER50-6|NO": (12.0, -12.0),
    "KXMLBKS-26JUN261910NYYBOS-BOSPTOLLE70-6|YES": (15.2, 15.82),
    "KXMLBKS-26JUN271507TEXTOR-TORDCEASE84-9|YES": (10.48, 17.1),
    "KXMLBKS-26JUN272040LADSD-LADYYAMAMOTO18-6|NO": (8.61, 13.47),
    "KXMLBKS-26JUN281340HOUDET-DETJFLAHERTY9-6|YES": (9.43, 10.63),
    "KXMLBKS-26JUN281340HOUDET-HOUHBROWN58-7|YES": (14.77, -14.77),
    "KXMLBKS-26JUN281410COLMIN-COLRFELTNER18-5|YES": (8.47, -8.47),
    "KXMLBKS-26JUN292005SDCHC-SDGCANNING17-4|NO": (13.93, 21.79),
    "KXMLBKS-26JUN301905DETNYY-NYYCSCHLITTLER31-8|YES": (9.65, -9.65),
    "KXMLBKS-26JUN302005SDCHC-SDJSEARS38-5|YES": (8.47, -8.47),
    "KXMLBKS-26JUN302140LAASEA-LAAJSORIANO59-6|NO": (13.94, -13.94),
    "KXMLBTB-26JUL011420SDCHC-CHCPCROWARMSTRONG4-2|YES": (14.58, 13.46),
    "KXMLBTB-26JUL021235PITPHI-PHITTURNER7-2|YES": (12.04, -12.04),
    "KXMLBTB-26JUL031605STLCHC-STLJWALKER18-2|NO": (22.96, -22.96),
    "KXMLBTB-26JUL032140MIAATH-MIAGCONINE18-2|YES": (14.06, -14.06),
    "KXMLBTB-26JUL041335MINNYY-NYYCBELLINGER35-2|YES": (11.36, 13.88),
    "KXMLBTB-26JUL051920SDLAD-LADMBETTS50-2|YES": (11.11, -11.11),
    "KXMLBTB-26JUL072210COLLAD-LADMMUNCY13-2|YES": (13.16, -13.16),
    "KXMLBTB-26JUL091335CHCBAL-CHCPCROWARMSTRONG4-2|NO": (15.22, -15.22),
    "KXMLBTB-26JUL121410ATHCWS-ATHCTHOMAS32-2|YES": (9.33, -9.33),
    "KXMLBTB-26JUN171240NYMCIN-NYMBBICHETTE19-2|YES": (11.0, 11.0),
    "KXMLBTB-26JUN171240NYMCIN-NYMMSEMIEN10-2|YES": (8.47, 12.19),
    "KXMLBTB-26JUN171240NYMCIN-NYMMVIENTOS27-2|YES": (9.32, -9.32),
    "KXMLBTB-26JUN171305KCWSH-KCBWITT7-2|YES": (10.64, -10.64),
    "KXMLBTB-26JUN181905CWSNYY-CWSJPEREZ70-2|YES": (24.63, -24.63),
    "KXMLBTB-26JUN192145MINAZ-AZJLAWLAR10-2|YES": (9.23, 17.14),
    "KXMLBTB-26JUN201335CINNYY-NYYPGOLDSCHMIDT48-2|YES": (11.79, 13.3),
    "KXMLBTB-26JUN202210BALLAD-LADFFREEMAN5-2|YES": (8.47, -8.47),
    "KXMLBTB-26JUN211435SDTEX-TEXJJUNG6-2|YES": (9.91, 13.69),
    "KXMLBTB-26JUN211920NYMPHI-PHIABOHM28-2|YES": (13.16, -13.16),
    "KXMLBTB-26JUN221910CHCNYM-NYMFALVAREZ4-2|YES": (18.65, 31.76),
    "KXMLBTB-26JUN222138BALLAA-BALCMAYO16-2|YES": (10.0, 15.0),
    "KXMLBTB-26JUN231607HOUTOR-HOUJALTUVE27-2|YES": (8.75, 13.12),
    "KXMLBTB-26JUN261907TEXTOR-TEXBNIMMO24-2|YES": (9.32, 13.41),
    "KXMLBTB-26JUN262015MIASTL-MIAGCONINE18-2|YES": (16.38, -16.38),
    "KXMLBTB-26JUN281340AZTB-AZIVARGAS6-2|YES": (20.29, -20.29),
    "KXMLBTB-26JUN281415MIASTL-MIAOLOPEZ6-2|YES": (12.02, -12.02),
    "KXMLBTB-26JUN292010MINHOU-HOUJALTUVE27-2|YES": (12.1, -12.1),
    "KXMLBTB-26JUN301915STLATL-ATLDBALDWIN30-2|YES": (12.05, -12.05),
    "KXMLBTB-26JUN302140LADATH-LADFFREEMAN5-2|NO": (14.89, -14.89),
    "KXMLBTOTAL-26JUN201610MILATL-8|YES": (9.38, -9.38),
    "KXMLBTOTAL-26JUN301905DETNYY-8|YES": (11.16, 14.2),
}

for _b in _bets:
    _fix = _HALVED_BY_STALE_MIGRATION.get(_b.get("id"))
    if _fix is None:
        continue
    _correct_stake, _correct_pnl = _fix
    if _b.get("paper_stake") == _correct_stake:
        continue   # already fixed in a previous deploy
    _b["paper_stake"] = _correct_stake
    if _correct_pnl is not None and _b.get("status") in ("won", "lost"):
        _b["pnl"]       = _correct_pnl
        _b["paper_pnl"] = _correct_pnl
    _data_fixed = True
    print(f"  Restored stake halved by stale resize migration: {_b['id']} -> ${_correct_stake}")

# ── Same-player dedup — SETTLED BETS ARE FROZEN ──────────────────────────────
# Settled bets keep the classification they had when recorded; we never rewrite
# history. New/open bets get the "most-probable line" rule at flag time (live
# pre-pass in _add_new_bets) and via the open-only pass below.
from collections import defaultdict as _dd_corr

# One-time revert: an earlier retroactive highest-price dedup had rewritten
# SETTLED same-player pairs, funding later losers over earlier winners. Restore
# them to the original live behavior — earliest-flagged funded, rest correlated.
_REVERT_VERSION = "v1_settled_dedup_revert"
if not any(_b.get("_settled_revert") == _REVERT_VERSION
           for _b in _bets if _b.get("status") in ("won", "lost")):
    _rv = _dd_corr(list)
    for _b in _bets:
        if (_b.get("mkt_type") != "prop" or _b.get("shadow")
                or _b.get("status") not in ("won", "lost")
                or _b.get("clv_source") == "corrupted_utc"):
            continue
        _rv[(_b.get("matchup", ""), _parse_ticker_date(_b.get("ticker", "")))].append(_b)
    _rev = 0
    for _grp in _rv.values():
        if len(_grp) < 2:
            continue
        _grp.sort(key=lambda x: x.get("flagged_at", ""))   # earliest flagged = funded
        if _grp[0].get("correlated"):
            _grp[0]["correlated"] = False; _rev += 1
        for _b in _grp[1:]:
            if not _b.get("correlated"):
                _b["correlated"] = True; _rev += 1
    for _b in _bets:
        if _b.get("status") in ("won", "lost"):
            _b["_settled_revert"] = _REVERT_VERSION
    if _rev:
        _data_fixed = True
        print(f"  Settled revert: restored {_rev} same-player bet(s) to original (first-flagged) classification")

# Ongoing: most-probable (highest price) line on OPEN bets only — settled frozen.
# Root-cause fix (2026-07-19): this block runs on every server restart and was
# silently overwriting decisions already made by the same-ticker-opposite-side
# reversal logic in _add_new_bets() — which is Pinnacle-aware (it knows which
# direction the line actually moved) vs this block's blunt "higher price wins"
# heuristic. Hit Grant Holmes and then Tarik Skubal the same way: reversal logic
# correctly demoted a stale bet with a reason attached, then this block flipped
# it back on the next restart, leaving the reason text describing a decision
# that was no longer in effect. Skip any group where a bet already carries a
# correlation_reason — that means the reversal logic already adjudicated this
# slot with better information than price alone, so defer to it.
_open_pp = _dd_corr(list)
for _b in _bets:
    if (_b.get("mkt_type") != "prop" or _b.get("shadow") or _b.get("status") != "open"):
        continue
    _open_pp[(_b.get("matchup", ""), _parse_ticker_date(_b.get("ticker", "")))].append(_b)
_dedup_count = 0
for _grp in _open_pp.values():
    if len(_grp) < 2:
        continue
    if any(_b.get("correlation_reason") for _b in _grp):
        continue   # reversal logic already decided this slot -- defer to it
    _grp.sort(key=lambda x: -(x.get("kalshi_price") or 0))   # highest price kept
    if _grp[0].get("correlated"):
        _grp[0]["correlated"] = False; _dedup_count += 1
    for _b in _grp[1:]:
        if not _b.get("correlated"):
            _b["correlated"] = True; _dedup_count += 1
if _dedup_count:
    _data_fixed = True
    print(f"  Open dedup: most-probable line on {_dedup_count} open same-player bet(s)")

# Fix: bulk-correct historical prop CLV mislabeled "pin" (2026-07-22, discovered
# via Monique Akoa Makani's WNBA points prop). _lookup_pin_prob_for_bet only
# implements the "total" market lookup and always returns None for props, so
# _maybe_fetch_pre_close_pinnacle fell back to last_pin_pct — for props that's
# either the FLAG-TIME snapshot (never touched again: 152/231 historical prop
# bets, closing_pin_pct == pin_prob_at_flag exactly) or, at best, whatever the
# regular scan loop last observed before the props scan window closed (79/231:
# still not a genuine pre-game close, median gap from flag only 0.4pp) — either
# way mislabeled clv_source="pin" as if it were a confirmed closing-line fetch,
# and blocked the correct Kalshi-drift fallback. Audited 2026-07-22: recomputing
# from the real (correctly-captured all along) closing_yes_pct collapses the
# stored avg prop CLV from +4.94c to +1.06c (-79%) — consistent with the
# independent candlestick-based recompute earlier this session finding true
# Kalshi-movement CLV near zero for both KXMLBKS and KXMLBTB. Root cause fixed
# going forward in _maybe_fetch_pre_close_pinnacle (only writes a pin close for
# market types the lookup actually supports — see comment there). This bulk
# pass recomputes every prop bet still tagged clv_source=="pin" from its real
# Kalshi entry/close. Win/loss/stake/P&L untouched — CLV metadata only.
#
# Placed LAST among the one-time corrections, after the "kalshi -> pin_entry"
# upgrade pass above, which would otherwise match freshly-corrected bets and
# revert them. Deliberately does NOT null closing_pin_pct: that pass keys on
# `closing_pin_pct is None`, so nulling it would make these two blocks fight
# every restart. clv_source="kalshi" is the signal that closing_pin_pct isn't
# the trustworthy field here; its stale value is left in place (harmless —
# these bets are already resolved, so no settlement code path reads it again)
# to keep both blocks' idempotency checks stable.
_prop_clv_fix_count = 0
_prop_clv_open_cleared = 0
for _b in _bets:
    if not (_b.get("mkt_type") in ("prop", "wnba_prop", "nba_prop")
            and _b.get("clv_source") == "pin"):
        continue
    if _b.get("status") in ("won", "lost", "void"):
        # Resolved (incl. void — no P&L either way, but the CLV evidence pool
        # should still be honest): recompute clv immediately from the real,
        # already-captured Kalshi close.
        _ey = _b.get("kalshi_yes_at_flag")
        _cy = _b.get("closing_yes_pct")
        _ek = (_b.get("kalshi_price") or 0) * 100
        if _ey is not None and _cy is not None and _ek:
            _clv = round((_ey - _cy) if _b.get("side") == "NO" else (_cy - _ey), 1)
            _b["clv"]        = _clv
            _b["clv_pct"]    = round((_clv / _ek) * 100, 2)
            _b["clv_source"] = "kalshi"
            _prop_clv_fix_count += 1
    elif _b.get("status") == "open":
        # Still live — don't fabricate a final number now (closing_yes_pct is
        # still being updated every cycle until game start). Just clear the
        # stale closing_pin_pct so the correct Kalshi-drift path (which already
        # fires whenever closing_pin_pct is None) takes over automatically at
        # settlement, instead of the settlement code reusing this leftover bad
        # value. Deliberately leaves clv_source=="pin" unchanged (not "kalshi")
        # so the "kalshi -> pin_entry" upgrade pass above doesn't match it and
        # revert it before this bet ever settles.
        _b["closing_pin_pct"] = None
        _prop_clv_open_cleared += 1
if _prop_clv_fix_count or _prop_clv_open_cleared:
    _data_fixed = True
    print(f"  Bulk-corrected {_prop_clv_fix_count} resolved prop bet(s) mislabeled clv_source='pin' -> 'kalshi'; "
          f"cleared stale closing_pin_pct on {_prop_clv_open_cleared} still-open prop bet(s)")

# --- One-time correction: neutralize CLV on WNBA/NBA props with no game-start
#     anchor (game_time is None). Discovered 2026-07-22 via Monique Akoa Makani
#     ("10+ points", NO): her game_time was None, so the CLV freeze in
#     _capture_clv_prices had no trustworthy way to tell pre-game from in-game.
#     Its only remaining fallback (close_time − Nh) put game-start too late, so
#     closing_yes_pct kept updating and crept 58 -> 74 as she scored toward 10+
#     — a fake -16 CLV. The 20pp single-cycle jump backstop can't catch a
#     gradual in-game creep. WNBA/NBA prop tickers omit the start time, so when
#     commence_time is also missing from the edge (intermittent upstream) there
#     is NO reliable anchor at all, and any captured close is untrustworthy.
#     Honest fix per the _capture_clv_prices docstring's own design ("never
#     captured a pre-game price -> closing == entry -> CLV = 0, neutral, not
#     misleading"): reset closing_yes_pct to entry, CLV to 0, clv_source="none".
#     Metadata-only — status/stake/P&L untouched (freeze-settled compliant). The
#     permanent guard lives in _capture_clv_prices (freezes these at entry so a
#     bogus close can never be written again).
_gtnone_clv_fixed = 0
for _b in _bets:
    if _b.get("mkt_type") not in ("wnba_prop", "nba_prop"):
        continue
    if _b.get("game_time") is not None:
        continue
    _ey = _b.get("kalshi_yes_at_flag")
    if _ey is None:
        continue
    # Only rewrite if the stored close actually drifted off entry (i.e. a real
    # or potential contamination) — idempotent, and leaves genuinely-neutral
    # bets alone.
    if _b.get("closing_yes_pct") == _ey and _b.get("clv") in (0.0, 0) \
            and _b.get("closing_pin_pct") is None and _b.get("clv_source") == "none":
        continue
    _b["closing_yes_pct"] = _ey
    _b["closing_pin_pct"] = None
    _b["clv"]             = 0.0
    _b["clv_pct"]         = 0.0
    _b["clv_source"]      = "none"
    _b["clv_frozen"]      = True   # never let the capture loop re-touch it
    _gtnone_clv_fixed += 1
if _gtnone_clv_fixed:
    _data_fixed = True
    print(f"  Neutralized CLV on {_gtnone_clv_fixed} WNBA/NBA prop bet(s) with no "
          f"game-start anchor (game_time=None) — untrustworthy in-game close")

def _soccer_game_key(ticker: str) -> Optional[str]:
    """The date+teams segment shared by every market on one soccer match —
    KXARGPREMDIVTOTAL-26JUL23DYJCAA-2, KXARGPREMDIVBTTS-26JUL23DYJCAA and
    KXARGPREMDIVGAME-26JUL23DYJCAA-BOC all key to '26JUL23DYJCAA'. Used to
    enforce ONE open position per match across every market type."""
    parts = (ticker or "").split("-")
    return parts[1] if len(parts) > 1 else None


# --- Cleanup: drop OPEN soccer positions that violate the current rules ------
# Runs every load and is self-idempotent (once clean it removes nothing).
#   (a) entry price < 30¢ — SOCCER_MIN_KALSHI_PRICE now rejects these at flag
#       time, but positions taken before that shipped are still open. Sub-30¢
#       longshot rungs are where thin books manufacture inflated % edges.
#   (b) more than one open position on the SAME match — one match, one position
#       (best edge survives). Across market types and across scan cycles.
# OPEN soccer only: every soccer bet is shadow ($0), so nothing here touches
# real P&L, and SETTLED bets are never modified (freeze-settled-bets).
_SOCCER_PREFIXES_CLEAN = ("mls", "arg", "bra", "lmx", "brb", "sud", "chl", "lal", "epl")
_open_soccer_clean = [
    _b for _b in _bets
    if _b.get("status") == "open"
    and (_b.get("mkt_type", "").split("_")[0] in _SOCCER_PREFIXES_CLEAN)
]
_drop_ids, _drop_price, _drop_dupe, _drop_early = set(), 0, 0, 0
for _b in _open_soccer_clean:
    if (_b.get("kalshi") or 0) < 0.30:
        _drop_ids.add(_b["id"]); _drop_price += 1
        continue
    # (c) flagged before the first scan window: soccer is now only scanned at
    #     12h/6h/1h to kickoff, so a position taken days out was premature. Drop
    #     it — it will be re-flagged (at a fresher price) once the game crosses
    #     into the 12h window. Positions already past kickoff are LEFT ALONE:
    #     they're legitimate pregame entries that must settle into the record.
    _ttk = minutes_to_kickoff(_b.get("game_time"))
    if _ttk is not None and _ttk > max(SOCCER_SCAN_CHECKPOINTS) + SOCCER_CHECKPOINT_TOL_M:
        _drop_ids.add(_b["id"]); _drop_early += 1
_seen_match: dict = {}
for _b in sorted([x for x in _open_soccer_clean if x["id"] not in _drop_ids],
                 key=lambda x: -(x.get("edge_pct") or 0)):
    _gk = _soccer_game_key(_b.get("ticker", "")) or _b["id"]
    if _gk in _seen_match:
        _drop_ids.add(_b["id"]); _drop_dupe += 1
    else:
        _seen_match[_gk] = _b["id"]
if _drop_ids:
    _bets[:] = [_b for _b in _bets if _b["id"] not in _drop_ids]
    _data_fixed = True
    print(f"  Soccer cleanup: dropped {len(_drop_ids)} open position(s) — "
          f"{_drop_price} under 30¢, {_drop_dupe} duplicate-on-same-match, "
          f"{_drop_early} flagged before the 12h scan window")

# --- One-time purge: the pre-fix soccer cohort (user call, 2026-07-24) --------
# Every soccer position flagged before this cutoff was produced by logic we have
# since fixed — flagged IN-PLAY off a stale pregame line, some sub-30¢, some
# days ahead of the scan window. They'd otherwise settle into the track record
# as artifacts and pollute the shadow calibration soccer is being run to build.
# NOT an outcome-tuning removal (see feedback-no-outcome-tuning): none had
# settled, all were $0 shadow with zero P&L, and it drops the entire cohort
# rather than selecting on result — so the immutable settled record is untouched
# (freeze-settled-bets holds). Bounded by a fixed cutoff, so soccer flagged
# after the fix is kept and this never fires again.
_SOCCER_PURGE_BEFORE = "2026-07-24T02:00:00+00:00"
_purge_soccer = [
    _b for _b in _bets
    if (_b.get("mkt_type", "").split("_")[0] in _SOCCER_PREFIXES_CLEAN
        or _b.get("ticker", "").upper().startswith(
            ("KXMLS", "KXARGPREMDIV", "KXBRASILEIRO", "KXLIGAMX", "KXCONMEBOLSUD")))
    and _b.get("flagged_at", "") < _SOCCER_PURGE_BEFORE
]
if _purge_soccer:
    _purge_ids = {_b["id"] for _b in _purge_soccer}
    _settled_hit = [_b for _b in _purge_soccer if _b.get("status") in ("won", "lost", "void")]
    _staked_hit  = [_b for _b in _purge_soccer if (_b.get("paper_stake") or 0) > 0]
    _bets[:] = [_b for _b in _bets if _b["id"] not in _purge_ids]
    _data_fixed = True
    print(f"  Soccer purge: removed {len(_purge_ids)} pre-fix soccer bet(s) "
          f"(settled={len(_settled_hit)}, real-staked={len(_staked_hit)} — both "
          f"expected 0; all were $0 shadow flagged by the since-fixed in-play path)")


# --- Tag pre-whole-inning-filter Pitcher Outs bets (user call, 2026-08-12) ---
# OUTS_SCAN_LINES restricts new scans to 14.5/17.5 lines only (see
# kalshi_ev_scanner.py) -- the only lines that land on a real managerial
# decision point (exactly 5 or 6 innings). Every KXMLBOUTS bet placed before
# that filter shipped was flagged on whatever line the old unrestricted scan
# happened to hit. Tagging rather than deleting so history isn't erased
# (freeze-settled-bets); stake/status/pnl untouched either way.
#
# BUGFIX 2026-08-16: the first version of this block parsed the ticker's
# trailing "-N" (e.g. "...-18") and compared N against (14, 17) -- but N is
# the display "N+" threshold, not the line: "18+ Outs Recorded" is line 17.5,
# not 18. That off-by-one wrongly tagged 6 real whole-inning (17.5) bets as
# pre_whole_inning_filter (Cease, Kirby, Lambert, Anola, Skenes, Bashcraft).
# Fixed to compare the bet's own stored pin_line_at_flag directly -- the same
# value OUTS_SCAN_LINES gates against at flag time, no ticker parsing needed.
# Also un-tags anything the buggy version mistagged.
for _b in _bets:
    if not _b.get("ticker", "").upper().startswith("KXMLBOUTS"):
        continue
    _outs_line = _b.get("pin_line_at_flag")
    if _outs_line is None:
        continue
    _outs_is_wi = _outs_line in (14.5, 17.5)
    if _outs_is_wi and _b.get("line_regime") == "pre_whole_inning_filter":
        del _b["line_regime"]
        _data_fixed = True
    elif not _outs_is_wi and _b.get("line_regime") != "pre_whole_inning_filter":
        _b["line_regime"] = "pre_whole_inning_filter"
        _data_fixed = True

# EXPLICIT FREEZE EXCEPTION #3 (2026-12-14, user-directed): every NFL PROP bet flagged
# before the cutoff becomes SHADOW -- $0 stake/P&L, excluded from the live headline
# stats, still tracked (hypothetical Kelly + flat units) in the Shadowed ledger. User's
# call after NFL props lost money live; NFL game lines were never live and are untouched.
# This is a deliberate, one-time override of freeze-settled-bets (the record is moved,
# not deleted): original stake/pnl are stored on each bet under `legacy_live` and the
# whole pre-migration file is copied to ev_bets.pre_nfl_shadow_20261214.json first, so it
# is fully reversible. NFL props flagged AFTER the cutoff (receptions only) stay live.
# Idempotent: guarded on shadow still False. Outcome-independent (every bet, win or loss).
NFL_PROPS_SHADOW_CUTOFF = "2026-12-14T00:00:00+00:00"
_NFL_GAME_LINE_PREFIXES = ("KXNFLGAME", "KXNFLSPREAD", "KXNFLTOTAL")
_nfl_to_shadow = [
    _b for _b in _bets
    if (_b.get("ticker", "") or "").upper().startswith("KXNFL")
    and not (_b.get("ticker", "") or "").upper().startswith(_NFL_GAME_LINE_PREFIXES)
    and not _b.get("shadow")
    and (_b.get("flagged_at") or "") < NFL_PROPS_SHADOW_CUTOFF
]
if _nfl_to_shadow:
    try:
        import shutil as _shutil
        _bak = os.path.join(DATA_DIR, "ev_bets.pre_nfl_shadow_20261214.json")
        if os.path.exists(BETS_FILE) and not os.path.exists(_bak):
            _shutil.copy2(BETS_FILE, _bak)
    except Exception as _e:
        print(f"  [nfl-shadow] pre-migration copy failed ({_e!r}) -- continuing")
    for _b in _nfl_to_shadow:
        _b["legacy_live"] = {
            "paper_stake": _b.get("paper_stake"), "pnl": _b.get("pnl"),
            "paper_pnl": _b.get("paper_pnl"), "daily_capped": _b.get("daily_capped"),
        }
        _b["shadow"] = True
        _b["paper_stake"] = 0.0
        if _b.get("pnl") is not None:
            _b["pnl"] = 0.0
        if _b.get("paper_pnl") is not None:
            _b["paper_pnl"] = 0.0
        _b["nfl_props_shadowed"] = "20261214_user_directed"
    _data_fixed = True
    print(f"  FREEZE EXCEPTION #3 (user-directed): {len(_nfl_to_shadow)} pre-2026-12-14 "
          f"NFL prop bets moved to shadow ($0 stake/pnl; originals in legacy_live)")

if _data_fixed:
    _save_bets(_bets)
    print("  Applied one-time data corrections (CLV/pin_entry upgrades)")


def _bet_id(ticker: str, side: str) -> str:
    return f"{ticker}|{side}"


# mkt_types that get the one-bet-per-player-per-day dedup (slot keyed on player,
# not side/line). NBA props are tagged "nba_prop" (kept distinct for _perf_label),
# so a bare == "prop" check silently let NBA fall through to game-line slot logic
# (YES and NO on the same player both fundable). "wnba_prop" is deliberately NOT
# included — WNBA is paused and its behavior is left unchanged.
_SLOT_PROP_TYPES = ("prop", "nba_prop", "nhl_prop")


def _best_edge_per_game(edges: list) -> list:
    """
    Keep only the single best edge per slot.

    Slot keys:
      • Props:       (matchup,)               — one bet per player, best edge wins
                                                regardless of line or side. Prevents
                                                logging YES on 6+ AND NO on 5+ for
                                                the same pitcher.
      • Game lines:  (matchup, mkt_type, side) — YES and NO are independent markets
                                                (over/under, spread cover/not) so both
                                                can surface if genuinely +EV.

    NOTE: uses the raw 'edge' field (0–1 decimal) so this function is safe to
    call before 'edge_pct' is computed.
    """
    def _score(e: dict) -> float:
        return e.get("edge_pct", e.get("edge", 0) * 100)

    def _key(e: dict) -> tuple:
        mt = e.get("mkt_type", "")
        if mt in _SLOT_PROP_TYPES:
            return ("prop", e.get("matchup", ""))          # one slot per player
        if mt == "moneyline":
            # 2-way moneyline: a game has TWO Kalshi markets (one per team), and
            # "back team A" is the SAME position whether expressed as YES on A's
            # market or NO on B's market. Collapse to ONE slot per game so we never
            # log the same wager twice. Key on the event code (ticker minus the
            # -TEAM suffix) — includes the start-time code, so a doubleheader's two
            # games stay SEPARATE (each can still carry its own moneyline bet).
            _ev = e.get("ticker", "").rsplit("-", 1)[0]
            return ("ml", _ev or e.get("matchup", ""))
        return (e.get("matchup", ""), mt, e.get("side", ""))

    best: dict = {}
    for e in edges:
        key = _key(e)
        if key not in best or _score(e) > _score(best[key]):
            best[key] = e
    seen = set()
    result = []
    for e in edges:
        key = _key(e)
        if key not in seen and best[key] is e:
            seen.add(key)
            result.append(e)
    return result


def _compute_paper_balance() -> float:
    """
    Returns the current paper portfolio balance, compounding from PAPER_START_BALANCE.
    Only counts bets flagged on or after PAPER_START_DATE.
    Balance = start + sum(paper_pnl for settled) - sum(paper_stake for open)
    """
    with _bets_lock:
        paper_bets = [b for b in _bets if b.get("flagged_at", "") >= PAPER_START_DATE
                      and b.get("paper_stake") is not None
                      and not b.get("correlated", False)
                      and not b.get("shadow", False)
                      and b.get("clv_source") != "corrupted_utc"]
    bal = PAPER_START_BALANCE
    for b in paper_bets:
        if b["status"] in ("won", "lost") and b.get("paper_pnl") is not None:
            bal += b["paper_pnl"]
    return round(bal, 2)


def _paper_kelly_stake(edge_pct: float, kalshi_price: float,
                       game_time_iso: str | None = None, ticker: str = "") -> float:
    """Calculate Kelly-sized paper stake against current portfolio balance.

    Sizing chain:
      full_kelly  = edge / (1 − kalshi_price)           ← raw Kelly fraction
      base        = full_kelly × kelly_fraction(ticker) ← quarter-Kelly (full for MLB totals)
      calibrated  = base × _time_kelly_mult(game_time)  ← time-to-game discount
      capped      = min(calibrated, kelly_cap(ticker))  ← 3% ceiling (20% for MLB totals)
      stake       = capped × portfolio_balance

    High raw-edge Total Bases (>=7%) never reaches this function — it's
    shadowed to $0 at the call site (see TB_HIGH_EDGE_THRESHOLD), so no
    special-casing is needed here.
    """
    k = kalshi_price
    e = edge_pct / 100.0
    if k <= 0 or k >= 1 or e <= 0:
        return 0.0
    balance    = _compute_paper_balance()
    full_kelly = e / (1.0 - k)
    time_mult  = _time_kelly_mult(game_time_iso)
    fraction, cap = _kelly_params(ticker)
    frac       = min(full_kelly * fraction * time_mult, cap)
    return round(frac * balance, 2)


def _pt_date(iso_or_dt) -> str:
    """Return the Pacific-time calendar date (YYYY-MM-DD) for a UTC ISO string or
    datetime. Used for the daily exposure window, which resets at midnight PT."""
    if not iso_or_dt:
        return ""
    try:
        dt = (iso_or_dt if isinstance(iso_or_dt, datetime)
              else datetime.fromisoformat(str(iso_or_dt).replace("Z", "+00:00")))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        try:
            from zoneinfo import ZoneInfo
            return dt.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")
        except Exception:
            # Fallback: fixed PDT offset (UTC-7) — correct during MLB season
            from datetime import timedelta as _td
            return (dt - _td(hours=7)).strftime("%Y-%m-%d")
    except (ValueError, AttributeError, TypeError):
        return ""


def _todays_committed_exposure() -> float:
    """Sum of paper_stake committed today (PT) across funded bets — i.e. the
    same set that counts toward the paper balance (non-shadow, non-correlated,
    non-capped; capped/shadow are $0 anyway). Caller must hold _bets_lock."""
    today = _pt_date(datetime.now(timezone.utc))
    return sum(
        b.get("paper_stake", 0.0) or 0.0
        for b in _bets
        if not b.get("correlated", False)
        and not b.get("shadow", False)
        and _pt_date(b.get("flagged_at", "")) == today
    )


def _add_new_bets(edges: list) -> list:
    """Log any edge we haven't seen before as an open bet.  Returns list of newly added bets.

    Source of truth: Pinnacle line only.
      • pin_prob_at_flag  = Pinnacle's no-vig probability when the edge was first
        detected.  Stored on the bet so we can detect line movement later.
      • DK / FD confirmation steps removed — Pinnacle is the sole fair-value anchor.

    Every qualifying edge is logged so the notification and paper portfolio are
    always in sync.  If a second edge on the same (matchup, mkt_type, side) slot
    is logged, it is marked correlated=True and excluded from win-rate / Kelly
    P&L stats — but still tracked for CLV and the full paper record.
    """
    edges = _best_edge_per_game(edges)
    newly_added = []
    with _bets_lock:
        existing_ids = {b["id"] for b in _bets}
        # Track slots already occupied by open bets to detect correlated entries.
        # Props: slot is (matchup, game_date) only — one bet per player per day,
        #        regardless of line or side (prevents YES on 6+ AND NO on 5+).
        # Game lines: slot includes side — YES/NO are independent markets.
        def _open_slot(b: dict) -> tuple:
            gd = _parse_ticker_date(b.get("ticker", ""))
            if b.get("mkt_type") in _SLOT_PROP_TYPES:
                return ("prop", b["matchup"], gd)
            return (b["matchup"], b.get("mkt_type", ""), b["side"], gd)

        # Shadow bets ($0 stake, e.g. HR) are NOT real positions and must not
        # claim a correlation slot — otherwise a shadow HR bet would force a real
        # Total Bases bet on the same player to be marked correlated.
        open_slots = {
            _open_slot(b) for b in _bets
            if b["status"] == "open"
            and not b.get("shadow")
            and (not _is_shadow(b.get("ticker", "")) or _nba_offline_live(b))
        }
        # One moneyline bet per GAME, across scan cycles — and INCLUDING shadow
        # bets (open_slots deliberately excludes shadow, but MLB moneyline is
        # shadow, so its duplicates would otherwise never be caught cross-cycle).
        # A game's two team-markets collapse to one event code (ticker minus the
        # -TEAM suffix); the start-time code keeps a doubleheader's games separate.
        _open_ml_games = {
            b.get("ticker", "").rsplit("-", 1)[0]
            for b in _bets
            if b.get("status") == "open" and b.get("mkt_type") == "moneyline"
        }
        # Map each occupied slot to its holder bet(s) so a same-ticker,
        # opposite-side reversal (Pinnacle flipped after the first bet was
        # placed) can demote the stale bet instead of blocking the fresh one.
        _slot_holders: dict = {}
        for _ob in _bets:
            if (_ob["status"] == "open" and not _ob.get("shadow")
                    and (not _is_shadow(_ob.get("ticker", "")) or _nba_offline_live(_ob))):
                _slot_holders.setdefault(_open_slot(_ob), []).append(_ob)
        # Among NEW qualifying prop edges for the same player+game in this batch,
        # the funded one is the MOST PROBABLE (highest Kalshi price) — nearer a
        # coin flip = less longshot de-vig inflation = more reliable edge. The
        # rest are marked correlated. (Only qualifying edges count, so if the
        # most-probable line is below the floor, the next one can still fund.)
        _best_prop = {}   # (matchup, game_date) -> highest qualifying Kalshi price
        for e in edges:
            if e.get("mkt_type") not in _SLOT_PROP_TYPES or e.get("pin_invalidated"):
                continue
            if e.get("edge_pct", 0) < EDGE_THRESHOLD * 100:
                continue
            if _nba_far_rung(e):
                continue   # shadow ($0) -- must not take the player's one funded slot
            _bk = (e.get("matchup", ""), _parse_ticker_date(e.get("ticker", "")))
            _bp = e.get("kalshi", 0) or 0
            if _bk not in _best_prop or _bp > _best_prop[_bk]:
                _best_prop[_bk] = _bp

        # Running total of Kelly stake already committed today (PT). New funded
        # bets in this cycle add to it so the daily cap holds within one scan too.
        _committed_today = _todays_committed_exposure()
        _daily_cap_dollars = DAILY_EXPOSURE_CAP * PAPER_START_BALANCE
        # ONE open position per soccer MATCH, across every market type and across
        # scan cycles. The scanner's per-cycle collapse only dedupes within a
        # single scan, so without this a match could accumulate several positions
        # over successive cycles (e.g. Over 1.5 at 00:59 then Over 3.5 at 01:12,
        # or a total plus a BTTS). Edges arrive best-first, so the survivor is the
        # strongest one for that match.
        _open_soccer_games = {
            _soccer_game_key(b.get("ticker", ""))
            for b in _bets
            if b.get("status") == "open" and _is_soccer_bet(b)
        }
        _open_soccer_games.discard(None)
        # Per-bucket calibration multipliers (0.5x for markets running
        # overconfident, e.g. TB) — computed once, applied to each new stake.
        _stake_mults = _get_clv_multipliers()
        added = 0
        for e in edges:
            # Skip edges already invalidated by Pinnacle line movement
            if e.get("pin_invalidated"):
                continue
            bid = _bet_id(e["ticker"], e["side"])
            if bid in existing_ids:
                continue   # exact same market already logged
            if bid in _bad_match_ids:
                continue   # permanently suppressed ghost/bad-match edge — never re-flag
            # One open position per soccer match (see _open_soccer_games above)
            if _is_soccer_bet(e):
                _gk = _soccer_game_key(e.get("ticker", ""))
                if _gk and _gk in _open_soccer_games:
                    continue
                if _gk:
                    _open_soccer_games.add(_gk)

            # ── Prop-specific edge floor ──────────────────────────────────────
            # MLB props (KS, HIT, TB, RBI) are less liquid than game lines —
            # smaller books, wider spreads, slower Kalshi repricing.  A 3% edge
            # on a prop carries far more variance than 3% on a total or spread,
            # so we require a 7% minimum before logging or staking.
            # Game lines (total, spread) remain at the global 3% floor.
            if (e.get("mkt_type") == "prop" and e.get("edge_pct", 0) < EDGE_THRESHOLD * 100
                    and not e.get("tb_no_experiment")):
                print(f"  PASS (prop <{EDGE_THRESHOLD*100:.0f}%): {e.get('title','')} "
                      f"{e.get('side','')} edge={e.get('edge_pct',0):.1f}% — skipped")
                continue

            # ── Peak-hour persistence gate ────────────────────────────────────
            # Data shows Peak Trading (1–10pm PDT) has 8W/17L at -7.12 flat units
            # vs Early AM 14W/11L at +10.96 units.  Root cause: phantom edges from
            # API sync delays get logged before they stabilise during busy hours.
            # Require edge to have persisted ≥2.5 min (2 scan cycles at 75s) before
            # logging during peak hours.  Early AM / Morning exempt — those edges
            # are genuinely mispriced and win when logged immediately.
            _now_h_pdt = (datetime.now(timezone.utc).hour - 7) % 24
            _is_peak   = 13 <= _now_h_pdt < 22
            _age_min   = e.get("age_min", 0) or 0
            if _is_peak and _age_min < 2.5:
                print(f"  GATE (peak <2.5min): {e.get('title','')} "
                      f"{e.get('side','')} age={_age_min:.1f}min — waiting for confirmation")
                continue

            existing_ids.add(bid)   # prevent same ticker appearing twice in one cycle

            # ── One moneyline bet per game (2-way collapse, cross-cycle) ─────
            # Skip a moneyline edge if this game already has an open moneyline bet
            # — even a shadow one. Catches the case where the same position shows
            # up on the other team's market (YES-on-A vs NO-on-B) in a later scan
            # cycle, which _best_edge_per_game (single-scan) can't see. Event code
            # = ticker minus -TEAM suffix; doubleheader games stay separate.
            if e.get("mkt_type") == "moneyline":
                _ml_ev = e.get("ticker", "").rsplit("-", 1)[0]
                if _ml_ev in _open_ml_games:
                    print(f"  DUP MONEYLINE: {e.get('matchup','')} {e.get('side','')} "
                          f"{e.get('edge_pct',0):.1f}% — game already has an open "
                          f"moneyline bet; skipped")
                    continue
                _open_ml_games.add(_ml_ev)

            game_date = _parse_ticker_date(e.get("ticker", ""))
            if e.get("mkt_type") in _SLOT_PROP_TYPES:
                slot = ("prop", e.get("matchup", ""), game_date)
            else:
                slot = (e.get("matchup", ""), e.get("mkt_type", ""), e.get("side", ""), game_date)
            is_correlated = slot in open_slots

            # ── Same-ticker, opposite-side reversal ──────────────────────────
            # If the slot is held by an open bet on the EXACT same market but
            # the opposite side, our own fair-value read has flipped since that
            # bet was placed — Pinnacle no longer supports it. The fresher edge
            # reflects newer information, so demote the stale bet (exclude it
            # from stats/exposure) instead of discarding the new one.
            if is_correlated:
                stale_bet = next(
                    (h for h in _slot_holders.get(slot, [])
                     if h.get("ticker") == e.get("ticker") and h.get("side") != e.get("side")),
                    None,
                )
                if stale_bet is not None and not stale_bet.get("correlated"):
                    stale_bet["correlated"] = True
                    stale_bet["correlation_reason"] = (
                        f"Superseded by opposite-side edge on the same market — Pinnacle "
                        f"reversed; {e.get('side')} edge flagged {e.get('edge_pct', 0):.1f}% "
                        f"at {datetime.now(timezone.utc).isoformat()}"
                    )
                    open_slots.discard(slot)
                    _committed_today -= stale_bet.get("paper_stake", 0.0) or 0.0
                    is_correlated = False
                    print(f"  REVERSAL: {e.get('title','')} — demoting stale "
                          f"{stale_bet.get('side')} bet (flagged {stale_bet.get('flagged_at','?')}), "
                          f"promoting fresh {e.get('side')} edge")

            # Within this batch, only the most-probable (highest-price) prop edge
            # per player is funded; lower-priced same-player edges are correlated.
            if not is_correlated and e.get("mkt_type") in _SLOT_PROP_TYPES:
                if (e.get("kalshi", 0) or 0) < _best_prop.get((e.get("matchup", ""), game_date), 0):
                    is_correlated = True

            # entry_yes_pct = Kalshi YES ask % when flagged (for CLV calculation)
            kalshi_yes_at_flag = e["kalshi_pct"] if e["side"] == "YES" else round((1 - e["kalshi"]) * 100, 1)
            # Resolve game_time for the time-adaptive Kelly multiplier
            _gt_dt = _parse_ticker_start_time(e["ticker"])
            _game_time_iso = _gt_dt.isoformat() if _gt_dt else None
            _tb_ticker = e.get("ticker", "").upper().startswith("KXMLBTB")
            # High raw-edge Total Bases (>=7%) — shadowed 2026-07-10, see
            # TB_HIGH_EDGE_THRESHOLD comment. Excluded from win rate/CLV/record
            # like any other shadow bet, not just zero-staked.
            _tb_high_edge = (
                _tb_ticker
                and round(e.get("raw_edge", 0) * 100, 1) >= TB_HIGH_EDGE_THRESHOLD
            )
            # Overconfident-tail Total Bases — shadowed 2026-07-14 (see
            # TB_CAL_FAIR_CEILING). Stop betting TB whose side model-fair is
            # at/above the ceiling; the calibrated lower band still bets. Applied
            # here at bet-creation only (forward-only) — the stored pre-fix 57 are
            # untouched, per the freeze-settled-bets rule.
            _tb_overconfident = (
                _tb_ticker
                and e.get("fair") is not None
                and e.get("fair") >= TB_CAL_FAIR_CEILING
            )
            # 2026-07-20: shadow the ENTIRE Total Bases market — deliberate strategy
            # call (TB overs are a phantom-vig artifact, not a real edge; the "CLV"
            # is paper-only vs an over-shaded Pinnacle line). Forward-only at
            # bet-creation; the settled record is untouched. KXMLBTB is deliberately
            # NOT added to SHADOW_MARKETS (that check is by ticker prefix and would
            # retroactively pull historical funded TB out of the live stats). This
            # also $0-stakes the TB NO-side experiment bets, which is intended — we
            # track the under side risk-free while testing whether it beats price.
            _tb_shadow_all = _tb_ticker
            # High raw-edge Pitcher Outs (>=7%) — shadowed 2026-08-09, precautionary
            # (see OUTS_HIGH_EDGE_THRESHOLD comment), not a proven calibration finding
            # like TB's. Excluded from win rate/CLV/record like any other shadow bet.
            _outs_high_edge = (
                e.get("ticker", "").upper().startswith("KXMLBOUTS")
                and round(e.get("raw_edge", 0) * 100, 1) >= OUTS_HIGH_EDGE_THRESHOLD
            )
            # High raw-edge off-line NBA props (>=7pp) — shadowed 2026-11-22, see
            # NBA_OFFLINE_HIGH_EDGE_THRESHOLD. Excluded from live stats like any shadow bet.
            _nba_high_edge = (
                _is_nba_offline(e)
                and round(e.get("raw_edge", 0) * 100, 1) >= NBA_OFFLINE_HIGH_EDGE_THRESHOLD
            )
            # Off-line NBA props >1 count from Pinnacle's line (2026-11-30) -- shadow too.
            _nba_far = _nba_far_rung(e)
            # WNBA: only EXTRAPOLATED props run hypothetical shadow; exact-match
            # props + game lines fund normally (2026-07-22).
            # Retail-consensus NFL props (fair_source="retail_consensus", added
            # 2026-09-11) are ALWAYS shadow, unconditionally -- not gated by
            # SHADOW_MARKETS ticker prefix (which would otherwise now fund them,
            # since NFL props graduated off shadow). Structurally weaker signal
            # than Pinnacle-anchored edges (retail books mirror each other and
            # move on parlay/public demand, not pure probability) -- needs its
            # own settled record before it's trusted with anything beyond $0.
            shadow      = ((_is_shadow(e.get("ticker", "")) and not _nba_offline_live(e, new=True))
                           or e.get("sanity_shadow", False)
                           or _tb_high_edge or _tb_overconfident or _tb_shadow_all
                           or _outs_high_edge or _nba_high_edge or _nba_far or _wnba_hypo(e)
                           or e.get("fair_source") == "retail_consensus")
            _cal_mult = _stake_mults.get(_calib_bucket(e), 1.0)
            paper_stake = 0.0 if shadow else round(_paper_kelly_stake(
                e["edge_pct"], e["kalshi"], _game_time_iso, e.get("ticker", ""),
            ) * _cal_mult, 2)

            # ── Daily aggregate exposure ─────────────────────────────────────
            # The 15%-of-bankroll daily CAP was REMOVED 2026-07-29 (user call):
            # at quarter/half Kelly on a $1k bank, committed exposure never
            # approaches 15% in practice, so the gate only ever risked silently
            # $0-ing a legitimate bet. We still TRACK committed exposure for the
            # dashboard readout — we just never cap a funded bet on it now.
            daily_capped = False
            if not shadow and not is_correlated and paper_stake > 0:
                _committed_today += paper_stake

            # Pinnacle probability at flag time — the baseline for line-shift detection
            bd = e.get("books_detail", {})
            pin_prob_raw = bd.get("pinnacle")  # Pinnacle no-vig prob for YES side
            if pin_prob_raw is not None:
                pin_prob_at_flag = round(
                    pin_prob_raw * 100 if e["side"] == "YES"
                    else (1.0 - pin_prob_raw) * 100,
                    1,
                )
            else:
                pin_prob_at_flag = None  # Pinnacle not available at flag time

            new_bet = {
                "id":                 bid,
                "ticker":             e["ticker"],
                "matchup":            e["matchup"],
                "title":              e["title"],
                "side":               e["side"],
                "mkt_type":           e.get("mkt_type", ""),
                "edge_pct":           e["edge_pct"],            # post-haircut adj. edge %
                "raw_edge_pct":       round(e.get("raw_edge", 0) * 100, 1),
                "edge":               e.get("edge", 0),         # decimal for Kelly calc in alert
                "fair":               e.get("fair"),            # fair prob for this side (Discord embed)
                "kalshi":             e["kalshi"],               # alias used by _sms_kelly
                "consensus_reason":   e.get("consensus_reason", ""),
                "books_used":         e.get("books_used", []),
                "consensus_prob":     e.get("consensus_prob"),
                "fair_band":          e.get("fair_band"),   # count-model band {point,lo,hi,rungs}; rungs>0 = extrapolated off the line
                "fair_source":        e.get("fair_source", "exact"),   # "retail_consensus" for
                                       # the NFL retail-fallback signal (2026-09-11) -- lets
                                       # _perf_label track it as its own row, separate from
                                       # Pinnacle-anchored NFL props.
                # ── Pinnacle source-of-truth fields ──────────────────────────
                "pin_prob_at_flag":   pin_prob_at_flag,         # Pinnacle % at detection
                "pin_prob_pct":       e.get("pin_prob_pct"),    # same, pre-computed by _run_scan
                # ─────────────────────────────────────────────────────────────
                "kalshi_price":       e["kalshi"],
                "kalshi_yes_at_flag": kalshi_yes_at_flag,
                "pin_line_at_flag":   e.get("pin_line"),      # Pinnacle line at detection (e.g. 8.0)
                "kalshi_line_at_flag": e.get("kalshi_line"),  # Kalshi threshold at detection (e.g. 8.5)
                "flagged_at":         datetime.now(timezone.utc).isoformat(),
                # Prefer the ticker-parsed start time (MLB — precise to the minute).
                # Falls back to the edge's commence_time (Pinnacle-sourced) for
                # sports whose ticker omits start time entirely (WNBA/NBA) — was
                # always None for those before 2026-07-17, which broke the CLV
                # freeze-trigger fallback chain (see _capture_clv_prices) and let
                # closing_yes_pct keep updating through the live game. Root-cause
                # fix: populate game_time reliably so that existing fallback logic
                # (which already prefers bet.get("game_time")) works as designed.
                "game_time":          (_parse_ticker_start_time(e["ticker"]).isoformat()
                                      if _parse_ticker_start_time(e["ticker"])
                                      else e.get("commence_time")),
                "status":             "open",
                "resolved_at":        None,
                "pnl":                None,
                "closing_yes_pct":    kalshi_yes_at_flag,   # init to entry; CLV loop overwrites
                "closing_pin_pct":    None,                 # Pinnacle side-prob at close; CLV loop fills
                "clv":                0.0,                  # pp form: closing_pin - entry_k
                "clv_pct":            None,                 # ROI form: (clv / entry_k) * 100
                "paper_stake":        paper_stake,           # Kelly-sized virtual wager ($0 for shadow)
                "paper_pnl":          None,                  # set on resolution
                "correlated":         is_correlated,         # excluded from win-rate/Kelly stats
                "shadow":             shadow,                 # True = tracked but $0 stake, excluded from balance
                "tb_no_experiment":   bool(e.get("tb_no_experiment")),  # flagged below global threshold for the TB under-side test
                "daily_capped":       daily_capped,          # True = skipped (daily exposure cap), $0 stake
                "time_mult_applied":  _time_kelly_mult(_game_time_iso),  # time-Kelly mult used at placement (1.0 since 2026-06-23)
                # Kelly fraction/cap in force at placement, stamped so the perf
                # recompute displays each bet at the policy it was ACTUALLY staked
                # under (like time_mult_applied). Without this, changing a market's
                # Kelly policy retroactively re-sizes its whole history on screen.
                "kelly_fraction_applied": _kelly_params(e.get("ticker", ""))[0],
                "kelly_cap_applied":      _kelly_params(e.get("ticker", ""))[1],
                # TB-only cohort tag (2026-07-14): marks TB bets placed AFTER the
                # calibration patch so they never blend with the pre-fix 57 in
                # analysis. None for non-TB. Within post-fix TB, the shadow flag +
                # fair split staked (calibrated band) from shadowed (overconfident tail).
                "tb_cohort":          ("post_fix_20260714" if _tb_ticker else None),
                # De-vig study forward-capture (2026-07-14): raw per-book over/under
                # odds at flag time — the lossy-lost input needed to backtest
                # proportional vs Shin vs power de-vig OUT-OF-SAMPLE as bets settle.
                # TB-ONLY (per user directive): the scanner populates this only for
                # batter_total_bases; None for Strikeouts and everything else, which
                # are left as-is (Shin≈proportional on K's centered lines). Live
                # pricing unchanged (still proportional) — observability only.
                "devig_inputs":       e.get("devig_inputs"),
                # Negative Binomial overdispersion diagnostic (2026-07-19),
                # TB-only — see fit_neg_binom_two_point in kalshi_ev_scanner.py.
                # nb_fair is a parallel fair-value estimate computed from a
                # dispersion parameter fit off Pinnacle's own two independently
                # -posted TB lines; None when a fit wasn't available. Not used
                # for edge_pct/fair/staking anywhere — same forward-capture,
                # decide-later pattern as devig_inputs above. Compare against
                # `fair` and realized outcomes once enough bets accumulate.
                "nb_fair":            e.get("nb_fair"),
                "nb_fit_params":      e.get("nb_fit_params"),
                # Order-book forward-capture (2026-09-28) — see
                # ORDERBOOK_LATENCY_CAPTURE_SECONDS above. Filled in just after
                # this bet is appended (flag-time) and again a few seconds later
                # (latency snapshot) by _capture_orderbook_for_new_bets /
                # _capture_orderbook_latency_snapshot. Best-effort: stays None
                # on any fetch failure, never blocks or retries bet placement.
                "orderbook_at_flag":          None,
                "orderbook_at_flag_ts":       None,
                "orderbook_after_latency":    None,
                "orderbook_after_latency_ts": None,
            }
            if shadow and _nba_far_test_cohort(e):
                new_bet["far_rung_test"] = NBA_FAR_TEST_TAG   # 2026-12-14 threes test cohort

            _bets.append(new_bet)
            newly_added.append(new_bet)
            existing_ids.add(bid)
            if not is_correlated and not shadow:
                open_slots.add(slot)   # only primary, funded bet claims the slot
            added += 1
        if added:
            save_ok = _save_bets(_bets)
            if save_ok:
                print(f"  Bet tracker: logged {added} new bet(s) → saved to {BETS_FILE}")
            else:
                # Save failed — roll back in-memory appends so Discord doesn't fire
                # for bets that won't survive a restart
                for b in newly_added:
                    try:
                        _bets.remove(b)
                    except ValueError:
                        pass
                newly_added.clear()
                print(f"  Bet tracker: save FAILED — rolled back {added} bet(s), Discord suppressed")
    return newly_added


# ── Per-scan best-edge history (2026-10-18) ──────────────────────────────────
# _state["market_snapshot"] only keeps each market's LAST-seen edge, so a week
# with zero flagged bets can't be diagnosed: an edge that appeared and closed
# between sweeps (or only during a coarse off-day sweep) leaves no trace. This
# appends one compact record per fresh sweep per component -- best edge per
# game plus how many markets sat within reach of the 2.0% threshold -- so
# "edges vanished" can be told apart from "edges never reached 2%". Free
# (disk only), observability only, read back via /api/best_edge_log.
BEST_EDGE_LOG_FILE       = os.path.join(DATA_DIR, "ev_best_edge_log.jsonl")
_BEST_EDGE_LOG_MIN_INTERVAL = 10 * 60          # per component; MLB totals scans every 30-60s
_BEST_EDGE_LOG_MAX_BYTES    = 25 * 1024 * 1024  # rotate to .1 past this (one generation kept)
_best_edge_log_last: dict = {}
_best_edge_log_lock = threading.Lock()


def _log_best_edges(component: str, snapshot: dict) -> None:
    """Append one record for this sweep's FRESH snapshot (not the merged
    last-known-good dict). Never raises -- a logging failure must not break a scan."""
    if not snapshot:
        return
    try:
        now = time.time()
        with _best_edge_log_lock:
            if now - _best_edge_log_last.get(component, 0.0) < _BEST_EDGE_LOG_MIN_INTERVAL:
                return
            _best_edge_log_last[component] = now
        games: dict = {}
        for key, v in snapshot.items():
            e = v.get("edge_pct")
            if e is None:
                continue
            parts = key.split("|")[0].split("-")
            game = parts[1] if len(parts) > 1 else parts[0]
            g = games.get(game)
            if g is None:
                g = games[game] = [e, key, 0, 0, 0, v.get("kalshi"), v.get("fair")]
            elif e > g[0]:
                g[0], g[1], g[5], g[6] = e, key, v.get("kalshi"), v.get("fair")
            g[2] += 1
            if e >= 1.5:
                g[3] += 1
            if e >= EDGE_THRESHOLD * 100:
                g[4] += 1
        rec = {
            "ts":        datetime.now(timezone.utc).isoformat(),
            "component": component,
            "n_markets": len(snapshot),
            "games":     games,   # game -> [best_edge_pct, best_key, n_markets, n>=1.5, n>=2.0, kalshi, fair]
        }
        with _best_edge_log_lock:
            try:
                if os.path.getsize(BEST_EDGE_LOG_FILE) > _BEST_EDGE_LOG_MAX_BYTES:
                    os.replace(BEST_EDGE_LOG_FILE, BEST_EDGE_LOG_FILE + ".1")
            except OSError:
                pass
            with open(BEST_EDGE_LOG_FILE, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception as exc:
        print(f"  best-edge log error ({component}): {exc}")


def _read_best_edge_log(hours: int, component: str = "", max_records: int = 5000) -> list:
    cutoff = (datetime.now(timezone.utc) - __import__("datetime").timedelta(hours=hours)).isoformat()
    out: list = []
    for path in (BEST_EDGE_LOG_FILE + ".1", BEST_EDGE_LOG_FILE):
        try:
            with open(path) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("ts", "") < cutoff:
                        continue
                    if component and component not in r.get("component", "").lower():
                        continue
                    out.append(r)
        except OSError:
            continue
    return out[-max_records:]


def _capture_orderbook_latency_snapshot(bet_id: str) -> None:
    """Delayed second order-book capture for one bet, fired by a one-shot
    timer ORDERBOOK_LATENCY_CAPTURE_SECONDS after _capture_orderbook_for_new_bets
    took the flag-time snapshot. Models "what would the book look like after
    signal-to-execution latency" for the future fill sim. Best-effort — a
    bet removed/resolved in the meantime (unlikely at this latency) is just
    skipped, not treated as an error.
    """
    with _bets_lock:
        bet = next((b for b in _bets if b["id"] == bet_id), None)
        ticker = bet["ticker"] if bet else None
    if not ticker:
        return
    snap = fetch_orderbook_snapshot(ticker)
    if snap is None:
        return
    with _bets_lock:
        for b in _bets:
            if b["id"] == bet_id:
                b["orderbook_after_latency"]    = snap
                b["orderbook_after_latency_ts"] = snap["captured_at"]
                break
        else:
            return
        _save_bets(_bets)


def _capture_orderbook_for_new_bets(newly_added: list) -> None:
    """Flag-time order-book capture for bets just logged this scan cycle, plus
    scheduling the delayed latency snapshot for each. Runs AFTER Discord alerts
    fire so this best-effort network work never delays a real-time notification.
    New bets are rare (a handful/day) so a per-bet HTTP round trip here is fine;
    deliberately outside _bets_lock during the fetch itself (only the brief
    dict update is locked) so a slow/failed Kalshi call can't block other
    threads reading/writing _bets.
    """
    if not newly_added:
        return
    for bet in newly_added:
        snap = fetch_orderbook_snapshot(bet["ticker"])
        if snap is not None:
            with _bets_lock:
                bet["orderbook_at_flag"]    = snap
                bet["orderbook_at_flag_ts"] = snap["captured_at"]
        threading.Timer(
            ORDERBOOK_LATENCY_CAPTURE_SECONDS,
            _capture_orderbook_latency_snapshot,
            args=[bet["id"]],
        ).start()
        time.sleep(0.15)   # gentle rate-limit, matches the CLV poll loop's pacing
    with _bets_lock:
        _save_bets(_bets)


def _commence_to_et_date(utc_str: str) -> str:
    """Convert an Odds API commence_time (UTC ISO string) to an ET date string.

    Kalshi tickers encode the ET date (e.g. APR27 for a game at 8 PM ET on Apr 27,
    even though that's Apr 28 00:05 UTC).  The Odds API commence_time is in UTC,
    so taking [:10] gives the UTC date — off by one for any game starting ≥ 8 PM ET.
    Subtracting the ET offset (EDT=4h, EST=5h) before slicing gives the correct date
    that matches what _parse_ticker_date() returns from the Kalshi ticker.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    try:
        dt_utc = _dt.fromisoformat(utc_str.replace("Z", "+00:00"))
        month = dt_utc.month
        et_offset = _td(hours=4 if 4 <= month <= 10 else 5)  # EDT or EST
        return (dt_utc - et_offset).strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return utc_str[:10]   # fallback: raw UTC date


def _build_score_index() -> dict:
    """
    Fetch completed game scores (free, 0 credits) and return a lookup:
      norm(away + " @ " + home) → {home_score, away_score, total, margin}
    Covers MLB, NBA, and WNBA.
    """
    import re
    def _n(s): return re.sub(r"[^a-z0-9]", "", s.lower())
    index = {}
    for sport in ("baseball_mlb", "basketball_nba", "basketball_wnba"):
        try:
            games = fetch_game_scores(sport, days_from=3)
        except Exception:
            continue
        for g in games:
            sc = {s["name"]: int(s["score"]) for s in (g.get("scores") or []) if s.get("score") is not None}
            home, away = g.get("home_team", ""), g.get("away_team", "")
            if home not in sc or away not in sc:
                continue
            hs, as_ = sc[home], sc[away]
            # Use ET date to match _parse_ticker_date() — games at ≥8 PM ET cross
            # midnight UTC, so commence_time[:10] (UTC) is one day ahead of the
            # Kalshi ticker date (ET), causing the resolver to return None forever.
            game_date = _commence_to_et_date(g.get("commence_time", ""))
            # Keyed by teams + date — prevents same-series games from cross-resolving
            key_dated   = _n(away + "@" + home) + "_" + game_date
            key_undated = _n(away + "@" + home)   # fallback for old callers
            entry = {
                "home_score": hs, "away_score": as_,
                "total": hs + as_, "margin": hs - as_,
                "home": home, "away": away,
                "game_date": game_date,
            }
            index[key_dated]   = entry
            index[key_undated] = entry   # undated always points to most-recent game
    return index


def _lookup_box_stat(bet: dict):
    """Core box-score lookup for a prop bet. Returns (value:int, label:str)
    or None. Works on both final and in-progress (live) box scores — both the
    MLB Stats API and ESPN's WNBA/NFL summary endpoints update the same
    endpoint during the game. WNBA/NFL tickers dispatch to their ESPN paths
    (defined below)."""
    _tk = bet.get("ticker", "").upper()
    if _tk.startswith("KXWNBA"):
        return _lookup_wnba_box_stat(bet)
    if _tk.startswith("KXNBA"):
        return _lookup_nba_box_stat(bet)
    if _tk.startswith("KXNHL"):
        return _lookup_nhl_box_stat(bet)
    if _tk.startswith("KXNFL"):
        return _lookup_nfl_box_stat(bet)
    import re   # re is imported locally throughout this module, not globally
    prop_type = bet.get("prop_type", "")
    matchup   = bet.get("matchup", "")
    ticker    = bet.get("ticker", "")
    # prop_type isn't persisted on the bet object — derive it from the Kalshi
    # ticker prefix so this works for both new and historical bets.
    if not prop_type:
        _prefix_map = {
            "KXMLBKS":   "pitcher_strikeouts",
            "KXMLBHIT":  "batter_hits",
            "KXMLBTB":   "batter_total_bases",
            "KXMLBRBI":  "batter_rbis",
            "KXMLBHR":   "batter_home_runs",
            "KXMLBOUTS": "pitcher_outs",
        }
        _tu = ticker.upper()
        prop_type = next((pt for pfx, pt in _prefix_map.items() if _tu.startswith(pfx)), "")
    if not prop_type or not matchup or not ticker:
        return None

    # Stat field mapping per prop type. pitcher_outs has no direct field --
    # MLB Stats API reports "inningsPitched" as a string like "6.2" where the
    # decimal is OUTS into the inning (0/1/2), not a true fraction, so it's
    # derived below rather than read straight off stat_field like the others.
    stat_map = {
        "pitcher_strikeouts":  ("pitching",  "strikeOuts",     "K"),
        "batter_total_bases":  ("batting",   "totalBases",     "TB"),
        "batter_hits":         ("batting",   "hits",           "H"),
        "batter_home_runs":    ("batting",   "homeRuns",       "HR"),
        "batter_rbis":         ("batting",   "rbi",            "RBI"),
        "pitcher_outs":        ("pitching",  "inningsPitched", "Outs"),
    }
    if prop_type not in stat_map:
        return None
    stat_group, stat_field, stat_label = stat_map[prop_type]

    game_date = _parse_ticker_date(ticker)
    if not game_date:
        return None

    # Concatenated team segment from ticker (e.g. AZSTL, SEAPIT, SFMIA). Do NOT
    # try to split it — 2-letter abbrs (AZ/SF/SD/KC/TB) make the split ambiguous
    # ("AZSTL" is AZ+STL, not AZS+TL). Match the whole segment against each game's
    # away+home concatenation instead, which is unambiguous.
    m = re.search(r"-\d{2}[A-Z]{3}\d{6}([A-Z]+)-", ticker)
    if not m:
        return None
    team_seg = m.group(1)

    try:
        import urllib.request as _ur
        # 1. Find the MLB game(s) for this date matching the team segment
        sched_url = (
            f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={game_date}"
            f"&hydrate=team&fields=dates,games,gamePk,teams,away,home,team,abbreviation"
        )
        with _ur.urlopen(sched_url, timeout=5) as r:
            sched = json.loads(r.read())

        game_pks = []
        for date_entry in sched.get("dates", []):
            for g in date_entry.get("games", []):
                ga = g["teams"]["away"]["team"].get("abbreviation", "")
                gh = g["teams"]["home"]["team"].get("abbreviation", "")
                if f"{ga}{gh}" == team_seg:
                    game_pks.append(g["gamePk"])
        if not game_pks:
            return None

        # 2-3. Search the matched game(s) (handles doubleheaders) for the player.
        # Some Kalshi market titles append a team suffix in parens to disambiguate
        # same-name players (e.g. "Max Muncy (LAD)" vs "Max Muncy (ATH)") — strip
        # it before taking the last token, or player_last becomes "(lad)".
        player_last = re.sub(r"\s*\([^)]*\)\s*$", "", matchup).split()[-1].lower()
        for game_pk in game_pks:
            box_url = f"https://statsapi.mlb.com/api/v1/game/{game_pk}/boxscore"
            with _ur.urlopen(box_url, timeout=5) as r:
                box = json.loads(r.read())
            for side in ("away", "home"):
                team_data = box.get("teams", {}).get(side, {})
                for pid, pdata in team_data.get("players", {}).items():
                    full_name = pdata.get("person", {}).get("fullName", "")
                    if full_name.split()[-1].lower() != player_last:
                        continue
                    stats = pdata.get("stats", {}).get(stat_group, {})
                    if not isinstance(stats, dict):
                        continue
                    if prop_type == "pitcher_outs":
                        ip = stats.get(stat_field)   # e.g. "6.2" -> 6 innings + 2 outs
                        if ip is None:
                            continue
                        whole, _dot, frac = str(ip).partition(".")
                        try:
                            val = int(whole) * 3 + int(frac or 0)
                        except ValueError:
                            continue
                    else:
                        val = stats.get(stat_field)
                    if val is not None:
                        return (val, stat_label)
    except Exception:
        pass
    return None


def _lookup_wnba_total_result(bet: dict) -> Optional[str]:
    """Final scoreline + combined total for a settled WNBA Totals (KXWNBATOTAL)
    bet, e.g. 'SEA 82 - 79 DAL  (Total 161)'. None until the game is Final --
    this is a settled-record display, not a live tracker."""
    ev = _wnba_event_for_ticker(bet.get("ticker", "").upper())
    if not ev or ev.get("state") != "post":
        return None
    a_s, h_s = ev.get("away_score"), ev.get("home_score")
    if a_s is None or h_s is None:
        return None
    try:
        total = int(a_s) + int(h_s)
    except (TypeError, ValueError):
        return None
    return f"{ev.get('away','')} {a_s} - {h_s} {ev.get('home','')}  (Total {total})"


def _wants_actual_result(b: dict) -> bool:
    """True for any settled bet type _fetch_actual_stat knows how to resolve:
    player props (incl. Pitcher Outs, mkt_type='prop'), WNBA Totals games, and
    MLB Totals games (mkt_type='total' for both -- ticker prefix is the only
    way to tell them apart)."""
    return (b.get("mkt_type") in ("prop", "wnba_prop", "nba_prop", "nhl_prop")
            or b.get("ticker", "").upper().startswith(("KXWNBATOTAL", "KXMLBTOTAL")))


def _fetch_actual_stat(bet: dict) -> Optional[str]:
    """Human-readable final result like '7 K' / '2 TB' / '2 Outs' for props, or
    'SEA 82 - 79 DAL  (Total 161)' for a WNBA/MLB Totals game. None if
    unavailable."""
    tk = bet.get("ticker", "").upper()
    if tk.startswith("KXWNBATOTAL"):
        return _lookup_wnba_total_result(bet)
    if tk.startswith("KXMLBTOTAL"):
        return _lookup_mlb_total_result(bet)
    r = _lookup_box_stat(bet)
    return f"{r[0]} {r[1]}" if r else None


def _live_stat_text(bet: dict, value, label) -> str:
    """Build the live in-game text, e.g. '4 K · needs 6+' (YES) or
    '1 TB · needs under 2' (NO)."""
    import re
    title = bet.get("title", "")
    m = re.search(r"(\d+)\+", title)          # "6+ strikeouts" → 6
    thresh = int(m.group(1)) if m else None
    if thresh is None:
        kl = bet.get("kalshi_line_at_flag")
        thresh = int(kl) + 1 if kl is not None else None
    cur = f"{value} {label}"
    if thresh is None:
        return cur
    return f"{cur} · needs under {thresh}" if bet.get("side") == "NO" else f"{cur} · needs {thresh}+"


def _fetch_game_inning(bet: dict) -> Optional[str]:
    """Return the live game state for a bet's game — MLB: 'Top 7th', 'Bot 3rd',
    'Mid 5th'; WNBA/NFL: 'Q3 5:24', 'Half'; all: 'Final'; or None. MLB uses the
    schedule's linescore hydrate; WNBA/NFL dispatch to their ESPN scoreboards."""
    _tk = bet.get("ticker", "").upper()
    if _tk.startswith("KXWNBA"):
        return _fetch_wnba_quarter(bet)
    if _tk.startswith("KXNBA"):
        return _fetch_nba_quarter(bet)
    if _tk.startswith("KXNHL"):
        return _fetch_nhl_period(bet)
    if _tk.startswith("KXNFL"):
        return _fetch_nfl_quarter(bet)
    import re
    ticker = bet.get("ticker", "")
    game_date = _parse_ticker_date(ticker)
    m = re.search(r"-\d{2}[A-Z]{3}\d{6}([A-Z]+)-", ticker)
    if not game_date or not m:
        return None
    team_seg = m.group(1)
    try:
        import urllib.request as _ur
        url = (f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={game_date}"
               f"&hydrate=team,linescore")
        with _ur.urlopen(url, timeout=5) as r:
            sched = json.loads(r.read())
        for date_entry in sched.get("dates", []):
            for g in date_entry.get("games", []):
                ga = g["teams"]["away"]["team"].get("abbreviation", "")
                gh = g["teams"]["home"]["team"].get("abbreviation", "")
                if f"{ga}{gh}" != team_seg:
                    continue
                if (g.get("status", {}) or {}).get("abstractGameState", "") == "Final":
                    return "Final"
                ls = g.get("linescore", {}) or {}
                ordn = ls.get("currentInningOrdinal")
                if not ordn:
                    return None
                pre = {"Top": "Top", "Bottom": "Bot", "Middle": "Mid", "End": "End"}.get(
                    ls.get("inningState", ""), "")
                return f"{pre} {ordn}".strip()
    except Exception:
        pass
    return None


# ── WNBA (ESPN) — final results, live box stats, quarter/clock ────────────────
# Mirrors the MLB Stats API plumbing above using ESPN's public scoreboard +
# summary endpoints (free, no key, same endpoint live and final). Kalshi WNBA
# prop tickers look like KXWNBAPTS-26JUL22PHXLA-PHXMAKOAMAKANI8-10 — the date
# has NO time component and the team segment concatenates away+home Kalshi
# codes. ESPN abbrs differ from Kalshi's on two teams (CONN→CON, PDX→POR).
_WNBA_TEAMS  = {"ATL", "CHI", "CONN", "DAL", "GS", "IND", "LA", "LV", "MIN",
                "NY", "PHX", "SEA", "WSH", "PDX", "TOR"}
_WNBA_K2ESPN = {"CONN": "CON", "PDX": "POR"}   # Kalshi → ESPN abbr (identical otherwise)
_WNBA_STAT_MAP = {"KXWNBAPTS": "PTS", "KXWNBAREB": "REB", "KXWNBAAST": "AST"}

_wnba_sb_cache: dict = {}    # "YYYYMMDD" → (fetched_ts, events list) — 60s TTL
_wnba_sum_cache: dict = {}   # ESPN event id → (fetched_ts, summary json) — 45s TTL


def _wnba_scoreboard(date_iso: str) -> list:
    """ESPN WNBA scoreboard for a YYYY-MM-DD date, cached 60s. Returns a list
    of {id, away, home, start, state, period, clock, detail} (ESPN abbrs;
    state is pre/in/post). Serves the stale cache on fetch failure."""
    key = date_iso.replace("-", "")
    now = time.time()
    hit = _wnba_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/wnba/scoreboard?dates={key}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp   = (ev.get("competitions") or [{}])[0]
            byside = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            a, h   = byside.get("away", {}), byside.get("home", {})
            st = ev.get("status", {}) or {}
            events.append({
                "id":         ev.get("id"),
                "away":       (a.get("team") or {}).get("abbreviation", ""),
                "home":       (h.get("team") or {}).get("abbreviation", ""),
                "away_score": a.get("score"),
                "home_score": h.get("score"),
                "start":      ev.get("date"),
                "state":      (st.get("type") or {}).get("state", ""),
                "period":     st.get("period"),
                "clock":      st.get("displayClock"),
                "detail":     (st.get("type") or {}).get("shortDetail", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _wnba_sb_cache[key] = (now, events)
    return events


def _wnba_event_for_ticker(ticker: str) -> Optional[dict]:
    """Match a Kalshi WNBA ticker to its ESPN scoreboard event via the
    concatenated away+home team segment (e.g. PHXLA, DALPDX)."""
    import re
    game_date = _parse_ticker_date(ticker)
    m = re.search(r"KXWNBA[A-Z]*-\d{2}[A-Z]{3}\d{2}([A-Z]+)-", ticker.upper())
    if not game_date or not m:
        return None
    seg = m.group(1)
    for n in (4, 3, 2):          # CONN is 4 letters — try longest split first
        a, h = seg[:n], seg[n:]
        if a in _WNBA_TEAMS and h in _WNBA_TEAMS:
            ea, eh = _WNBA_K2ESPN.get(a, a), _WNBA_K2ESPN.get(h, h)
            for ev in _wnba_scoreboard(game_date):
                if ev["away"] == ea and ev["home"] == eh:
                    return ev
    return None


def _lookup_wnba_box_stat(bet: dict):
    """WNBA counterpart of _lookup_box_stat: (value:int, label:str) or None.
    Works on both live and final box scores (same ESPN summary endpoint)."""
    import re
    ticker  = bet.get("ticker", "").upper()
    label   = next((lab for pfx, lab in _WNBA_STAT_MAP.items() if ticker.startswith(pfx)), None)
    matchup = bet.get("matchup", "")
    if not label or not matchup:
        return None
    ev = _wnba_event_for_ticker(ticker)
    if not ev or ev["state"] == "pre" or not ev.get("id"):
        return None
    # Same last-name match as MLB, incl. stripping a "(TEAM)" disambiguator.
    player_last = re.sub(r"\s*\([^)]*\)\s*$", "", matchup).split()[-1].lower()
    try:
        import urllib.request as _ur
        now = time.time()
        hit = _wnba_sum_cache.get(ev["id"])
        if hit and now - hit[0] < 45:
            summ = hit[1]
        else:
            url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/wnba/summary?event={ev['id']}"
            with _ur.urlopen(url, timeout=5) as r:
                summ = json.loads(r.read())
            _wnba_sum_cache[ev["id"]] = (now, summ)
        for team in (summ.get("boxscore", {}) or {}).get("players", []):
            for stat in team.get("statistics", []):
                labels = stat.get("labels") or stat.get("names") or []
                if label not in labels:
                    continue
                idx = labels.index(label)
                for ath in stat.get("athletes", []):
                    nm = (ath.get("athlete") or {}).get("displayName", "")
                    if not nm or nm.split()[-1].lower() != player_last:
                        continue
                    raw = ath.get("stats") or []
                    # DNP players have an empty stats array
                    if idx < len(raw) and raw[idx] not in ("", "--"):
                        try:
                            return (int(raw[idx]), label)
                        except ValueError:
                            return None
    except Exception:
        pass
    return None


def _fetch_wnba_quarter(bet: dict) -> Optional[str]:
    """Live game state for a WNBA bet: 'Q3 5:24', 'Half', 'OT 2:00', 'Final',
    or None (pregame / unknown)."""
    ev = _wnba_event_for_ticker(bet.get("ticker", "").upper())
    if not ev:
        return None
    if ev["state"] == "post":
        return "Final"
    if ev["state"] != "in":
        return None
    if "half" in (ev.get("detail") or "").lower():
        return "Half"
    p = ev.get("period")
    if not p:
        return None
    lab = f"Q{p}" if p <= 4 else ("OT" if p == 5 else f"{p - 4}OT")
    return f"{lab} {ev.get('clock') or ''}".strip()


# ── NBA (ESPN) — final + live box stats and quarter/clock for player props ───
# Added 2026-10-22: NBA props previously fell through to the MLB lookup and
# returned nothing, so no NBA bet ever showed a live or final stat. Same ESPN
# endpoints as the WNBA section above. Differences: all NBA codes are 3 letters
# (ESPN uses GS/NO/NY/SA/UTAH/WSH where Kalshi uses GSW/NOP/NYK/SAS/UTA/WAS), and
# the player is matched by TEAM + JERSEY NUMBER -- Kalshi's player code is
# <TEAM><INITIAL><LASTNAME><JERSEY> (BOSJTATUM0 = Boston, J. Tatum, #0) -- so two
# players with the same last name (e.g. the Williamses) can't be confused; a name
# match is only the fallback. ESPN's 3PT column is "made-attempted" ("0-7").
_NBA_K2ESPN = {"GSW": "GS", "NOP": "NO", "NYK": "NY", "SAS": "SA", "UTA": "UTAH", "WAS": "WSH"}
_NBA_STAT_MAP = {
    # Kalshi series -> (ESPN column, display label); PRA is PTS+REB+AST.
    "KXNBAPTS": ("PTS", "PTS"),
    "KXNBAREB": ("REB", "REB"),
    "KXNBAAST": ("AST", "AST"),
    "KXNBA3PT": ("3PT", "3PM"),
    "KXNBAPRA": ("PRA", "PRA"),
}
_nba_sb_cache:  dict = {}   # "YYYYMMDD" -> (fetched_ts, events list) -- 60s TTL
_nba_sum_cache: dict = {}   # ESPN event id -> (fetched_ts, summary json) -- 45s TTL


def _nba_scoreboard(date_iso: str) -> list:
    """ESPN NBA scoreboard for a YYYY-MM-DD (ET) date, cached 60s. Returns a list
    of {id, away, home, start, state, period, clock, detail}; state is pre/in/post.
    Serves the stale cache on fetch failure."""
    key = date_iso.replace("-", "")
    now = time.time()
    hit = _nba_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={key}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp   = (ev.get("competitions") or [{}])[0]
            byside = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            a, h   = byside.get("away", {}), byside.get("home", {})
            st = ev.get("status", {}) or {}
            events.append({
                "id":         ev.get("id"),
                "away":       (a.get("team") or {}).get("abbreviation", ""),
                "home":       (h.get("team") or {}).get("abbreviation", ""),
                "away_score": a.get("score"),
                "home_score": h.get("score"),
                "start":      ev.get("date"),
                "state":      (st.get("type") or {}).get("state", ""),
                "period":     st.get("period"),
                "clock":      st.get("displayClock"),
                "detail":     (st.get("type") or {}).get("shortDetail", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _nba_sb_cache[key] = (now, events)
    return events


def _nba_event_for_ticker(ticker: str) -> Optional[dict]:
    """Match a Kalshi NBA ticker to its ESPN scoreboard event via the 6-letter
    away+home segment (e.g. KXNBAAST-26OCT20BOSDET-... -> BOS @ DET)."""
    import re
    game_date = _parse_ticker_date(ticker)
    m = re.search(r"KXNBA[A-Z0-9]*-\d{2}[A-Z]{3}\d{2}([A-Z]{6})-", ticker.upper())
    if not game_date or not m:
        return None
    a, h = m.group(1)[:3], m.group(1)[3:]
    ea, eh = _NBA_K2ESPN.get(a, a), _NBA_K2ESPN.get(h, h)
    for ev in _nba_scoreboard(game_date):
        if ev["away"] == ea and ev["home"] == eh:
            return ev
    return None


def _lookup_nba_box_stat(bet: dict):
    """NBA counterpart of _lookup_wnba_box_stat: (value:int, label:str) or None.
    Works on live and final box scores (same ESPN summary endpoint)."""
    import re, unicodedata
    ticker = bet.get("ticker", "").upper()
    spec = _NBA_STAT_MAP.get(ticker.split("-")[0])
    if not spec:
        return None
    col, label = spec
    ev = _nba_event_for_ticker(ticker)
    if not ev or ev["state"] == "pre" or not ev.get("id"):
        return None
    pm = re.search(r"-([A-Z]+?)(\d+)-\d+$", ticker)      # player code + jersey + threshold
    team_k = pm.group(1)[:3] if pm else ""
    jersey = pm.group(2) if pm else ""
    team_e = _NBA_K2ESPN.get(team_k, team_k)
    def fold(x):
        x = unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
        return re.sub(r"[^a-z0-9]", "", x)
    name = re.sub(r"\s*\([^)]*\)\s*$", "", bet.get("matchup", "") or "")
    try:
        import urllib.request as _ur
        now = time.time()
        hit = _nba_sum_cache.get(ev["id"])
        if hit and now - hit[0] < 45:
            summ = hit[1]
        else:
            url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event={ev['id']}"
            with _ur.urlopen(url, timeout=5) as r:
                summ = json.loads(r.read())
            _nba_sum_cache[ev["id"]] = (now, summ)
        cands = []
        for tb in (summ.get("boxscore", {}) or {}).get("players", []):
            if team_e and (tb.get("team") or {}).get("abbreviation") != team_e:
                continue
            for grp in tb.get("statistics", []):
                labels = grp.get("labels") or grp.get("names") or []
                for ath in grp.get("athletes", []):
                    cands.append(((ath.get("athlete") or {}), ath.get("stats") or [], labels))
        pick = [c for c in cands if jersey and str(c[0].get("jersey")) == jersey]
        if len(pick) != 1 and name:                       # fallback: name, then unique last name
            full = [c for c in cands if fold(c[0].get("displayName")) == fold(name)]
            last = fold(name.split()[-1]) if name.split() else ""
            lastm = [c for c in cands if last and fold((c[0].get("displayName") or "").split()[-1]) == last]
            pick = full if len(full) == 1 else (lastm if len(lastm) == 1 else [])
        if len(pick) != 1:
            return None
        _, raw, labels = pick[0]
        def cell(c):
            if c not in labels or labels.index(c) >= len(raw):
                return None
            v = raw[labels.index(c)]
            return None if v in ("", "--", None) else v        # DNP rows have empty stats
        if col == "PRA":
            parts = [cell("PTS"), cell("REB"), cell("AST")]
            return (sum(int(x) for x in parts), label) if None not in parts else None
        v = cell(col)
        if v is None:
            return None
        return (int(str(v).split("-")[0]), label)         # "0-7" 3PT -> made = 0
    except Exception:
        return None


def _fetch_nba_quarter(bet: dict) -> Optional[str]:
    """Live game state for an NBA bet: 'Q3 5:24', 'Half', 'OT 2:00', 'Final', or
    None (pregame / unknown)."""
    ev = _nba_event_for_ticker(bet.get("ticker", "").upper())
    if not ev:
        return None
    if ev["state"] == "post":
        return "Final"
    if ev["state"] != "in":
        return None
    if "half" in (ev.get("detail") or "").lower():
        return "Half"
    p = ev.get("period")
    if not p:
        return None
    lab = f"Q{p}" if p <= 4 else ("OT" if p == 5 else f"{p - 4}OT")
    return f"{lab} {ev.get('clock') or ''}".strip()


# ── NHL (ESPN) — final + live goalie saves for KXNHLSAVE ─────────────────────
# Added 2026-10-25 (same shape as the NBA section above). ESPN's NHL
# abbreviations are identical to Kalshi's for all 32 teams, so no code map is
# needed. Kalshi's goalie code is <TEAM><INITIAL><LASTNAME><JERSEY> (UTASCOSSA33 =
# Utah, S. Cossa, #33); the goalie is matched by team + jersey, name as fallback.
_NHL_STAT_MAP = {"KXNHLSAVE": ("SV", "Saves")}
_nhl_sb_cache:  dict = {}
_nhl_sum_cache: dict = {}


def _nhl_scoreboard(date_iso: str) -> list:
    key = date_iso.replace("-", "")
    now = time.time()
    hit = _nhl_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard?dates={key}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp   = (ev.get("competitions") or [{}])[0]
            byside = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            a, h   = byside.get("away", {}), byside.get("home", {})
            st = ev.get("status", {}) or {}
            events.append({
                "id":     ev.get("id"),
                "away":   (a.get("team") or {}).get("abbreviation", ""),
                "home":   (h.get("team") or {}).get("abbreviation", ""),
                "state":  (st.get("type") or {}).get("state", ""),
                "period": st.get("period"),
                "clock":  st.get("displayClock"),
                "detail": (st.get("type") or {}).get("shortDetail", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _nhl_sb_cache[key] = (now, events)
    return events


def _nhl_event_for_ticker(ticker: str) -> Optional[dict]:
    """Match a Kalshi NHL ticker (KXNHLSAVE-26OCT19PITUTA-...) to its ESPN game."""
    import re
    game_date = _parse_ticker_date(ticker)
    m = re.search(r"KXNHL[A-Z0-9]*-\d{2}[A-Z]{3}\d{2}([A-Z]+)-", ticker.upper())
    if not game_date or not m:
        return None
    seg = m.group(1)
    for n in (3, 2):                       # codes are 2-3 letters (LA, NJ, SJ, TB vs PIT, UTA ...)
        a, h = seg[:n], seg[n:]
        if a in NHL_ABBR and h in NHL_ABBR:
            for ev in _nhl_scoreboard(game_date):
                if ev["away"] == a and ev["home"] == h:
                    return ev
    return None


def _lookup_nhl_box_stat(bet: dict):
    """(saves:int, 'Saves') for a KXNHLSAVE bet, or None. Works live and final."""
    import re, unicodedata
    ticker = bet.get("ticker", "").upper()
    spec = _NHL_STAT_MAP.get(ticker.split("-")[0])
    if not spec:
        return None
    col, label = spec
    ev = _nhl_event_for_ticker(ticker)
    if not ev or ev["state"] == "pre" or not ev.get("id"):
        return None
    pm = re.search(r"-([A-Z]+?)(\d+)-\d+$", ticker)
    if not pm:
        return None
    code_part, jersey = pm.group(1), pm.group(2)
    teams = [t for t in (ev["away"], ev["home"]) if code_part.startswith(t)]
    team_e = max(teams, key=len) if teams else ""
    def fold(x):
        x = unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower()
        return re.sub(r"[^a-z0-9]", "", x)
    name = re.sub(r"\s*\([^)]*\)\s*$", "", bet.get("matchup", "") or "")
    try:
        import urllib.request as _ur
        now = time.time()
        hit = _nhl_sum_cache.get(ev["id"])
        if hit and now - hit[0] < 45:
            summ = hit[1]
        else:
            url = f"https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/summary?event={ev['id']}"
            with _ur.urlopen(url, timeout=5) as r:
                summ = json.loads(r.read())
            _nhl_sum_cache[ev["id"]] = (now, summ)
        cands = []
        for tb in (summ.get("boxscore", {}) or {}).get("players", []):
            if team_e and (tb.get("team") or {}).get("abbreviation") != team_e:
                continue
            for grp in tb.get("statistics", []):
                if grp.get("name") != "goalies":
                    continue
                labels = grp.get("labels") or []
                for ath in grp.get("athletes", []):
                    cands.append(((ath.get("athlete") or {}), ath.get("stats") or [], labels))
        pick = [c for c in cands if jersey and str(c[0].get("jersey")) == jersey]
        if len(pick) != 1 and name:
            full = [c for c in cands if fold(c[0].get("displayName")) == fold(name)]
            last = fold(name.split()[-1]) if name.split() else ""
            lastm = [c for c in cands if last and fold((c[0].get("displayName") or "").split()[-1]) == last]
            pick = full if len(full) == 1 else (lastm if len(lastm) == 1 else [])
        if len(pick) != 1:
            return None
        _, raw, labels = pick[0]
        if col not in labels or labels.index(col) >= len(raw) or raw[labels.index(col)] in ("", "--", None):
            return None
        return (int(float(raw[labels.index(col)])), label)
    except Exception:
        return None


def _fetch_nhl_period(bet: dict) -> Optional[str]:
    """Live state for an NHL bet: 'P2 5:10', 'INT', 'OT 3:00', 'SO', 'Final', or None."""
    ev = _nhl_event_for_ticker(bet.get("ticker", "").upper())
    if not ev:
        return None
    if ev["state"] == "post":
        return "Final"
    if ev["state"] != "in":
        return None
    if "end of" in (ev.get("detail") or "").lower() or "intermission" in (ev.get("detail") or "").lower():
        return "INT"
    p = ev.get("period")
    if not p:
        return None
    lab = f"P{p}" if p <= 3 else ("OT" if p == 4 else "SO")
    return f"{lab} {ev.get('clock') or ''}".strip()


# ── NFL (ESPN) — live box stats + quarter/clock for player props ─────────────
# Same plumbing as the WNBA section above, adapted for football's boxscore
# shape: ESPN splits player stats into named groups (passing/rushing/
# receiving/...) each with their own labels array, unlike WNBA's single flat
# stat table -- so matching needs (group name, label), not label alone, or
# e.g. rushing YDS and receiving YDS collide. Verified live 2026-09-11
# against the real SF@LAR box score (site.api.espn.com .../nfl/summary).
# Kalshi NFL prop tickers have no time component (KXNFLREC-26SEP10SFLAR-
# LARCPARKINSON84-3), and ESPN's abbreviations differ from Kalshi's/NFL_ABBR's
# on the same two teams already found for the logo CDN (JAC->JAX, WAS->WSH).
_NFL_TEAMS_ESPN = set(NFL_ABBR.keys())
_NFL_K2ESPN     = {"JAC": "JAX", "WAS": "WSH"}
_NFL_STAT_MAP = {
    # ticker prefix -> (ESPN stat group name, ESPN column label, display label)
    "KXNFLREC":     ("receiving", "REC", "Rec"),
    "KXNFLRECYDS":  ("receiving", "YDS", "Rec Yds"),
    "KXNFLRSHYDS":  ("rushing",   "YDS", "Rush Yds"),
    "KXNFLPASSYDS": ("passing",   "YDS", "Pass Yds"),
    "KXNFLPASSTDS": ("passing",   "TD",  "Pass TDs"),
}

_nfl_sb_cache:  dict = {}   # "YYYYMMDD" -> (fetched_ts, events list) -- 60s TTL
_nfl_sum_cache: dict = {}   # ESPN event id -> (fetched_ts, summary json) -- 45s TTL


def _nfl_scoreboard(date_iso: str) -> list:
    """ESPN NFL scoreboard for a YYYY-MM-DD date, cached 60s. Returns a list of
    {id, away, home, start, state, period, clock, detail} (ESPN abbrs; state
    is pre/in/post). Serves the stale cache on fetch failure."""
    key = date_iso.replace("-", "")
    now = time.time()
    hit = _nfl_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={key}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp   = (ev.get("competitions") or [{}])[0]
            byside = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            a, h   = byside.get("away", {}), byside.get("home", {})
            st = ev.get("status", {}) or {}
            events.append({
                "id":         ev.get("id"),
                "away":       (a.get("team") or {}).get("abbreviation", ""),
                "home":       (h.get("team") or {}).get("abbreviation", ""),
                "away_score": a.get("score"),
                "home_score": h.get("score"),
                "start":      ev.get("date"),
                "state":      (st.get("type") or {}).get("state", ""),
                "period":     st.get("period"),
                "clock":      st.get("displayClock"),
                "detail":     (st.get("type") or {}).get("shortDetail", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _nfl_sb_cache[key] = (now, events)
    return events


def _nfl_event_for_ticker(ticker: str) -> Optional[dict]:
    """Match a Kalshi NFL ticker to its ESPN scoreboard event via the
    concatenated away+home team segment (e.g. SFLAR, NESEA). NFL codes are
    2-3 letters (unlike WNBA's 4-letter CONN), so try longest split first."""
    import re
    game_date = _parse_ticker_date(ticker)
    m = re.search(r"KXNFL[A-Z]*-\d{2}[A-Z]{3}\d{2}([A-Z]+)-", ticker.upper())
    if not game_date or not m:
        return None
    seg = m.group(1)
    for n in (3, 2):
        a, h = seg[:n], seg[n:]
        if a in _NFL_TEAMS_ESPN and h in _NFL_TEAMS_ESPN:
            ea, eh = _NFL_K2ESPN.get(a, a), _NFL_K2ESPN.get(h, h)
            for ev in _nfl_scoreboard(game_date):
                if ev["away"] == ea and ev["home"] == eh:
                    return ev
    return None


def _lookup_nfl_box_stat(bet: dict):
    """NFL counterpart of _lookup_wnba_box_stat: (value:int, label:str) or
    None. Works on both live and final box scores (same ESPN summary
    endpoint). Matches on (stat group, column label) since football splits
    passing/rushing/receiving into separate tables that each reuse column
    names like 'YDS' and 'TD'."""
    import re
    ticker  = bet.get("ticker", "").upper()
    # EXACT series match, not startswith: "KXNFLRECYDS-..." also starts with
    # "KXNFLREC", and the first prefix hit used to win -- so every receiving-yards
    # bet showed the receptions column (live stat "3 Rec" for a 70+ yards bet).
    mapped  = _NFL_STAT_MAP.get(ticker.split("-")[0])
    matchup = bet.get("matchup", "")
    if not mapped or not matchup:
        return None
    group_name, espn_label, display_label = mapped
    ev = _nfl_event_for_ticker(ticker)
    if not ev or ev["state"] == "pre" or not ev.get("id"):
        return None
    # Strip a "(TEAM)" disambiguator AND a trailing Jr./Sr./II/III/IV, mirroring the
    # ESPN-side strip below -- otherwise "Travis Etienne Jr." was matched on "jr."
    # and every suffixed player silently got no live/final stat.
    _mname = re.sub(r"\s*\([^)]*\)\s*$", "", matchup).strip()
    _mname = re.sub(r"\s+(Sr\.?|Jr\.?|I{2,3}|IV)$", "", _mname)
    player_last = _mname.split()[-1].lower()
    try:
        import urllib.request as _ur
        now = time.time()
        hit = _nfl_sum_cache.get(ev["id"])
        if hit and now - hit[0] < 45:
            summ = hit[1]
        else:
            url = f"https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event={ev['id']}"
            with _ur.urlopen(url, timeout=5) as r:
                summ = json.loads(r.read())
            _nfl_sum_cache[ev["id"]] = (now, summ)
        for team in (summ.get("boxscore", {}) or {}).get("players", []):
            for stat in team.get("statistics", []):
                if stat.get("name") != group_name:
                    continue
                labels = stat.get("labels") or []
                if espn_label not in labels:
                    continue
                idx = labels.index(espn_label)
                for ath in stat.get("athletes", []):
                    nm = (ath.get("athlete") or {}).get("displayName", "")
                    # Strip trailing "Sr."/"Jr."/"II"/"III" etc. so the last
                    # real surname token matches (e.g. "Deebo Samuel Sr.").
                    nm_tokens = re.sub(r"\s+(Sr\.?|Jr\.?|I{2,3}|IV)$", "", nm).split()
                    if not nm_tokens or nm_tokens[-1].lower() != player_last:
                        continue
                    raw = ath.get("stats") or []
                    if idx < len(raw) and raw[idx] not in ("", "--"):
                        try:
                            return (int(float(raw[idx])), display_label)
                        except ValueError:
                            return None
        # No row in this stat table. ESPN lists only players who recorded something
        # in the group (a back with no targets isn't in the receiving table), so a
        # player who appears in ANY other table clearly played and the stat is 0.
        # Found 2026-10-25: Kenny Gainwell 3+ rec showed no result -- 14 carries, 0 targets.
        first_init = _mname[:1].lower()
        for team in (summ.get("boxscore", {}) or {}).get("players", []):
            for stat in team.get("statistics", []):
                for ath in stat.get("athletes", []):
                    nm = (ath.get("athlete") or {}).get("displayName", "")
                    toks = re.sub(r"\s+(Sr\.?|Jr\.?|I{2,3}|IV)$", "", nm).split()
                    if toks and toks[-1].lower() == player_last and nm[:1].lower() == first_init:
                        return (0, display_label)
    except Exception:
        pass
    return None


def _fetch_nfl_quarter(bet: dict) -> Optional[str]:
    """Live game state for an NFL bet: 'Q3 5:24', 'Half', 'OT 2:00', 'Final',
    or None (pregame / unknown)."""
    ev = _nfl_event_for_ticker(bet.get("ticker", "").upper())
    if not ev:
        return None
    if ev["state"] == "post":
        return "Final"
    if ev["state"] != "in":
        return None
    if "half" in (ev.get("detail") or "").lower():
        return "Half"
    p = ev.get("period")
    if not p:
        return None
    lab = f"Q{p}" if p <= 4 else ("OT" if p == 5 else f"{p - 4}OT")
    return f"{lab} {ev.get('clock') or ''}".strip()


# ── MLB (ESPN) — live score + inning for moneyline bets ──────────────────────
# Moneyline bets (KXMLBGAME) show a live scoreline + inning just like soccer
# game lines do, sourced from ESPN's public MLB scoreboard (free, no key, same
# endpoint live and final). Matched to the bet by team names + game date, with
# start-time disambiguation for doubleheaders (two events, same teams, same day).
_mlb_sb_cache: dict = {}   # "YYYYMMDD" → (fetched_ts, events list) — 60s TTL

def _mlb_scoreboard(date_iso: str) -> list:
    """ESPN MLB scoreboard for a YYYY-MM-DD date, cached 60s. Serves stale cache
    on fetch failure."""
    key = date_iso.replace("-", "")
    now = time.time()
    hit = _mlb_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/baseball/mlb/scoreboard?dates={key}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp   = (ev.get("competitions") or [{}])[0]
            byside = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            a, h   = byside.get("away", {}), byside.get("home", {})
            at, ht = (a.get("team") or {}), (h.get("team") or {})
            st     = ev.get("status", {}) or {}
            events.append({
                "away":       at.get("abbreviation", ""),
                "home":       ht.get("abbreviation", ""),
                "away_full":  at.get("displayName", ""),
                "home_full":  ht.get("displayName", ""),
                "away_score": a.get("score"),
                "home_score": h.get("score"),
                "start":      ev.get("date"),
                "state":      (st.get("type") or {}).get("state", ""),   # pre / in / post
                "detail":     (st.get("type") or {}).get("shortDetail", ""),
                "home_logo":  ht.get("logo", ""),
                "away_logo":  at.get("logo", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _mlb_sb_cache[key] = (now, events)
    return events


def _find_mlb_espn_event(bet: dict) -> Optional[dict]:
    """Match a bet's matchup ('Away @ Home') to its ESPN MLB scoreboard event,
    by team name + ticker date; picks the closest start time so a
    doubleheader's two games don't collide. Shared by _lookup_mlb_score (live/
    final scoreline for the tracker) and _lookup_mlb_total_result (final
    combined-runs result for the settled-bet audit log) so both draw from the
    same match instead of two independent lookups."""
    import re
    def _n(s): return re.sub(r"[^a-z0-9]", "", (s or "").lower())
    matchup = bet.get("matchup", "")
    if " @ " not in matchup:
        return None
    away_m, home_m = (p.strip() for p in matchup.split(" @ ", 1))
    game_date = _parse_ticker_date(bet.get("ticker", ""))
    if not game_date:
        return None
    an, hn = _n(away_m), _n(home_m)
    cands = [ev for ev in _mlb_scoreboard(game_date)
             if ev["away_full"] and ev["home_full"]
             and (an in _n(ev["away_full"]) or _n(ev["away_full"]) in an)
             and (hn in _n(ev["home_full"]) or _n(ev["home_full"]) in hn)]
    if not cands:
        return None
    if len(cands) > 1 and bet.get("game_time"):
        try:
            _bt = datetime.fromisoformat(bet["game_time"].replace("Z", "+00:00"))
            cands.sort(key=lambda ev: abs(
                (datetime.fromisoformat(ev["start"].replace("Z", "+00:00")) - _bt).total_seconds()
            ) if ev.get("start") else 9e9)
        except (ValueError, AttributeError):
            pass
    return cands[0]


def _lookup_mlb_score(bet: dict):
    """Live state for an MLB moneyline/total/spread bet: (scoreline, status,
    home_logo, away_logo) or None."""
    ev = _find_mlb_espn_event(bet)
    if ev is None:
        return None
    matchup = bet.get("matchup", "")
    away_m, home_m = (p.strip() for p in matchup.split(" @ ", 1)) if " @ " in matchup else (None, None)
    as_, hs_ = ev.get("away_score"), ev.get("home_score")
    aabbr, habbr = ev["away"] or away_m, ev["home"] or home_m
    score  = f"{aabbr} {as_} – {hs_} {habbr}" if (as_ is not None and hs_ is not None) else None
    state  = ev.get("state")
    status = "Final" if state == "post" else (ev.get("detail") if state == "in" else None)
    if not score and not status:
        return None   # pregame — nothing live to show yet
    return (score or "—", status or "", ev.get("home_logo", ""), ev.get("away_logo", ""))


def _lookup_mlb_total_result(bet: dict) -> Optional[str]:
    """Final scoreline + combined total for a settled MLB Totals (KXMLBTOTAL)
    bet, e.g. 'DET 3 - 5 CLE  (Total 8)' — mirrors _lookup_wnba_total_result.
    None until the game is Final; this is a settled-record display, not a
    live tracker (that's _lookup_mlb_score's job)."""
    ev = _find_mlb_espn_event(bet)
    if not ev or ev.get("state") != "post":
        return None
    a_s, h_s = ev.get("away_score"), ev.get("home_score")
    if a_s is None or h_s is None:
        return None
    try:
        total = int(a_s) + int(h_s)
    except (TypeError, ValueError):
        return None
    matchup = bet.get("matchup", "")
    away_m, home_m = (p.strip() for p in matchup.split(" @ ", 1)) if " @ " in matchup else ("", "")
    aabbr, habbr = ev.get("away") or away_m, ev.get("home") or home_m
    return f"{aabbr} {a_s} - {h_s} {habbr}  (Total {total})"


def _is_mlb_game_line_bet(b: dict) -> bool:
    """True for MLB moneyline, total, or spread bets -- anything _lookup_mlb_score
    can resolve (it matches by matchup name + ticker date, not market type).

    Renamed from _is_mlb_moneyline_bet and broadened 2026-09-05: KXMLBGAME
    (moneyline) is paused and KXMLBTOTAL is the one actually live, but Totals
    bets were falling through to the generic per-player prop branch in
    _live_stats_loop instead -- which has nothing to look up for a market with
    no single player -- so Totals never got a live score, a final result, or
    real ESPN team logos. This was the live portfolio tracker gap the user
    flagged as "not set up yet."""
    return (b.get("mkt_type") in ("moneyline", "total", "spread")
            and b.get("ticker", "").upper().startswith(("KXMLBGAME", "KXMLBTOTAL", "KXMLBSPREAD")))


# ── Soccer (ESPN) — live score, match clock, logos for ALL leagues ───────────
# Generalized over MLS + Argentina + Brazil. The bet's `matchup` is always
# Pinnacle-canonical team names (scan_soccer sets it from the matched game), so
# we match to the ESPN scoreboard by NAME + date rather than per-league id maps
# — the same safe name approach the scanner uses. The ESPN league key is chosen
# from the ticker prefix. ESPN's scoreboard carries team logo URLs directly, so
# one match yields score, clock, AND logos for every league uniformly.
_SOCCER_ESPN_LEAGUE = {
    "KXMLS": "usa.1", "KXARGPREMDIV": "arg.1",
    "KXBRASILEIROB": "bra.2", "KXBRASILEIRO": "bra.1",   # longest-first (see below)
    "KXLIGAMX": "mex.1", "KXCONMEBOLSUD": "conmebol.sudamericana",
    "KXCHLLDP": "chi.1", "KXLALIGA": "esp.1", "KXEPL": "eng.1",
}
# Match longest prefix first so KXBRASILEIROB* (Serie B) resolves to bra.2 before
# the shorter KXBRASILEIRO (Serie A → bra.1) prefix can shadow it.
_SOCCER_ESPN_PREFIXES = sorted(_SOCCER_ESPN_LEAGUE, key=len, reverse=True)
# mkt_type prefix → display league name (mkt_type is "<prefix>_moneyline/_total").
_SOCCER_LEAGUE_NAMES = {"mls": "MLS", "arg": "Argentina", "bra": "Brazil",
                        "lmx": "Liga MX", "brb": "Brazil B", "sud": "Sudamericana", "chl": "Chile",
                        "lal": "La Liga", "epl": "EPL"}
_soccer_sb_cache: dict = {}   # (espn_league, "YYYYMMDD") → (ts, events) 60s TTL


def _soccer_espn_league_for_ticker(ticker: str) -> Optional[str]:
    tu = ticker.upper()
    for pfx in _SOCCER_ESPN_PREFIXES:
        if tu.startswith(pfx):
            return _SOCCER_ESPN_LEAGUE[pfx]
    return None


def _soccer_scoreboard(espn_league: str, date_iso: str) -> list:
    """ESPN soccer scoreboard for a league+date, cached 60s. Each event carries
    team names, abbrs, logo URLs, scores, and game state. Stale cache on error."""
    key = (espn_league, date_iso.replace("-", ""))
    now = time.time()
    hit = _soccer_sb_cache.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        import urllib.request as _ur
        url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{espn_league}/scoreboard?dates={key[1]}"
        with _ur.urlopen(url, timeout=5) as r:
            data = json.loads(r.read())
        events = []
        for ev in data.get("events", []):
            comp = (ev.get("competitions") or [{}])[0]
            teams = {c.get("homeAway"): c for c in comp.get("competitors", [])}
            h, a = teams.get("home", {}), teams.get("away", {})
            st = ev.get("status", {}) or {}
            events.append({
                "home_name": (h.get("team") or {}).get("displayName", ""),
                "away_name": (a.get("team") or {}).get("displayName", ""),
                "home_abbr": (h.get("team") or {}).get("abbreviation", ""),
                "away_abbr": (a.get("team") or {}).get("abbreviation", ""),
                "home_logo": (h.get("team") or {}).get("logo", ""),
                "away_logo": (a.get("team") or {}).get("logo", ""),
                "home_score": h.get("score"),
                "away_score": a.get("score"),
                "state":  (st.get("type") or {}).get("state", ""),
                "clock":  st.get("displayClock"),
                "detail": (st.get("type") or {}).get("shortDetail", ""),
            })
    except Exception:
        return hit[1] if hit else []
    _soccer_sb_cache[key] = (now, events)
    return events


def _soccer_espn_event(bet: dict) -> Optional[dict]:
    """Match a soccer bet to its ESPN scoreboard event by team names + date.
    matchup is 'Away @ Home' (Pinnacle names); require BOTH to name-match a
    unique ESPN event within ±1 day. Fail-safe (None) on any ambiguity."""
    import re, datetime as _dt
    lg = _soccer_espn_league_for_ticker(bet.get("ticker", ""))
    gd = _parse_ticker_date(bet.get("ticker", ""))
    matchup = bet.get("matchup", "")
    if not lg or not gd or " @ " not in matchup:
        return None
    away_n, home_n = matchup.split(" @ ", 1)
    import unicodedata as _ud
    def _fold(s):   # strip accents so Pinnacle "Atletico" matches ESPN "Atlético"
        return "".join(c for c in _ud.normalize("NFKD", s) if not _ud.combining(c))
    def nm(a, b):
        a, b = _fold(a), _fold(b)
        na, nb = re.sub(r"[^a-z0-9]", "", a.lower()), re.sub(r"[^a-z0-9]", "", b.lower())
        if not na or not nb:
            return False
        if na in nb or nb in na:
            return True
        ta = [t for t in re.findall(r"[a-z]+", a.lower()) if len(t) > 2]
        return bool(ta) and all(t in set(re.findall(r"[a-z]+", b.lower())) for t in ta)
    base = _dt.date.fromisoformat(gd)
    cands = []
    for off in (0, -1, 1):
        for ev in _soccer_scoreboard(lg, (base + _dt.timedelta(days=off)).isoformat()):
            hset = [n for n in (ev["home_name"], ev["away_name"]) if nm(home_n, n)]
            aset = [n for n in (ev["home_name"], ev["away_name"]) if nm(away_n, n)]
            if hset and aset and set(hset) != set(aset):
                cands.append(ev)
        if cands:
            break
    return cands[0] if len(cands) == 1 else None


def _lookup_soccer_state(bet: dict):
    """Live state for a soccer bet: (scoreline, clock, home_logo, away_logo) or
    None (pre-game / unmatched). Works live and final (same ESPN endpoint)."""
    ev = _soccer_espn_event(bet)
    if not ev:
        return None
    logos = (ev.get("home_logo") or "", ev.get("away_logo") or "")
    if ev["state"] == "pre":
        return ("", "", logos[0], logos[1])   # logos only, no score yet
    hs, as_ = ev.get("home_score"), ev.get("away_score")
    scoreline = ""
    if hs is not None and as_ is not None:
        scoreline = f"{ev['away_abbr']} {as_} - {hs} {ev['home_abbr']}"
    if ev["state"] == "post":
        clock = "Full Time"
    else:
        det = (ev.get("detail") or "").lower()
        clock = "HT" if "half" in det else (ev.get("clock") or "Live")
    return (scoreline, clock, logos[0], logos[1])


def _soccer_clock_minutes(ev: dict):
    """(minutes_elapsed, is_final) from an ESPN soccer event. 'Full Time'/post →
    (90, True); half → (45, False); '45'+4'' → 49; plain '51'' → 51."""
    if ev.get("state") == "post":
        return 90.0, True
    det = (ev.get("detail") or "").lower()
    if "half" in det:
        return 45.0, False
    import re as _re
    nums = _re.findall(r"\d+", ev.get("clock") or "")
    return (float(sum(int(x) for x in nums)) if nums else 0.0), False


def _soccer_total_live_status(bet: dict, ev: dict) -> Optional[dict]:
    """For an in-play/finished soccer TOTALS bet, decide from the live score
    whether the market is already resolved (→ must be excluded from the active
    feed) or, if still live, its correctly time-adjusted fair/edge (goals scored
    for sure + λ scaled by minutes remaining). None for pre-game / non-totals.

    Returns {"resolved": True, "over_won": bool} for decided markets, or
    {"resolved": False, "live_fair": f, "live_edge_pct": e} for live ones."""
    if not bet.get("mkt_type", "").endswith("_total") or ev is None:
        return None
    hs, as_ = ev.get("home_score"), ev.get("away_score")
    if ev.get("state") == "pre" or hs is None or as_ is None:
        return None
    try:
        goals = int(hs) + int(as_)
    except (TypeError, ValueError):
        return None
    # rung line from the bet
    line = bet.get("kalshi_line")
    if line is None:
        import re as _re
        m = _re.search(r"([0-9]+\.5)", bet.get("title", "") or "")
        if not m:
            return None
        line = float(m.group(1))
    minutes, is_final = _soccer_clock_minutes(ev)
    resolved, over_won = total_market_resolved(float(line), goals, is_final)
    if resolved:
        return {"resolved": True, "over_won": bool(over_won)}
    # still live & undecided — re-price off remaining goals. Recover the pregame
    # λ from the rung + the stored pregame over-prob (fair is the bet SIDE fair).
    side = bet.get("side", "YES")
    fair = bet.get("fair")
    kalshi = bet.get("kalshi")
    if fair is None or kalshi is None:
        return None
    p_over_pre = fair if side == "YES" else 1.0 - fair
    lam = fit_poisson_lambda(float(line), p_over_pre)
    if lam is None:
        return None
    p_over_live = poisson_live_over_prob(float(line), lam, goals, minutes)
    side_fair = p_over_live if side == "YES" else 1.0 - p_over_live
    return {"resolved": False, "live_fair": round(side_fair, 4),
            "live_edge_pct": round((side_fair - kalshi) * 100, 1)}


def _soccer_btts_live_status(bet: dict, ev: dict) -> Optional[dict]:
    """BTTS counterpart of _soccer_total_live_status. BTTS is DECIDED the moment
    both teams have scored (YES certain) — showing a pregame NO edge on a 1-1
    game is the same impossible-fair bug as a decided total. While undecided,
    re-price off the per-team rates scaled by time left: a team that hasn't
    scored needs P(≥1 goal in the remaining minutes)."""
    if not bet.get("mkt_type", "").endswith("_btts") or ev is None:
        return None
    hs, as_ = ev.get("home_score"), ev.get("away_score")
    if ev.get("state") == "pre" or hs is None or as_ is None:
        return None
    try:
        hs, as_ = int(hs), int(as_)
    except (TypeError, ValueError):
        return None
    if hs >= 1 and as_ >= 1:
        return {"resolved": True, "over_won": True}      # both scored — YES certain
    minutes, is_final = _soccer_clock_minutes(ev)
    if is_final:
        return {"resolved": True, "over_won": False}     # FT without both scoring
    lh, la = bet.get("lambda_home"), bet.get("lambda_away")
    kalshi = bet.get("kalshi")
    if lh is None or la is None or kalshi is None:
        return None      # legacy bet flagged before λ was stored — can't re-price
    import math as _math
    frac = max(0.0, min(1.0, (90.0 - minutes) / 90.0))
    p_h = 1.0 if hs >= 1 else (1.0 - _math.exp(-lh * frac))
    p_a = 1.0 if as_ >= 1 else (1.0 - _math.exp(-la * frac))
    p_yes = p_h * p_a
    side_fair = p_yes if bet.get("side", "YES") == "YES" else 1.0 - p_yes
    return {"resolved": False, "live_fair": round(side_fair, 4),
            "live_edge_pct": round((side_fair - kalshi) * 100, 1)}


def _is_soccer_bet(b: dict) -> bool:
    """True for any MLS/Argentina/Brazil moneyline or total bet."""
    mt = b.get("mkt_type", "")
    if mt.split("_")[0] in _SOCCER_LEAGUE_NAMES and \
            (mt.endswith("_moneyline") or mt.endswith("_total") or mt.endswith("_btts")):
        return True
    return _soccer_espn_league_for_ticker(b.get("ticker", "")) is not None


# ── Live in-game stat cache (refreshed by a background loop) ──────────────────
_live_stats: dict = {}                 # bet_id → display string like "4 K · needs 6+"
_live_stats_lock = threading.Lock()

def _live_stats_loop():
    """Every 60s, refresh live in-game stats for open prop bets whose game has
    started. Reads the live MLB box score (or ESPN box score for WNBA props);
    rate-limited and self-contained."""
    import time as _t
    while True:
        try:
            now = datetime.now(timezone.utc)
            with _bets_lock:
                inplay = []
                for b in _bets:
                    if b.get("status") != "open" or not (
                            b.get("mkt_type") in ("prop", "wnba_prop", "nba_prop", "nhl_prop")
                            or _is_soccer_bet(b) or _is_mlb_game_line_bet(b)):
                        continue
                    gt = b.get("game_time")
                    started = False
                    if gt:
                        try:
                            started = datetime.fromisoformat(gt.replace("Z", "+00:00")) <= now
                        except (ValueError, AttributeError):
                            started = False
                    # Soccer bets are included pre-game too, so their team logos
                    # load immediately (ESPN returns logos before kickoff); props
                    # only once the box score exists (game started).
                    if started or _is_soccer_bet(b):
                        inplay.append(dict(b))   # shallow copy — don't hold the lock during HTTP
            fresh = {}
            for b in inplay:
                if _is_soccer_bet(b):
                    # Game lines: live tracker = scoreline + match clock + logos (ESPN).
                    # For totals, also compute live resolution / time-adjusted fair
                    # so the feed can drop decided markets and re-price live ones
                    # (the ESPN scoreboard is cached, so the extra lookup is free).
                    ev = _soccer_espn_event(b)
                    st = _lookup_soccer_state(b)
                    entry = {}
                    if st:
                        entry = {"stat": st[0], "inning": st[1],
                                 "home_logo": st[2], "away_logo": st[3]}
                    ms = (_soccer_total_live_status(b, ev)
                          or _soccer_btts_live_status(b, ev))
                    if ms:
                        entry["market_status"] = ms
                    # A finished match decides EVERY market on it (moneyline,
                    # totals, BTTS) — flag it so the feed drops the row instead
                    # of showing a pregame edge on a completed game.
                    if ev is not None and ev.get("state") == "post":
                        entry["game_final"] = True
                    if entry:
                        fresh[b["id"]] = entry
                elif _is_mlb_game_line_bet(b):
                    # MLB moneyline/total/spread: live scoreline + inning + logos
                    # from ESPN. _lookup_mlb_score reports "Final" once the game
                    # ends, so this also covers the final-result display.
                    st = _lookup_mlb_score(b)
                    if st:
                        fresh[b["id"]] = {"stat": st[0], "inning": st[1],
                                          "home_logo": st[2], "away_logo": st[3]}
                else:
                    r = _lookup_box_stat(b)
                    inning = _fetch_game_inning(b)
                    if r or inning:
                        fresh[b["id"]] = {
                            "stat":   _live_stat_text(b, r[0], r[1]) if r else None,
                            "inning": inning,
                        }
                _t.sleep(0.3)
            with _live_stats_lock:
                _live_stats.clear()
                _live_stats.update(fresh)
        except Exception as _e:
            print(f"  live-stats loop error: {_e}")
        _t.sleep(60)


def _resolve_from_score(bet: dict, score_index: dict) -> Optional[bool]:
    """
    For spread/total bets, determine win/loss from final scores.
    Returns True (won), False (lost), or None (can't determine).
    """
    import re
    def _n(s): return re.sub(r"[^a-z0-9]", "", s.lower())

    matchup  = bet.get("matchup", "")
    # Parse game date from ticker so we never resolve against the wrong day's
    # result (e.g. same teams in a 3-game series, yesterday's score ≠ today's).
    ticker    = bet.get("ticker", "")
    game_date = _parse_ticker_date(ticker)   # "YYYY-MM-DD" or None
    base_key  = _n(matchup.replace(" @ ", "@"))
    dated_key = base_key + "_" + game_date if game_date else None

    # Prefer the date-specific entry; fall back to undated only if no dated match
    game = (score_index.get(dated_key) if dated_key else None) or score_index.get(base_key)
    if game is None:
        return None
    # If we got an undated match, verify the game date matches the ticker date
    # to avoid cross-series contamination.
    if dated_key and game.get("game_date") and game_date:
        if game["game_date"] != game_date:
            return None   # wrong day — don't resolve yet

    mkt_type = bet.get("mkt_type", "")
    side     = bet.get("side", "")
    title    = bet.get("title", "")

    # Detect totals by mkt_type field OR by ">X" threshold pattern in title
    is_total = mkt_type == "total" or bool(re.search(r">\s*\d+\.?\d*", title))

    if is_total:
        # Extract threshold from title: looks for e.g. ">8.5" or "(>8.5)"
        m = re.search(r">(\d+\.?\d*)", title)
        if not m:
            return None
        threshold = float(m.group(1))
        over_result = game["total"] > threshold
        if side == "YES":
            return over_result
        else:  # NO = under
            return not over_result

    elif mkt_type == "spread":
        # Title format: "{Team} wins by over {X} runs/goals?"
        # YES = team wins by more than X; NO = team does NOT win by more than X.
        m = re.search(r"(\d+\.?\d*)\s*(?:runs|goals)", title)
        if not m:
            return None
        threshold = float(m.group(1))
        # Figure out which team the spread references
        team_in_title = title.split(" wins by")[0].strip().lower()
        home_name = game["home"].lower()
        away_name = game["away"].lower()
        # Match by substring (e.g. "Toronto" in "Toronto Blue Jays")
        if team_in_title in home_name or home_name.startswith(team_in_title):
            team_margin = game["home_score"] - game["away_score"]
        elif team_in_title in away_name or away_name.startswith(team_in_title):
            team_margin = game["away_score"] - game["home_score"]
        else:
            return None
        covers = team_margin > threshold
        return covers if side == "YES" else not covers

    return None


def _clv_pct(clv_pp: float, entry_k: float) -> Optional[float]:
    """ROI form of CLV: how much the entry price appreciated vs fair value at close.
    clv_pp  — raw pp difference (closing_pin - entry_k), already computed
    entry_k — Kalshi entry price in cents (e.g. 42.0)
    Returns percentage ROI rounded to 2dp, or None if inputs are invalid.
    Example: clv_pp=5.3, entry_k=42.0 → (5.3/42.0)*100 = +12.62%
    """
    if not entry_k or clv_pp is None:
        return None
    return round((clv_pp / entry_k) * 100, 2)


def _true_clv_incl_spread(b: dict) -> Optional[float]:
    """The PRE-2026-11-01 CLV definition, kept as a secondary "incl. spread" figure:
    Kalshi's own tradeable price, entry vs close, side-aware (for NO bets
    close_side = 100 - closing_yes_pct), compared on the price we PAID (ask) at
    entry vs the same-side ask at the last poll before start.

    Flaw: the closing-side quote widens in the final minutes (market makers pull
    liquidity), which pushes the ask up / bid down on every bet and reads as CLV
    even when the market never moved -- on 43 NBA bets +3.3c of ask/bid CLV was
    -1.9c real movement + 5.2c spread widening. See kalshi_clv_mid.py."""
    cy  = b.get("closing_yes_pct")
    kpx = b.get("kalshi_price")
    if cy is None or kpx is None:
        return None
    entry_side = kpx * 100
    close_side = (100 - cy) if b.get("side") == "NO" else cy
    return close_side - entry_side


def _true_clv(b: dict) -> Optional[float]:
    """The one honest definition of CLV (restated 2026-11-01): how far KALSHI's
    own quote MIDPOINT moved from the moment we bet to the last tight quote before
    game start, side-aware (YES: close_mid - entry_mid; NO: entry_mid - close_mid).
    Positive = the market moved toward us after we bet.

    Midpoints, not the price paid: comparing entry ask to closing ask counts
    closing-spread widening as CLV (see _true_clv_incl_spread). Closing quotes
    wider than kalshi_clv_mid.MAX_CLOSE_SPREAD_C are skipped (a pulled quote's
    midpoint means nothing). entry_mid_pct / close_mid_pct come from Kalshi 1-minute
    candlesticks (_backfill_clv_mid); bets without them return None and are left out
    of every CLV average rather than mixed in under the old definition.

    Independent of clv_source / the persisted `clv` field -- that field means
    different things per source ("pin" = Pinnacle close minus Kalshi entry, a
    cross-market comparison, runs ~4-5x higher and does not predict profit).
    "Value vs Pin" stays a separate, intentionally cross-market metric."""
    return _mid_clv(b.get("entry_mid_pct"), b.get("close_mid_pct"), b.get("side", "YES"))


def _check_resolutions():
    """
    Settle open bets via two methods:
      1. Scores-based (free, instant): for total bets after game ends.
      2. Kalshi API result field: for all bet types after Kalshi resolves.
    Only checks bets flagged > 3 hours ago.
    """
    with _bets_lock:
        open_bets = [b for b in _bets if b["status"] == "open"]

    if not open_bets:
        return

    # Guard: only attempt resolution when the game could plausibly have finished.
    # Primary check — game start time from ticker + 3.5h buffer.
    # This prevents doubleheader confusion (game-1 score resolving game-2 bet on
    # the same date) and timezone mismatches in the ticker time encoding.
    # Fallback (when ticker time can't be parsed): flagged_at + 4h.
    from datetime import timedelta as _td
    now_utc = datetime.now(timezone.utc)
    def _game_should_be_over(bet: dict) -> bool:
        game_start = _parse_ticker_start_time(bet.get("ticker", ""))
        if game_start:
            # game_start is true UTC (ET→UTC conversion done in _parse_ticker_start_time).
            # Add 3.5h for typical game duration + buffer before attempting resolution.
            return now_utc >= game_start + _td(hours=3.5)
        # Fallback when ticker time can't be parsed: must be flagged ≥6h ago.
        # Bets are typically flagged hours before game start, so 6h is conservative
        # enough to avoid premature resolution even for day games.
        flagged = datetime.fromisoformat(bet["flagged_at"])
        if flagged.tzinfo is None:
            flagged = flagged.replace(tzinfo=timezone.utc)
        return now_utc >= flagged + _td(hours=6)

    to_check = [b for b in open_bets if _game_should_be_over(b)]

    if not to_check:
        return

    # ── Method 1: Score-based settlement (totals only, free) ─────────────────
    score_index = _build_score_index()
    resolved = 0
    score_resolved_ids = set()

    for bet in to_check:
        side_won = _resolve_from_score(bet, score_index)
        if side_won is None:
            continue
        k = bet["kalshi_price"]
        with _bets_lock:
            for b in _bets:
                if b["id"] == bet["id"]:
                    b["status"]      = "won" if side_won else "lost"
                    b["resolved_at"] = datetime.now(timezone.utc).isoformat()
                    b["resolved_by"] = "score"
                    if _wants_actual_result(b) and not b.get("actual_result"):
                        b["actual_result"] = _fetch_actual_stat(b)
                    # Kelly P&L — use paper_stake as the bet size
                    ps = b.get("paper_stake") or 0.0
                    kelly_pnl = round(ps * (1 - k) / k, 2) if side_won else round(-ps, 2)
                    b["pnl"]       = kelly_pnl   # unified: pnl IS kelly pnl
                    b["paper_pnl"] = kelly_pnl
                    # CLV — prefer true CLV vs Pinnacle; fall back to Kalshi drift
                    closing_pin = b.get("closing_pin_pct")
                    entry_k     = b.get("kalshi_price", 0) * 100
                    if closing_pin is not None and entry_k:
                        _clv = round(closing_pin - entry_k, 1)
                        b["clv"]     = _clv
                        b["clv_pct"] = _clv_pct(_clv, entry_k)
                    else:
                        closing_yes = b.get("closing_yes_pct")
                        entry_yes   = b.get("kalshi_yes_at_flag")
                        if closing_yes is not None and entry_yes is not None:
                            _clv = round(
                                closing_yes - entry_yes if b["side"] == "YES"
                                else entry_yes - closing_yes, 1
                            )
                            b["clv"]     = _clv
                            b["clv_pct"] = _clv_pct(_clv, entry_yes)
                    break
        score_resolved_ids.add(bet["id"])
        resolved += 1

    # ── Method 2: Kalshi API result (spreads, props, remaining totals) ────────
    remaining = [b for b in to_check if b["id"] not in score_resolved_ids]
    for bet in remaining[:20]:  # cap at 20 Kalshi API calls per cycle
        try:
            time.sleep(0.25)
            data = kalshi_get(f"/markets/{bet['ticker']}")
            mkt = data.get("market", {})
            result = mkt.get("result", "")
            if not result:
                continue
            # Kalshi settled this market to something other than a clean yes/no —
            # e.g. a fair-market-price VOID (batter scratched / no plate appearance,
            # per TB rules_secondary; also walkovers etc. on other markets). Before
            # 2026-07-14 this fell through to `status="lost"` below and silently
            # booked a void as a loss. Log it as a void instead: no win/loss, no
            # P&L, stake freed (every aggregation keys on status in won/lost/open),
            # and fire a Discord heads-up so it doesn't pass unnoticed.
            if result not in ("yes", "no"):
                with _bets_lock:
                    for b in _bets:
                        if b["id"] == bet["id"]:
                            b["status"]      = "void"
                            b["resolved_at"] = datetime.now(timezone.utc).isoformat()
                            b["resolved_by"] = "kalshi_void"
                            b["pnl"]         = 0.0
                            b["paper_pnl"]   = 0.0
                            b["void_result"] = result   # audit: what Kalshi returned
                            break
                try:
                    send_discord(None, f"↩️ **Void settle** `{bet['ticker']}` — Kalshi "
                                       f"result={result!r}; logged as void (no P&L, stake "
                                       f"freed), not a loss. Verify against Kalshi.")
                except Exception:
                    pass
                resolved += 1
                continue
            side_won = (result == "yes" and bet["side"] == "YES") or \
                       (result == "no"  and bet["side"] == "NO")
            k = bet["kalshi_price"]
            # CLV — primary: true CLV vs Pinnacle closing line.
            # Grab the stored closing_pin_pct (filled by _capture_clv_prices).
            # Fall back to last_pin_pct in edge history, then Kalshi drift.
            #
            # Pin-close CLV is only valid for market types the Pinnacle close
            # lookup actually supports (game totals) — same gate as
            # _maybe_fetch_pre_close_pinnacle. For props/spread/moneyline no
            # real Pinnacle close is ever fetched: the stored closing_pin_pct
            # should not exist, and the edge-history last_pin_pct is just the
            # most recent SCAN-time snapshot, not a close. Falling back to it
            # here fabricated CLV at settlement (Shepard REB: neutralized to 0,
            # then this fallback re-wrote clv=+10 from a scan-time 49.0) — the
            # same mislabel bug as the pre-close path, via a second door.
            _pin_close_ok = bet.get("mkt_type", "total") in ("total", "")
            with _bets_lock:
                bet_pin_close = next(
                    (b.get("closing_pin_pct") for b in _bets if b["id"] == bet["id"]),
                    None,
                ) if _pin_close_ok else None
                bet_closing = next(
                    (b.get("closing_yes_pct") for b in _bets if b["id"] == bet["id"]),
                    None,
                )
            if bet_pin_close is None and _pin_close_ok:
                ek = _edge_key(bet)
                with _edge_history_lock:
                    hist = _edge_price_history.get(ek, {})
                    bet_pin_close = hist.get("last_pin_pct")
            if bet_closing is None:
                ek = _edge_key(bet)
                with _edge_history_lock:
                    hist = _edge_price_history.get(ek, {})
                    bet_closing = hist.get("last_kalshi_pct")

            entry_k   = bet.get("kalshi_price", 0) * 100
            entry_yes = bet.get("kalshi_yes_at_flag")
            clv = None
            clv_pct_val = None
            if bet_pin_close is not None and entry_k:
                # True CLV: Pinnacle side-prob at close minus Kalshi entry price.
                # Positive = sharp market agreed your edge was real at close.
                clv = round(bet_pin_close - entry_k, 1)
                clv_pct_val = _clv_pct(clv, entry_k)
            elif bet_closing is not None and entry_yes is not None:
                # Fallback: Kalshi drift (side-appropriate ask/bid prices)
                clv = round(bet_closing - entry_yes if bet["side"] == "YES"
                            else entry_yes - bet_closing, 1)
                clv_pct_val = _clv_pct(clv, entry_yes)
            closing_yes = bet_closing
            with _bets_lock:
                for b in _bets:
                    if b["id"] == bet["id"]:
                        b["status"]          = "won" if side_won else "lost"
                        b["resolved_at"]     = datetime.now(timezone.utc).isoformat()
                        b["resolved_by"]     = "kalshi"
                        if _wants_actual_result(b) and not b.get("actual_result"):
                            b["actual_result"] = _fetch_actual_stat(b)
                        if closing_yes is not None:
                            b["closing_yes_pct"] = closing_yes
                        if bet_pin_close is not None:
                            b["closing_pin_pct"] = bet_pin_close
                        # Only overwrite CLV if we actually computed one —
                        # never clobber a previously captured CLV with None.
                        if clv is not None:
                            b["clv"]     = clv
                            b["clv_pct"] = clv_pct_val
                        # Kelly P&L — unified: pnl IS paper_pnl
                        ps = b.get("paper_stake") or 0.0
                        kelly_pnl = round(ps * (1 - k) / k, 2) if side_won else round(-ps, 2)
                        b["pnl"]       = kelly_pnl
                        b["paper_pnl"] = kelly_pnl
                        break
            resolved += 1
        except Exception as exc:
            print(f"  Resolution check error ({bet['ticker']}): {exc}")

    if resolved:
        with _bets_lock:
            _save_bets(_bets)
        print(f"  Resolved {resolved} bet(s)")


def _infer_mkt_type(b: dict) -> str:
    """Infer raw market type ('spread'/'total'/'moneyline') from a bet or edge dict."""
    mtype = b.get("mkt_type", "")
    if mtype:
        return mtype
    ticker = b.get("ticker", "").upper()
    title  = b.get("title", "").lower()
    if "SPREAD" in ticker:
        return "spread"
    if "TOTAL" in ticker:
        return "total"
    if "ML" in ticker:
        return "moneyline"
    if "runs scored" in title or ("over" in title and "." in title):
        return "total"
    if "wins by" in title:
        return "spread"
    return ""


# Calibration penalty: min settled bets in a bucket before it can apply, and the
# overconfidence gap (realized win rate below the model's claimed win prob) that
# triggers a half-stake. Calibration is noisy, so require a real sample.
_CALIB_PENALTY_MIN_SAMPLE = 20
_CALIB_PENALTY_GAP        = 0.05   # halve stake if realized runs >=5pp under claimed


def _calib_bucket(b: dict) -> str:
    """Sizing bucket for the calibration penalty: the Kalshi series prefix
    (KXMLBKS, KXMLBTB, KXMLBTOTAL, ...) so props are split by stat type instead
    of lumped as one 'prop'. Without this, TB's overconfidence is diluted by the
    calibrated strikeout book and never triggers a penalty. Falls back to the
    coarse market type for anything without a series ticker."""
    ticker = b.get("ticker", "")
    if ticker:
        series = ticker.split("-")[0].upper()
        if series in _NBA_PROP_PREFIXES:
            # Off-line (count model) and exact-line NBA props are different pricing
            # methods with opposite calibration (+3.6pp vs -11.5pp at go-live). A
            # shared per-series bucket would let the overconfident exact bets
            # halve the off-line stakes (or hide behind them), so split them.
            return series + ("|OFFLINE" if _is_nba_offline(b) else "|EXACT")
        return series
    return _infer_mkt_type(b) or "other"


def _get_clv_multipliers() -> dict:
    """Per-bucket Kelly confidence multipliers from CALIBRATION history.

    Gated on calibration since 2026-07-20, NOT CLV. CLV (in either form) does not
    separate good markets from bad — Total Bases carries strongly positive CLV
    yet loses money and runs ~11pp overconfident. Calibration is the signal that
    distinguishes them: realized win rate vs. the win prob the model claimed.
    (Function name + the persisted `clv_mult_applied` field keep the 'clv' label
    only to avoid a schema/JS rename; the logic is calibration.)

    Logic:
      • Group settled bets (incl. shadow — they carry real outcomes) by
        _calib_bucket, needing a model fair to score.
      • gap = realized win rate − mean claimed win prob (side model-fair).
      • Bucket with ≥ _CALIB_PENALTY_MIN_SAMPLE bets AND gap ≤ −_CALIB_PENALTY_GAP
        (systematically overconfident) → 0.5x until it recovers; else 1.0x.
      • Asymmetric by design: under-sizing a fine market is cheap, full-sizing a
        miscalibrated one is not — so penalize on the point estimate, not on full
        statistical significance.

    Returns dict like {"KXMLBKS": 1.0, "KXMLBTB": 0.5}.
    """
    with _bets_lock:
        settled = [b for b in _bets
                   if b["status"] in ("won", "lost")
                   and b.get("clv_source") != "corrupted_utc"
                   and b.get("fair") is not None]

    by_bucket: dict = {}
    for b in settled:
        by_bucket.setdefault(_calib_bucket(b), []).append(b)

    multipliers: dict = {}
    for bucket, bets in by_bucket.items():
        if len(bets) < _CALIB_PENALTY_MIN_SAMPLE:
            continue
        # stored `fair` is already the bet-side fair (scanner sets f_side=fair_under
        # for NO), so use it directly — do NOT 1-flip for NO.
        claimed  = sum(b["fair"] for b in bets) / len(bets)
        realized = sum(1 for b in bets if b["status"] == "won") / len(bets)
        multipliers[bucket] = 0.5 if (realized - claimed) <= -_CALIB_PENALTY_GAP else 1.0

    return multipliers


# ── Kelly sizing (module-level single source) ─────────────────────────────────
# Extracted so BOTH the performance panel (the "sizing-model diagnostic" =
# total_kelly_pct) and the /api/roi chart compute per-bet Kelly P&L identically —
# otherwise the chart and the diagnostic silently diverge. _get_performance's
# nested _kelly_frac/_kelly_pnl now delegate here. clv_mults is passed in (from
# _get_clv_multipliers()) so this stays pure. Displays each bet at the fraction/
# cap STAMPED at placement (freeze) — a policy change never re-sizes history.
def _std_kelly_frac(b: dict, clv_mults: dict) -> float:
    k = b.get("kalshi_price", 0.5)
    e = b.get("edge_pct", 0) / 100.0
    if k <= 0 or k >= 1 or e <= 0:
        return 0.0
    full_kelly = e / (1.0 - k)
    if b.get("time_mult_applied") is not None:
        time_mult = b["time_mult_applied"]
    else:
        _flagged = b.get("flagged_at")
        _gt      = b.get("game_time")
        if b["status"] in ("won", "lost") and _flagged and _gt:
            try:
                _hrs = (datetime.fromisoformat(_gt.replace("Z", "+00:00")) -
                        datetime.fromisoformat(_flagged.replace("Z", "+00:00"))).total_seconds() / 3600
                if _hrs > 24:   time_mult = 0.25
                elif _hrs > 12: time_mult = 0.75
                elif _hrs >= 4: time_mult = 1.00
                else:           time_mult = 0.50
            except (ValueError, AttributeError):
                time_mult = _time_kelly_mult(b.get("game_time"))
        else:
            time_mult  = _time_kelly_mult(b.get("game_time"))
    clv_mult = clv_mults.get(_calib_bucket(b), 1.0)
    # freeze_exception bypasses the high-edge zero-out below: a bet the user
    # has explicitly case-by-case overruled (e.g. Pecko, 2026-08-31 -- vetted
    # before the outcome was known, not an automatic pass for every high-edge
    # bet) should count in the Kelly-P&L readouts using its own stamped
    # fraction/cap, not silently re-derive 0% from the raw edge alone. shadow
    # alone doesn't gate this function at all, so unshadowing a bet elsewhere
    # isn't sufficient on its own -- this check has to live here too.
    if not b.get("freeze_exception"):
        if b.get("ticker", "").upper().startswith("KXMLBTB") and b.get("raw_edge_pct", 0) >= TB_HIGH_EDGE_THRESHOLD:
            return 0.0
        if b.get("ticker", "").upper().startswith("KXMLBOUTS") and b.get("raw_edge_pct", 0) >= OUTS_HIGH_EDGE_THRESHOLD:
            return 0.0
    _fraction = b.get("kelly_fraction_applied", PAPER_KELLY_FRACTION)
    _cap      = b.get("kelly_cap_applied", PAPER_KELLY_CAP)
    return min(full_kelly * _fraction * time_mult * clv_mult, _cap)


def _std_kelly_pnl(b: dict, clv_mults: dict) -> Optional[float]:
    """Per-bet P&L as fraction-of-bankroll under CLV-adjusted Kelly sizing."""
    if b["status"] not in ("won", "lost"):
        return None
    f = _std_kelly_frac(b, clv_mults)
    k = b["kalshi_price"]
    return f * (1.0 - k) / k if b["status"] == "won" else -f


def _get_performance(since: Optional[str] = None) -> dict:
    """Return model-quality performance stats — bet-size agnostic.

    since: ISO date string like '2026-03-15'.  When provided, only bets
           flagged on or after that date are included.
    """
    with _bets_lock:
        bets = list(_bets)

    # Home runs retired 2026-06-24 — hide from all dashboard views (historical
    # HR bets remain in the data file but are no longer displayed or counted).
    bets = [b for b in bets if not b.get("ticker", "").upper().startswith("KXMLBHR")]

    if since:
        # since is a date string; flagged_at is a full ISO timestamp
        bets = [b for b in bets if b.get("flagged_at", "") >= since]

    won   = [b for b in bets if b["status"] == "won"]
    lost  = [b for b in bets if b["status"] == "lost"]
    open_ = [b for b in bets if b["status"] == "open"]
    settled = won + lost
    # clean_settled excludes corrupted-CLV bets from all performance calculations.
    # settled (full list) is still used for the bets display table only.
    clean_settled = [b for b in settled if b.get("clv_source") != "corrupted_utc"]

    # Game lines only — exclude all props (MLB + NBA) from top-level pills.
    def _is_prop(b: dict) -> bool:
        return _infer_mkt_type(b) in ("prop", "nba_prop", "wnba_prop", "nhl_prop")

    # correlated=True bets are logged for the paper record but excluded from
    # win-rate and Kelly P&L stats — they share the same game outcome as their
    # primary bet and would inflate sample size and double-count Kelly exposure.
    def _is_correlated(b: dict) -> bool:
        return b.get("correlated", False)

    def _is_corrupted(b: dict) -> bool:
        return b.get("clv_source") == "corrupted_utc"

    def _is_shadow_bet(b: dict) -> bool:
        _tk = b.get("ticker", "").upper()
        if _tk.startswith(("KXWNBAPTS", "KXWNBAREB", "KXWNBAAST")):
            return _wnba_hypo(b)   # WNBA props: dynamic — extrapolated=shadow, exact=funded
        if b.get("shadow", False):
            return True
        return (any(_tk.startswith(s) for s in SHADOW_MARKETS)
                and not _nba_offline_live(b))

    gl_bets    = [b for b in bets  if not _is_prop(b) and not _is_corrupted(b)]
    gl_won     = [b for b in won   if not _is_prop(b) and not _is_correlated(b) and not _is_corrupted(b)]
    gl_lost    = [b for b in lost  if not _is_prop(b) and not _is_correlated(b) and not _is_corrupted(b)]
    gl_open    = [b for b in open_ if not _is_prop(b) and not _is_corrupted(b)]
    gl_settled = gl_won + gl_lost
    corrupted_count = sum(1 for b in bets if _is_corrupted(b))

    # ── All-market summary (props + game lines) for top-level pills ───────────
    # Props are now a core market type; game-line-only pills were hiding the
    # majority of our edges.  Keep gl_* for the by_type breakdown only.
    all_won     = [b for b in won   if not _is_correlated(b) and not _is_corrupted(b) and not _is_shadow_bet(b)]
    all_lost    = [b for b in lost  if not _is_correlated(b) and not _is_corrupted(b) and not _is_shadow_bet(b)]
    all_open    = [b for b in open_ if not _is_corrupted(b) and not _is_shadow_bet(b)]
    all_settled = all_won + all_lost
    all_clean   = [b for b in bets  if not _is_corrupted(b) and not _is_shadow_bet(b)]

    # ── Kelly sizing helper ────────────────────────────────────────────────────
    # Mirrors _paper_kelly_stake() exactly so dashboard metrics stay in sync
    # with real-time portfolio tracking.
    #
    # Sizing chain (identical to live staking):
    #   full_kelly  = edge / (1 − kalshi_price)
    #   base        = full_kelly × 0.25            ← quarter-Kelly
    #   calibrated  = base × time_mult             ← time-to-game discount
    #   adjusted    = calibrated × clv_mult        ← CLV confidence penalty
    #   capped      = min(adjusted, 3%)            ← validation-phase hard ceiling
    KELLY_FRACTION   = 0.25   # fractional Kelly base (matches PAPER_KELLY_FRACTION)
    KELLY_SINGLE_CAP = PAPER_KELLY_CAP   # 3% — always references the same constant

    # Fetch CLV-based multipliers once for the whole performance pass
    clv_mults = _get_clv_multipliers()

    # Delegate to the module-level single source (see above) so the perf panel
    # and the /api/roi chart never drift. clv_mults is captured by closure.
    def _kelly_frac(b: dict) -> float:
        return _std_kelly_frac(b, clv_mults)

    def _kelly_pnl(b: dict) -> Optional[float]:
        return _std_kelly_pnl(b, clv_mults)

    # CLV stats — all market types, settled bets only.
    # clv_bets: population for the "Value vs Pin" source breakdown below —
    # UNCHANGED, keyed on clv_source so that section's sample sizes don't shift.
    # Open bets have a live-updating clv (current Pinnacle drift) that is NOT a
    # locked closing line.  Including them inflates avg_clv while those bets are
    # showing favourable drift and deflates it when they aren't — phantom signal
    # that has nothing to do with historical model accuracy.
    clv_bets = [
        b for b in all_clean
        if b.get("clv_source") in ("pin", "pin_entry", "kalshi")
        and b.get("status") in ("won", "lost")   # Restricts the metric to settled history
    ]
    # avg_clv (headline pill) is ALWAYS Kalshi entry vs Kalshi close (_true_clv)
    # — the one honest definition, independent of clv_source (2026-07-22; see
    # _true_clv docstring). Deliberately a SEPARATE population from clv_bets
    # above: don't sum the persisted b["clv"] field here — for clv_source
    # "pin"/"pin_entry" bets that field is Pinnacle-referenced (a different,
    # cross-market quantity — see the "Value vs Pin" section), not real CLV.
    _true_clv_bets = [
        b for b in all_clean
        if b.get("status") in ("won", "lost") and _true_clv(b) is not None
    ]
    avg_clv = (round(sum(_true_clv(b) for b in _true_clv_bets) / len(_true_clv_bets), 1)
               if _true_clv_bets else None)
    _ask_clv_vals = [_true_clv_incl_spread(b) for b in all_clean
                     if b.get("status") in ("won", "lost") and _true_clv_incl_spread(b) is not None]
    avg_clv_incl_spread = round(sum(_ask_clv_vals) / len(_ask_clv_vals), 1) if _ask_clv_vals else None
    clv_mid_n = len(_true_clv_bets)
    clv_mid_of = sum(1 for b in all_clean if b.get("status") in ("won", "lost"))

    # ── CLV source breakdown — exposes how much of avg_clv is real vs proxy ──
    # "pin"       = true closing line: pre-close Pinnacle fetch fired and got a fresh
    #               probability for the exact entry threshold. Most trustworthy.
    # "pin_entry" = Pinnacle prob at detection time (not at close). CLV ≈ original
    #               entry edge — not a real closing-line measurement. Inflates avg_clv.
    # "kalshi"    = Kalshi bid/ask drift only (no Pinnacle reference). Noisier signal.
    clv_by_source: dict = {}
    for src in ("pin", "pin_entry", "kalshi"):
        src_bets = [b for b in clv_bets if b.get("clv_source") == src]
        if src_bets:
            # "kalshi"-sourced bets report mid-to-mid (_true_clv) so this group matches
            # the headline; pin / pin_entry stay Pinnacle-referenced (their own definition).
            if src == "kalshi":
                src_vals = [v for v in (_true_clv(b) for b in src_bets) if v is not None]
            else:
                src_vals = [b["clv"] for b in src_bets]
            if src_vals:
                clv_by_source[src] = {
                    "count":   len(src_vals),
                    "avg_clv": round(sum(src_vals) / len(src_vals), 1),
                }

    # Average line movement — all settled bets (open bets have no real closing line yet)
    line_moves = []
    for b in all_clean:
        if b.get("status") not in ("won", "lost"):
            continue
        entry = (b.get("kalshi_price") or 0) * 100
        close = b.get("closing_pin_pct")
        if not entry or close is None:
            continue
        line_moves.append(close - entry)
    avg_line_move = round(sum(line_moves) / len(line_moves), 1) if line_moves else None

    # Win rate — all market types (props + game lines), non-correlated
    win_rate = round(len(all_won) / len(all_settled) * 100, 1) if all_settled else None

    # Average entry edge — all settled bets, non-correlated.
    # Intentionally excludes open bets so a freshly-flagged high-edge bet
    # cannot inflate this before it has been proven by outcome.
    avg_edge = round(sum(b["edge_pct"] for b in all_settled) / len(all_settled), 1) if all_settled else None

    # Recent edge health — all settled bets flagged in the last 14 days.
    # Used to surface edge compression even when the all-time avg looks fine.
    from datetime import datetime, timezone, timedelta as _td
    _now = datetime.now(timezone.utc)
    _cutoff_14d = (_now - _td(days=14)).isoformat()
    _cutoff_7d  = (_now - _td(days=7)).isoformat()
    all_settled_14d = [b for b in all_settled if b.get("flagged_at", "") >= _cutoff_14d]
    all_settled_7d  = [b for b in all_settled if b.get("flagged_at", "") >= _cutoff_7d]
    recent_avg_edge    = round(sum(b["edge_pct"] for b in all_settled_14d) / len(all_settled_14d), 1) if all_settled_14d else None
    recent_bet_count   = len(all_settled_14d)
    recent_7d_count    = len(all_settled_7d)

    # Days since the most recent flagged bet (any status, any market type)
    all_flagged = sorted(
        [b for b in bets if b.get("flagged_at")],
        key=lambda b: b["flagged_at"], reverse=True
    )
    if all_flagged:
        _last_dt = datetime.fromisoformat(all_flagged[0]["flagged_at"])
        days_since_last_bet = round((_now - _last_dt).total_seconds() / 86400, 1)
    else:
        days_since_last_bet = None

    # ── Flat unit P&L — all market types ─────────────────────────────────────
    unit_pnls = []
    for b in all_settled:
        k = b["kalshi_price"]
        unit_pnls.append((1 - k) / k if b["status"] == "won" else -1.0)

    total_units = round(sum(unit_pnls), 3) if unit_pnls else None
    avg_units   = round(sum(unit_pnls) / len(unit_pnls), 3) if unit_pnls else None

    # ── Kelly-weighted P&L — all market types ────────────────────────────────
    kelly_pnls = [_kelly_pnl(b) for b in all_settled]
    kelly_pnls = [x for x in kelly_pnls if x is not None]

    total_kelly_units   = round(sum(kelly_pnls), 4)         if kelly_pnls else None
    total_kelly_dollars = round(sum(kelly_pnls) * PERF_BANKROLL, 2) if kelly_pnls else None
    avg_kelly_units     = round(sum(kelly_pnls) / len(kelly_pnls), 4) if kelly_pnls else None

    # Actual paper-account P&L (dollars on the stakes really placed) -- replaces the
    # hypothetical "Kelly P&L" as the headline dollar figure. Over the same bets as
    # the other headline stats, so it reconciles to the paper account.
    _paper_pnls     = [b["paper_pnl"] for b in all_settled if b.get("paper_pnl") is not None]
    total_paper_pnl = round(sum(_paper_pnls), 2) if _paper_pnls else None
    paper_roi_pct   = round(total_paper_pnl / PAPER_START_BALANCE * 100, 2) if total_paper_pnl is not None else None

    # Model accuracy — all market types
    if all_settled:
        avg_kalshi_implied = round(
            sum(b["kalshi_price"] * 100 for b in all_settled) / len(all_settled), 1
        )
    else:
        avg_kalshi_implied = None

    # Add per-bet P&L fields for display
    # kelly_pnl_pct = P&L as % of bankroll (e.g. +0.42 = +0.42%)
    # kelly_bet_pct = Kelly-recommended stake as % of bankroll
    # Clean bets (no cap) sorted newest-first, corrupted appended at end
    _clean_table = sorted(
        [b for b in settled + open_ if b.get("clv_source") != "corrupted_utc"],
        key=lambda b: b["flagged_at"], reverse=True
    )
    _corrupt_table = sorted(
        [b for b in settled if b.get("clv_source") == "corrupted_utc"],
        key=lambda b: b["flagged_at"], reverse=True
    )
    table_bets = _clean_table + _corrupt_table

    # ── Hypothetical 15% daily-exposure cap for the SHADOW ledger ────────────
    # Shadow bets are a full parallel hypothetical book: sized exactly like live
    # (quarter-Kelly, 3% per-position cap inside _kelly_frac, 15% per-PT-day cap
    # here) so the hypothetical P&L reflects what the shadow restriction actually
    # cost/saved. Own daily budget, independent of the live book. Bets that would
    # push a day past 15% are $0-staked in the hypothetical (like the live cap).
    _shadow_daily_frac: dict = {}
    _shadow_capped: set = set()
    for _sb in sorted([b for b in table_bets if _is_shadow_bet(b)],
                      key=lambda b: b.get("flagged_at", "")):
        _d = _pt_date(_sb.get("flagged_at"))
        _f = _kelly_frac(_sb)
        if _shadow_daily_frac.get(_d, 0.0) + _f > DAILY_EXPOSURE_CAP + 1e-9:
            _shadow_capped.add(_sb.get("id"))
        else:
            _shadow_daily_frac[_d] = _shadow_daily_frac.get(_d, 0.0) + _f

    for b in table_bets:
        is_shadow_b = _is_shadow_bet(b)
        b["shadowed"] = is_shadow_b            # explicit live/shadowed flag for every row
        # EVERY bet — live or shadow — carries a Kelly stake %, Kelly P&L, and flat
        # units so the shadow ledger mirrors the live one. Shadow bets are still
        # excluded from the headline aggregates (all_settled) and never touch real
        # bankroll/exposure — this is a parallel HYPOTHETICAL ledger only.
        _capped = is_shadow_b and b.get("id") in _shadow_capped
        kf = 0.0 if _capped else _kelly_frac(b)
        kp = 0.0 if _capped else _kelly_pnl(b)
        b["kelly_bet_pct"]      = round(kf * 100, 3)
        b["kelly_bet_dollars"]  = round(kf * PERF_BANKROLL, 2)
        b["daily_capped_hypo"]  = _capped
        _k = b.get("kalshi_price") or 0
        b["unit_pnl"] = (round((1 - _k) / _k if b["status"] == "won" else -1.0, 3)
                         if (b["status"] in ("won", "lost") and _k) else None)
        if b["status"] == "open":
            b["kelly_pnl"]         = None
            b["kelly_pnl_pct"]     = None
            b["kelly_pnl_dollars"] = None
        else:
            b["kelly_pnl"]         = round(kp, 5) if kp is not None else None
            b["kelly_pnl_pct"]     = round(kp * 100, 3) if kp is not None else None
            b["kelly_pnl_dollars"] = round(kp * PERF_BANKROLL, 2) if kp is not None else None
        b["hypo_shadow"] = is_shadow_b   # any shadow bet is a hypothetical row
        # Flag which multiplier was applied so the UI can show a note
        b["clv_mult_applied"]  = clv_mults.get(_calib_bucket(b), 1.0)
        # True CLV (pin drift) = Pinnacle close - Pinnacle at entry
        _paf = b.get("pin_prob_at_flag")
        _cpin = b.get("closing_pin_pct")
        b["pin_drift"] = round(_cpin - _paf, 1) if (_paf is not None and _cpin is not None) else None
        # Entry discount = Pinnacle at entry - Kalshi entry price (the mispricing we exploited)
        _ek = (b.get("kalshi_price") or 0) * 100
        b["entry_discount"] = round(_paf - _ek, 1) if (_paf is not None and _ek) else None

    _PROP_SERIES_LABELS = {
        "KXMLBKS":   "Strikeouts (K)",
        "KXMLBHR":   "Home Runs",
        "KXMLBHIT":  "Hits",
        "KXMLBTB":   "Total Bases",
        "KXMLBRBI":  "RBIs",
        # KXMLBOUTS deliberately absent -- split below into whole-inning vs
        # other lines rather than one blended "Pitcher Outs" bucket.
        "KXNFLPASSYDS": "NFL Pass Yards",
        "KXNFLRSHYDS":  "NFL Rush Yards",
        "KXNFLRECYDS":  "NFL Reception Yards",
        "KXNFLREC":     "NFL Receptions",
        "KXNFLPASSTDS": "NFL Pass TDs",
        "KXNBAPTS":     "NBA Points",
        "KXNBAREB":     "NBA Rebounds",
        "KXNBAAST":     "NBA Assists",
        "KXNBA3PT":     "NBA Threes",
        "KXNBAPRA":     "NBA PRA",
    }
    _OUTS_WHOLE_INNING_LINES = (14.5, 17.5)

    def _perf_label(b: dict) -> str:
        ticker = b.get("ticker", "").upper()
        mtype  = _infer_mkt_type(b)
        if mtype == "nhl_prop":
            return "NHL Saves (Retail)" if b.get("fair_source") == "retail_consensus" else "NHL Saves"
        if mtype == "nba_prop":
            _retail = b.get("fair_source") == "retail_consensus"
            # Bets priced by the count model OFF Pinnacle's posted line (fair_band.rungs > 0)
            # get their own row so their record can't hide inside (or be flattered by) the
            # exact-line bets -- the whole point of the shadow period is to test them.
            _fb = b.get("fair_band") or {}
            _offline = (_fb.get("rungs") or 0) > 0
            for prefix, label in _PROP_SERIES_LABELS.items():
                if ticker.startswith(prefix):
                    if _offline:
                        return f"{label} (Off-Line)"
                    return f"{label} (Retail)" if _retail else label
            return "NBA Props"
        # Tennis: mkt_type is "atp_moneyline"/"wta_moneyline" (binary match-winner).
        if mtype == "atp_moneyline": return "ATP Moneyline"
        if mtype == "wta_moneyline": return "WTA Moneyline"
        # Soccer leagues: mkt_type is "<prefix>_moneyline"/"<prefix>_total"
        # (prefix in _SOCCER_LEAGUE_NAMES). Fall back to the ticker's ESPN-league
        # prefix (longest-first) + GAME/TOTAL for bets without a stored mkt_type.
        _pfx = mtype.split("_")[0]
        if _pfx in _SOCCER_LEAGUE_NAMES:
            _lg = _SOCCER_LEAGUE_NAMES[_pfx]
            if mtype.endswith("_moneyline"): return f"{_lg} Moneyline"
            if mtype.endswith("_total"):     return f"{_lg} Total"
            if mtype.endswith("_btts"):      return f"{_lg} BTTS"
            if mtype.endswith("_corners"):   return f"{_lg} Corners"
        for _tk_pfx in _SOCCER_ESPN_PREFIXES:
            if ticker.startswith(_tk_pfx):
                _lg = {"usa.1": "MLS", "arg.1": "Argentina", "bra.1": "Brazil",
                       "bra.2": "Brazil B", "mex.1": "Liga MX",
                       "conmebol.sudamericana": "Sudamericana", "chi.1": "Chile",
                       "esp.1": "La Liga", "eng.1": "EPL"}[_SOCCER_ESPN_LEAGUE[_tk_pfx]]
                if "BTTS" in ticker:      _mk = "BTTS"
                elif "CORNERS" in ticker: _mk = "Corners"
                elif "TOTAL" in ticker:   _mk = "Total"
                else:                     _mk = "Moneyline"
                return f"{_lg} {_mk}"
        if mtype == "prop":
            if ticker.startswith("KXMLBOUTS"):
                # Split by the line actually bet, not just the series -- see
                # OUTS_SCAN_LINES (kalshi_ev_scanner.py) and the
                # pre_whole_inning_filter tagging this mirrors. Whole-inning
                # (14.5/17.5) landed +32% ROI historically vs -31.8% for
                # every other line (16.5/18.5/19.5/...) -- blending them into
                # one "Pitcher Outs" row hides that the two are not the same
                # bet. Uses pin_line_at_flag directly (not the ticker suffix,
                # which is off-by-one from the real line -- "18+" is 17.5).
                return ("Pitcher Outs (Whole-Inning)"
                        if b.get("pin_line_at_flag") in _OUTS_WHOLE_INNING_LINES
                        else "Pitcher Outs (Other Lines)")
            _retail = b.get("fair_source") == "retail_consensus"
            for prefix, label in _PROP_SERIES_LABELS.items():
                if ticker.startswith(prefix):
                    return f"{label} (Retail)" if _retail else label
            return "MLB Props (Retail)" if _retail else "MLB Props"
        if ticker.startswith("KXWNBA"):
            sport = "WNBA"
        elif ticker.startswith("KXNHL"):
            sport = "NHL"
        elif ticker.startswith("KXNBA"):
            sport = "NBA"
        elif ticker.startswith("KXNCAAF"):
            sport = "NCAAF"
        elif ticker.startswith("KXNFL"):
            # Checked after KXNCAAF (distinct prefix, no real overlap, but
            # keeps the ordering obviously safe). Game-line mtype here is the
            # sport-agnostic "moneyline"/"spread"/"total" scan_sport() always
            # returns -- this fallback is what actually names the sport; it
            # previously had no NFL/NCAAF branch at all, so every NFL/NCAAF
            # game-line bet silently landed in "MLB Moneyline"/"MLB Total"
            # etc. in this table. Found 2026-09-11.
            sport = "NFL"
        else:
            sport = "MLB"
        return f"{sport} {mtype.capitalize()}" if mtype else sport

    by_type = {}
    for b in clean_settled:
        # Correlated bets are excluded from all stats (win rate, units, Kelly) —
        # skip them here too so the by_type rows reconcile with the headline.
        if _is_correlated(b):
            continue
        if _infer_mkt_type(b) == "wnba_prop":
            continue   # WNBA props removed from the Market Type section (2026-10-25, user call); bets stay in the record
        is_shad = _is_shadow_bet(b)
        # Shadow bets get their OWN "(shadow)" row and accumulate HYPOTHETICAL units
        # and Kelly P&L exactly like live rows — so their results/P&L/units show up
        # in the breakdown instead of a bare "$0 stake". Still excluded from the
        # headline aggregates (all_settled) — parallel hypothetical ledger only.
        # Off-line NBA props: the shadow history and the live bets (live from
        # 2026-11-20) share ONE row per stat, so the Market Type table doesn't carry a
        # "(shadow)" twin of every off-line row. Dollar P&L still comes from live bets
        # only; units/CLV/calibration pool both (same population nba_compare uses).
        _merged = _is_nba_offline(b)
        label = _perf_label(b) + (" (shadow)" if is_shad and not _merged else "")
        if label not in by_type:
            by_type[label] = {"won": 0, "lost": 0,
                               "units": [], "kelly": [], "clv": [], "clv_ask": [], "pin_drifts": [],
                               "kalshi_implied": [], "shadow": is_shad, "pnl_dollars": 0.0,
                               "bets": [], "merged": _merged, "n_live": 0, "n_shadow": 0}
        by_type[label]["n_shadow" if is_shad else "n_live"] += 1
        by_type[label]["bets"].append(b)
        # pin drift per bet = closing_pin_pct - pin_prob_at_flag (true CLV)
        _pin_at_flag  = b.get("pin_prob_at_flag")
        _closing_pin  = b.get("closing_pin_pct")
        _pin_drift_v  = round(_closing_pin - _pin_at_flag, 1) if (_pin_at_flag is not None and _closing_pin is not None) else None
        kp = _kelly_pnl(b)   # hypothetical for shadow, real for live
        # Actual dollar P&L on the stakes really placed (the paper account's number);
        # shadow bets stake $0, so shadow rows carry no dollar P&L.
        if not is_shad and b.get("paper_pnl") is not None:
            by_type[label]["pnl_dollars"] += b["paper_pnl"]
        if b["status"] == "won":
            by_type[label]["won"] += 1
            k = b["kalshi_price"]
            by_type[label]["units"].append((1 - k) / k)
        else:
            by_type[label]["lost"] += 1
            by_type[label]["units"].append(-1.0)
        # Expected win rate = average KALSHI-implied win probability (the side
        # price we PAID) over the same live bets that produce win_rate. This is
        # the break-even rate: Win Rate above it = beating the market price we
        # paid, which is exactly what drives flat units. (Kalshi-implied, not the
        # Pinnacle model fair — those differ by the edge we captured at entry.)
        _ki_v = b.get("kalshi_price")
        if _ki_v is not None:
            by_type[label]["kalshi_implied"].append(_ki_v)
        if kp is not None:
            by_type[label]["kelly"].append(kp)
        if _pin_drift_v is not None:
            by_type[label]["pin_drifts"].append(_pin_drift_v)
        clv_val = _true_clv(b)   # honest Kalshi entry-vs-close, not the persisted (source-mixed) field
        if clv_val is not None:
            by_type[label]["clv"].append(clv_val)
        _clv_ask_v = _true_clv_incl_spread(b)
        if _clv_ask_v is not None:
            by_type[label]["clv_ask"].append(_clv_ask_v)

    MIN_SAMPLE = 20   # need at least 20 settled bets before win rate is meaningful

    type_breakdown = []
    for label, d in by_type.items():
        total_t    = d["won"] + d["lost"]
        wr_t       = round(d["won"] / total_t * 100, 1) if total_t else None
        # Kelly P&L expressed as % of bankroll (sum of kelly fractions × 100)
        kelly_pct_t = round(sum(d["kelly"]) * 100, 3) if d["kelly"] else None
        # Dollar amount for display alongside %, derived from pct × bankroll
        kelly_t    = round(sum(d["kelly"]) * PERF_BANKROLL, 2) if d["kelly"] else None
        # Average CLV across all settled bets in this market type
        avg_clv_t       = round(sum(d["clv"]) / len(d["clv"]), 2) if d["clv"] else None
        avg_clv_ask_t   = round(sum(d["clv_ask"]) / len(d["clv_ask"]), 2) if d["clv_ask"] else None
        avg_pin_drift_t = round(sum(d["pin_drifts"]) / len(d["pin_drifts"]), 2) if d["pin_drifts"] else None
        # Total flat units ($1 on every bet) for this market type
        total_units_t   = round(sum(d["units"]), 2) if d["units"] else None
        # Expected win rate — avg KALSHI-implied win prob (price paid = break-even)
        expected_wr_t   = round(sum(d["kalshi_implied"]) / len(d["kalshi_implied"]) * 100, 1) if d["kalshi_implied"] else None
        type_breakdown.append({
            "label":             label,
            "won":               d["won"],
            "lost":              d["lost"],
            "win_rate":          wr_t,
            "expected_win_rate": expected_wr_t,
            "kelly_pct":         kelly_pct_t,
            "kelly_dollars":     kelly_t,
            "avg_clv":           avg_clv_t,
            "avg_clv_incl_spread": avg_clv_ask_t,   # old ask/bid definition, for comparison
            "clv_n":             len(d["clv"]),     # settled bets with a restated mid-to-mid CLV
            "avg_pin_drift":     avg_pin_drift_t,
            "total_units":       total_units_t,
            "insufficient_data": total_t < MIN_SAMPLE,
            "sample_size":       total_t,
            # A merged off-line row is a shadow row only until its first live bet.
            "shadow":            (d["n_live"] == 0) if d.get("merged") else d.get("shadow", False),
            "n_live":            d["n_live"],
            "n_shadow":          d["n_shadow"],
            "pnl_dollars":       None if ((d["n_live"] == 0) if d.get("merged") else d.get("shadow")) else round(d["pnl_dollars"], 2),
        })
    type_breakdown.sort(key=lambda x: -(x["won"] + x["lost"]))
    # Always list every NBA market in the Market Type section, even before it has a
    # settled bet -- a market with no bets has no row otherwise, so e.g. NBA PRA never
    # appeared (2026-10-25, user request). NBA is shadow, so placeholders are shadow rows.
    _have_labels = {t["label"] for t in type_breakdown}
    for _lab in ("NBA Points", "NBA Rebounds", "NBA Assists", "NBA Threes", "NBA PRA"):
        if _lab not in _have_labels and (_lab + " (shadow)") not in _have_labels:
            type_breakdown.append({
                "label": _lab + " (shadow)", "won": 0, "lost": 0, "win_rate": None,
                "expected_win_rate": None, "kelly_pct": None, "kelly_dollars": None,
                "avg_clv": None, "avg_pin_drift": None, "total_units": None,
                "insufficient_data": True, "sample_size": 0, "shadow": True,
                "pnl_dollars": None,
            })

    # 2026-12-20 (user call): hide NBA "(shadow)" rows that don't have enough settled bets
    # to read (the "Insufficient data (1)" clutter, and the empty placeholders above).
    # Display only -- the bets stay in the record, and a shadow row reappears on its own
    # once it reaches MIN_SAMPLE settled bets.
    type_breakdown = [t for t in type_breakdown
                      if not (t["label"].startswith("NBA ") and t["label"].endswith(" (shadow)")
                              and t.get("insufficient_data"))]

    # Total Kelly P&L as % of bankroll
    total_kelly_pct = round(sum(kelly_pnls) * 100, 3) if kelly_pnls else None

    # ── Alpha metrics ─────────────────────────────────────────────────────────
    # Entry discount = pin_at_flag - entry_kalshi: the Kalshi mispricing you captured
    # Pin drift = closing_pin - pin_at_flag: did the sharp market agree after you bet?
    _entry_discounts: list = []
    _pin_drifts_agg:  list = []
    for b in all_settled:
        _paf = b.get("pin_prob_at_flag")
        _ek  = (b.get("kalshi_price") or 0) * 100
        _cp  = b.get("closing_pin_pct")
        if _paf is not None and _ek:
            _entry_discounts.append(_paf - _ek)
        if _paf is not None and _cp is not None:
            _pin_drifts_agg.append(_cp - _paf)

    avg_entry_discount = round(sum(_entry_discounts) / len(_entry_discounts), 1) if _entry_discounts else None
    avg_pin_drift      = round(sum(_pin_drifts_agg)  / len(_pin_drifts_agg),  1) if _pin_drifts_agg  else None

    # True alpha = realized, Kalshi-only price movement (entry vs. closing Kalshi
    # price, side-aware). This is the confirmed alpha: did Kalshi's own line move
    # toward us after we bet? Entry Discount above is only the *predicted*
    # mispricing vs. Pinnacle at the moment of the bet — never confirmed against
    # what actually happened. Same formula as the headline avg_clv (_true_clv) —
    # they're the same underlying quantity, shown in two places for two
    # different framings (headline pill vs. the Model Alpha detail section).
    _true_alpha_vals = [_true_clv(b) for b in all_settled if _true_clv(b) is not None]
    avg_true_alpha = round(sum(_true_alpha_vals) / len(_true_alpha_vals), 2) if _true_alpha_vals else None
    true_alpha_n   = len(_true_alpha_vals)

    # Edge bucket breakdown: do higher-edge bets win more?
    _ALPHA_BUCKETS = [("2–4%", 2.0, 4.0), ("4–6%", 4.0, 6.0), ("6–8%", 6.0, 8.0), ("8%+", 8.0, 999.0)]
    alpha_buckets: list = []
    for _blabel, _bmin, _bmax in _ALPHA_BUCKETS:
        _bb = [b for b in all_settled if _bmin <= b.get("edge_pct", 0) < _bmax]
        if not _bb:
            continue
        _bw = sum(1 for b in _bb if b["status"] == "won")
        _avg_k = sum(b["kalshi_price"] for b in _bb) / len(_bb)
        alpha_buckets.append({
            "label":    _blabel,
            "n":        len(_bb),
            "win_rate": round(_bw / len(_bb) * 100, 1),
            "expected": round(_avg_k * 100, 1),
            "delta":    round(_bw / len(_bb) * 100 - _avg_k * 100, 1),
        })

    # Win rate vs implied across ALL edge buckets, EXCLUDING terminated Total
    # Bases (KXMLBTB). This is the headline "is the model beating the price"
    # readout over the whole active book, not just the 2-4% bucket. TB is scoped
    # out the same way it's dropped from the live/shadow ledger (terminated +
    # known phantom-calibration) — its settled record stays frozen in the by-type
    # breakdown; this is a display scoping choice, not a record change. Actual win
    # rate vs the avg Kalshi price paid (the break-even implied prob).
    _wri_pop = [b for b in all_settled
                if b.get("edge_pct", 0) >= _ALPHA_BUCKETS[0][1]           # >=2% — real flagged edges (all buckets combined)
                and not b.get("ticker", "").upper().startswith("KXMLBTB")]  # excl. terminated Total Bases
    win_rate_vs_implied = None
    if _wri_pop:
        _wri_won = sum(1 for b in _wri_pop if b["status"] == "won")
        _wri_lost = len(_wri_pop) - _wri_won
        _wri_exp = sum(b["kalshi_price"] for b in _wri_pop) / len(_wri_pop)
        win_rate_vs_implied = {
            "n":        len(_wri_pop),
            "won":      _wri_won,
            "lost":     _wri_lost,
            "win_rate": round(_wri_won / len(_wri_pop) * 100, 1),
            "expected": round(_wri_exp * 100, 1),
            "delta":    round(_wri_won / len(_wri_pop) * 100 - _wri_exp * 100, 1),
        }

    # ── Win-rate audit by (market type, CLV source) ───────────────────────────
    # Detects data-quality bugs: a CLV source with <38% win rate (N≥10) signals
    # the reference price was wrong (wrong game, wrong line, stale data).
    AUDIT_WARN_THRESHOLD = 38
    AUDIT_MIN_SAMPLE     = 10
    audit_buckets: dict = {}
    for b in clean_settled:
        mtype  = _infer_mkt_type(b)
        src    = b.get("clv_source", "none")
        key    = f"{mtype or 'other'}/{src}"
        audit_buckets.setdefault(key, [0, 0])
        audit_buckets[key][1] += 1
        if b["status"] == "won":
            audit_buckets[key][0] += 1
    source_audit = []
    for key, (w, n) in sorted(audit_buckets.items()):
        if n < AUDIT_MIN_SAMPLE:
            continue
        wr = round(100 * w / n, 1)
        source_audit.append({
            "key":     key,
            "wins":    w,
            "total":   n,
            "win_pct": wr,
            "warn":    wr < AUDIT_WARN_THRESHOLD,
        })

    # ── Live vs Shadowed vs Combined ledgers ─────────────────────────────────
    # Each slice's stats over its settled bets, incl. a GAME-CLUSTERED t-stat and
    # bootstrap 95% CI on the mean flat-unit P&L (bets in the same game share a
    # correlated outcome, so we cluster on the ticker's event code). This is the
    # honest before/after: what the shadow restriction saved or cost vs the live
    # book. Uses the per-bet unit_pnl / kelly_pnl_dollars / clv computed above.
    import random as _rand
    def _game_key(b):
        _tk = b.get("ticker", "")
        _up = _tk.upper()
        # Tennis has no shared game to cluster on, so cluster by TOURNAMENT-DAY
        # (spec #6): same-tour, same-date matches share surface/weather/scheduling
        # chaos. The ticker doesn't carry the tournament, but during a tour week
        # all concurrent matches are the same event, so (series, date) is the
        # right proxy. Keeps ATP and WTA in separate clusters.
        if _up.startswith("KXATPMATCH") or _up.startswith("KXWTAMATCH"):
            _series = _tk.split("-")[0]
            _date = _parse_ticker_date(_tk) or ""
            return f"{_series}:{_date}" if _date else _series
        _p = _tk.split("-")
        return _p[1] if len(_p) > 1 else _tk

    def _clustered_significance(paired, boot=True):
        """paired: list of (value, cluster_key). Game-clustered t-stat +
        bootstrap 95% CI on the mean, same math as the unit-P&L block below,
        generalized so CLV can get the identical treatment (added 2026-09-13
        — CLV previously only ever showed a bare average, no way to tell a
        real signal from noise on a small sample). Returns
        (mean, tstat, tstat_conf, ci95) — tstat_conf is Φ(t)·100, the
        layperson "% chance this is a real signal, not luck" reading; ci95
        is a [lo, hi] cluster-bootstrap interval on the mean, resampling
        whole clusters (games) so same-game bets' correlated outcome doesn't
        overstate precision. All None where the sample is too thin to say
        anything (fewer than 2 values or fewer than 2 clusters)."""
        vals = [v for v, _ in paired]
        if not vals:
            return None, None, None, None
        xbar = sum(vals) / len(vals)
        clusters: dict = {}
        for v, k in paired:
            clusters.setdefault(k, []).append(v)
        tstat = None
        tstat_conf = None
        if len(vals) > 1 and len(clusters) > 1:
            ss = sum((sum(v - xbar for v in vs)) ** 2 for vs in clusters.values())
            se = (ss ** 0.5) / len(vals)
            if se > 0:
                _t = xbar / se
                tstat = round(_t, 2)
                import math as _m
                tstat_conf = round(100 * 0.5 * (1 + _m.erf(_t / (2 ** 0.5))), 1)
        ci = None
        gk = list(clusters.keys())
        if not boot:
            # Cheap normal-approximation interval from the same clustered SE as the
            # t-stat (no resampling). Used for the per-row table, which calls this
            # ~100x per /api/performance request; 2000-resample bootstraps there
            # cost several seconds of pure-Python CPU on the server.
            if len(vals) > 1 and len(gk) > 1:
                _ss = sum((sum(v - xbar for v in vs)) ** 2 for vs in clusters.values())
                _se = (_ss ** 0.5) / len(vals)
                ci = [round(xbar - 1.96 * _se, 3), round(xbar + 1.96 * _se, 3)]
            return round(xbar, 3), tstat, tstat_conf, ci
        if len(gk) >= 2:
            _rand.seed(17)
            ms = []
            for _ in range(2000):
                pool: list = []
                for _ in range(len(gk)):
                    pool.extend(clusters[gk[_rand.randrange(len(gk))]])
                if pool:
                    ms.append(sum(pool) / len(pool))
            ms.sort()
            ci = [round(ms[int(0.025 * len(ms))], 3), round(ms[int(0.975 * len(ms))], 3)]
        return round(xbar, 3), tstat, tstat_conf, ci

    def _median(vals):
        if not vals:
            return None
        sv = sorted(vals)
        mid = len(sv) // 2
        return round(sv[mid] if len(sv) % 2 else (sv[mid - 1] + sv[mid]) / 2, 2)

    def _slice_stats(slice_bets):
        s = [b for b in slice_bets if b["status"] in ("won", "lost")]
        n = len(s)
        if n == 0:
            return {"n": 0}
        wins  = sum(1 for b in s if b["status"] == "won")
        units = [b["unit_pnl"] for b in s if b.get("unit_pnl") is not None]
        clvs  = [_true_clv(b) for b in s if _true_clv(b) is not None]   # honest Kalshi entry-vs-close, not the persisted (source-mixed) field
        kdols = [b["kelly_pnl_dollars"] for b in s if b.get("kelly_pnl_dollars") is not None]
        clusters: dict = {}
        for b in s:
            if b.get("unit_pnl") is not None:
                clusters.setdefault(_game_key(b), []).append(b["unit_pnl"])
        xbar = sum(units) / len(units) if units else 0.0
        _, tstat, tstat_conf, ci = _clustered_significance(
            [(b["unit_pnl"], _game_key(b)) for b in s if b.get("unit_pnl") is not None]
        )
        _, clv_tstat, clv_tstat_conf, clv_ci = _clustered_significance(
            [(_true_clv(b), _game_key(b)) for b in s if _true_clv(b) is not None]
        )
        return {
            "n":                   n,
            "n_games":             len(clusters),
            "win_rate":            round(100 * wins / n, 1),
            "avg_clv":             round(sum(clvs) / len(clvs), 2) if clvs else None,
            "median_clv":          _median(clvs),
            "clv_tstat":           clv_tstat,       # game-clustered, on mean CLV
            "clv_tstat_conf":      clv_tstat_conf,  # Φ(t)·100 — "% chance CLV signal is real"
            "clv_ci95":            clv_ci,          # game-cluster bootstrap CI on mean CLV
            "total_units":         round(sum(units), 2) if units else None,
            "avg_units":           round(xbar, 3) if units else None,
            "total_kelly_dollars": round(sum(kdols), 2) if kdols else None,
            "roi_pct":             round(100 * sum(kdols) / PERF_BANKROLL, 2) if kdols else None,
            "unit_tstat":          tstat,     # game-clustered, on mean unit P&L
            "unit_tstat_conf":     tstat_conf,  # Φ(t)·100 — "% chance edge is real"
            "unit_ci95":           ci,        # game-cluster bootstrap CI on mean unit P&L
        }

    _settled_all = [b for b in table_bets if b["status"] in ("won", "lost")]
    # Terminated markets (Total Bases) are excluded from BOTH slices: this ledger
    # measures the active strategy, and a market we deliberately shut down
    # (phantom-vig, ~0 true CLV — see project-tb-full-shadow) belongs to neither
    # the live nor the shadow band going forward. Scoping choice, NOT results-
    # driven deletion: TB's full settled record stays in the by-type breakdown
    # (tagged ⛔ TERMINATED) and in the immutable record. It lifts both columns,
    # so this is an active-markets view, stated as such.
    def _is_terminated_mkt(b):
        return (b.get("ticker", "") or "").upper().startswith("KXMLBTB")
    _live_pop     = [b for b in _settled_all if not b.get("shadowed") and not _is_terminated_mkt(b)]
    _shadowed_pop = [b for b in _settled_all if b.get("shadowed") and not _is_terminated_mkt(b)]
    slice_stats = {
        "live":     _slice_stats(_live_pop),
        "shadowed": _slice_stats(_shadowed_pop),
        "combined": _slice_stats(_live_pop + _shadowed_pop),
    }

    # ── Per-row significance + calibration for the by-type table ─────────────
    # Same game-clustered math as the Live vs Shadowed table, applied to every
    # market-type row so a small-sample CLV/units figure can't be misread as a
    # finding. Calibration gap = realized win rate - the win prob the model
    # CLAIMED at entry (stored `fair` is already bet-side); it's the metric that
    # caught Total Bases (CLV looked fine, calibration did not).
    def _unit_of(b):
        if b.get("unit_pnl") is not None:
            return b["unit_pnl"]
        k = b.get("kalshi_price")
        if b.get("status") == "won" and k:
            return (1 - k) / k
        return -1.0 if b.get("status") == "lost" else None

    def _calib_pairs(bs):
        return [((1.0 if b["status"] == "won" else 0.0) - b["fair"], _game_key(b))
                for b in bs if b.get("fair") is not None]

    def _sig_fields(bs):
        _, ct, cc, cci = _clustered_significance(
            [(_true_clv(b), _game_key(b)) for b in bs if _true_clv(b) is not None], boot=False)
        _, ut, uc, uci = _clustered_significance(
            [(_unit_of(b), _game_key(b)) for b in bs if _unit_of(b) is not None], boot=False)
        cal = _calib_pairs(bs)
        gap, gt, gc, gci = _clustered_significance(cal, boot=False)
        fairs = [b["fair"] for b in bs if b.get("fair") is not None]
        return {
            "n_games":          len({_game_key(b) for b in bs}),
            "clv_tstat":        ct, "clv_conf": cc, "clv_ci95": cci,
            "unit_tstat":       ut, "unit_conf": uc, "unit_ci95": uci,
            "claimed_win_rate": round(100 * sum(fairs) / len(fairs), 1) if fairs else None,
            "calib_gap_pp":     round(gap * 100, 1) if gap is not None else None,
            "calib_tstat":      gt,
            "calib_n":          len(cal),
        }

    _tb_by_label = {t["label"]: t for t in type_breakdown}
    for _lab, _d in by_type.items():
        if _lab in _tb_by_label:
            _tb_by_label[_lab].update(_sig_fields(_d["bets"]))

    # ── NBA props: exact-line vs off-line comparison ─────────────────────────
    # Off-line = priced by the count model OFF Pinnacle's posted line
    # (fair_band.rungs > 0), same definition as the "(Off-Line)" rows. Both groups
    # pool every settled non-correlated NBA prop bet (shadow + live). The spread
    # split exists because off-line bets sit in thinner books: a CLV edge that only
    # shows up where we pay a wide spread is not the same as one we can capture.
    NBA_SPREAD_CUT_C = 1.0
    def _nba_offline(b):
        return ((b.get("fair_band") or {}).get("rungs") or 0) > 0

    def _entry_half_spread_c(b):
        # cents between the price we paid and the side-adjusted quote midpoint
        em, k = b.get("entry_mid_pct"), b.get("kalshi_price")
        if em is None or k is None:
            return None
        mid_side = (100 - em) if b.get("side") == "NO" else em
        return round(k * 100 - mid_side, 2)

    def _nba_grp(bs):
        n = len(bs)
        if not n:
            return {"n": 0}
        clvs = [_true_clv(b) for b in bs if _true_clv(b) is not None]
        units = [_unit_of(b) for b in bs if _unit_of(b) is not None]
        spreads = [x for x in (_entry_half_spread_c(b) for b in bs) if x is not None]
        out = {
            "n":           n,
            "win_rate":    round(100 * sum(1 for b in bs if b["status"] == "won") / n, 1),
            "kalshi_implied": round(100 * sum(b["kalshi_price"] for b in bs) / n, 1),
            "avg_clv":     round(sum(clvs) / len(clvs), 2) if clvs else None,
            "clv_n":       len(clvs),
            "total_units": round(sum(units), 2) if units else None,
            "avg_units":   round(sum(units) / len(units), 3) if units else None,
            "median_spread_c": _median(spreads),
        }
        out.update(_sig_fields(bs))
        return out

    def _group_diff(a_bets, b_bets, fn, B=1000):
        """off-line (b) minus exact (a) on fn(bet); cluster bootstrap over games.
        p_better = % of resamples where off-line beat exact."""
        ga, gb = {}, {}
        for bs, g in ((a_bets, ga), (b_bets, gb)):
            for b in bs:
                v = fn(b)
                if v is not None:
                    g.setdefault(_game_key(b), []).append(v)
        keys = list(set(ga) | set(gb))
        if not ga or not gb or len(keys) < 2:
            return None
        mean = lambda xs: sum(xs) / len(xs)
        obs = mean([v for vs in gb.values() for v in vs]) - mean([v for vs in ga.values() for v in vs])
        rng = _rand.Random(23)
        diffs = []
        for _ in range(B):
            smp = [keys[rng.randrange(len(keys))] for _ in keys]
            xa = [v for k in smp for v in ga.get(k, [])]
            xb = [v for k in smp for v in gb.get(k, [])]
            if xa and xb:
                diffs.append(mean(xb) - mean(xa))
        if not diffs:
            return None
        diffs.sort()
        return {"diff": round(obs, 3),
                "ci95": [round(diffs[int(0.025 * len(diffs))], 3), round(diffs[int(0.975 * len(diffs))], 3)],
                "p_better": round(100 * sum(1 for x in diffs if x > 0) / len(diffs), 1)}

    _nba_pop = [b for b in clean_settled
                if not _is_correlated(b) and _infer_mkt_type(b) == "nba_prop"]
    nba_compare = None
    if _nba_pop:
        _ex = [b for b in _nba_pop if not _nba_offline(b)]
        _of = [b for b in _nba_pop if _nba_offline(b)]
        def _tight(bs, tight):
            out = []
            for b in bs:
                sp = _entry_half_spread_c(b)
                if sp is not None and ((sp <= NBA_SPREAD_CUT_C) == tight):
                    out.append(b)
            return out
        _win = lambda b: 1.0 if b["status"] == "won" else 0.0
        nba_compare = {
            "exact":   _nba_grp(_ex),
            "offline": _nba_grp(_of),
            "diff": {
                "clv":   _group_diff(_ex, _of, _true_clv),
                "units": _group_diff(_ex, _of, _unit_of),
                "win":   _group_diff(_ex, _of, _win),
            },
            "spread_cut_c": NBA_SPREAD_CUT_C,
            "spread_split": {
                "exact":   {"tight": _nba_grp(_tight(_ex, True)), "wide": _nba_grp(_tight(_ex, False))},
                "offline": {"tight": _nba_grp(_tight(_of, True)), "wide": _nba_grp(_tight(_of, False))},
            },
            "tight_diff": {
                "clv":   _group_diff(_tight(_ex, True), _tight(_of, True), _true_clv),
                "units": _group_diff(_tight(_ex, True), _tight(_of, True), _unit_of),
            },
        }

    return {
        "nba_compare":          nba_compare,
        "slice_stats":          slice_stats,   # {live, shadowed, combined} — see _slice_stats
        "total_bets":           len(all_clean),
        "won":                  len(all_won),
        "lost":                 len(all_lost),
        "open":                 len(all_open),
        "win_rate":             win_rate,
        "avg_edge":             avg_edge,
        "total_units":          total_units,
        "avg_units":            avg_units,
        "total_kelly_units":    total_kelly_units,
        "total_kelly_dollars":  total_kelly_dollars,
        "total_paper_pnl":      total_paper_pnl,     # actual $ P&L on real stakes
        "paper_roi_pct":        paper_roi_pct,       # ...as % of the paper start bank
        "total_kelly_pct":      total_kelly_pct,    # total P&L as % of bankroll
        "avg_kelly_units":      avg_kelly_units,
        "avg_kalshi_implied":   avg_kalshi_implied,
        "avg_clv":              avg_clv,
        "avg_clv_incl_spread":  avg_clv_incl_spread,   # old ask/bid definition (inflated by closing-spread widening)
        "clv_mid_n":            clv_mid_n,             # settled bets with a restated mid-to-mid CLV...
        "clv_mid_of":           clv_mid_of,            # ...out of all settled bets
        "avg_line_move":        avg_line_move,
        "kelly_bankroll":       PERF_BANKROLL,
        "bets":                 table_bets,
        "by_type":              type_breakdown,
        "clv_multipliers":      clv_mults,         # e.g. {"prop": 0.5, "spread": 1.0}
        "recent_avg_edge":      recent_avg_edge,   # 14-day avg entry edge (settled only)
        "recent_bet_count":     recent_bet_count,  # settled bets in last 14d
        "recent_7d_count":      recent_7d_count,   # settled bets in last 7d
        "days_since_last_bet":  days_since_last_bet,
        "source_audit":         source_audit,      # win-rate by (mkt_type, clv_source) — warns if <38%
        "corrupted_excluded":   corrupted_count,   # bets excluded from stats (data-quality)
        "clv_by_source":        clv_by_source,     # {pin/pin_entry/kalshi: {count, avg_clv}}
        "avg_entry_discount":   avg_entry_discount, # avg (pin_at_flag - entry_kalshi) — predicted mispricing at entry, NOT confirmed
        "avg_pin_drift":        avg_pin_drift,      # avg (closing_pin - pin_at_flag) — did Pin agree after the fact?
        "avg_true_alpha":       avg_true_alpha,     # avg Kalshi-only close-vs-entry move, side-aware — the confirmed/realized alpha
        "true_alpha_n":         true_alpha_n,
        "alpha_buckets":        alpha_buckets,      # win rate vs expected by edge bucket
        "win_rate_vs_implied":  win_rate_vs_implied, # all edges excl. Total Bases — aggregate actual vs implied
    }


# ── Twilio SMS alerts ─────────────────────────────────────────────────────────
# Hardcoded to EDGE_THRESHOLD, not independently configurable. Was previously
# `float(os.getenv("ALERT_MIN_EDGE", "0.020"))` — a stale Railway env var
# (ALERT_MIN_EDGE=0.03) silently overrode the 0.02 default, so every bet
# flagged/staked between 2.0-2.9% edge was going out with NO Discord alert
# (confirmed live 2026-07-17: 9 of the last 10 non-shadow bets sat in that
# gap). The env var is now ignored entirely so this class of drift can't
# recur — _ALERT_MIN can only ever equal the real bet-flagging threshold.
_ALERT_MIN    = EDGE_THRESHOLD    # Discord alerts at >= the actual bet-flagging threshold, always in sync
_BET_SIZE     = float(os.getenv("ALERT_BET_SIZE", "20"))

# ── Discord webhook alert config ───────────────────────────────────────────────
_DISCORD_WEBHOOK = os.getenv(
    "DISCORD_WEBHOOK",
    "https://discord.com/api/webhooks/1491138264088838225/37azkybaSXl3ecgm_ltKXgt1y_VhmEETGuPNMOSke-5q3zv2v6TVmeGZaZTraVJlhqLt"
)

# ── Persistent alert dedup — survives server restarts ────────────────────────
# Each entry is "<matchup>|<title>|<side>|<game_date>" keyed by YYYY-MM-DD game
# date so the same teams+threshold on different days can each fire once.
_ALERTED_KEYS_FILE = os.path.join(DATA_DIR, "ev_alerted_keys.json")

def _edge_key(e: dict) -> str:
    """Stable identifier for an edge — matchup + prop + side + game date.

    Including the game date means Mets @ Dodgers Over 8.5 on Apr 13 and
    Apr 14 are treated as distinct edges and can each alert exactly once,
    while the same game on the same date is still deduplicated.
    """
    ticker    = e.get("ticker", "")
    game_date = _parse_ticker_date(ticker) or ""   # "2026-04-13" or ""
    return f"{e['matchup']}|{e['title']}|{e['side']}|{game_date}"


def _load_alerted_keys() -> tuple:
    """Load persisted alert keys and gone keys.

    Returns (alerted_keys, gone_alerted_keys) as sets.
    Gone keys are stored with a 'gone:' prefix in the same file.
    On fresh start (file missing — e.g. Railway cold deploy), reconstruct
    alerted keys from existing _bets so already-logged games never re-fire.
    """
    cutoff = (datetime.now(timezone.utc).date() - __import__('datetime').timedelta(days=14)).isoformat()
    try:
        with open(_ALERTED_KEYS_FILE) as f:
            data = json.load(f)   # {key: "YYYY-MM-DD" alerted_date}
        alerted = {k for k, d in data.items() if d >= cutoff and not k.startswith("gone:")}
        gone    = {k[5:] for k, d in data.items() if d >= cutoff and k.startswith("gone:")}
        return alerted, gone
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        # No file (Railway cold start or first run) — reconstruct from logged bets
        # so games that already have a bet never re-alert on next deploy.
        alerted = {_edge_key(b) for b in _bets}
        return alerted, set()

def _save_alerted_keys(alerted: set, gone: set):
    try:
        import tempfile, os as _os
        existing = {}
        try:
            with open(_ALERTED_KEYS_FILE) as f:
                existing = json.load(f)
        except Exception:
            pass
        today = datetime.now(timezone.utc).date().isoformat()
        for k in alerted:
            existing.setdefault(k, today)
        for k in gone:
            existing.setdefault(f"gone:{k}", today)
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with _os.fdopen(fd, "w") as f:
            json.dump(existing, f)
        _os.replace(tmp, _ALERTED_KEYS_FILE)
    except Exception as exc:
        print(f"  WARNING: could not save alerted keys: {exc}")

# Keys already alerted — loaded from disk so server restarts don't re-fire
_alerted_keys, _gone_alerted_keys = _load_alerted_keys()
print(f"  Loaded {len(_alerted_keys)} previously alerted edge key(s) from disk")

# ── Zero-edge drought detector ────────────────────────────────────────────────
# Fires a Discord alert when the scanner has produced zero edges for an extended
# period during game hours — indicates a silent data pipeline failure.
_zero_edge_streak      = 0          # consecutive scans with no qualifying edges
_last_outs_scan: float = 0.0        # epoch seconds of last pitcher_outs fetch — throttled,
                                    # own independent gate since strikeouts was retired 2026-08-12
OUTS_REFRESH_SECONDS   = 20 * 60    # pitcher_outs paid-fetch cadence: 20 min (reverted
                                    # 2026-08-19 — user call, back to the pre-8min value.
                                    # The 8min speedup (~43.2k cr/mo) is being reallocated
                                    # to new La Liga/EPL soccer coverage instead. Raise to
                                    # trim credits further, lower to catch lineup/bullpen
                                    # news lag faster if the budget allows it again.
_last_market_snapshot: dict = {}    # persists per-ticker|side across ALL sports/scan cycles so
                                     # the UI's "Last Scan" column never blanks a market just
                                     # because one specific cycle didn't produce a comparison for
                                     # it (Odds API data can be intermittently absent for a single
                                     # player/market on a single fetch -- found live 2026-09-07,
                                     # Colby Parkinson's receptions line vanished from one NFL
                                     # props cycle then reappeared the next). Merged with .update()
                                     # (not replaced) so one sport's/cycle's miss never erases
                                     # another entry's last-known-good comparison.
def _record_nba_prop_pin_close(snap: dict) -> int:
    """Pinnacle CLOSING line for NBA props, at zero extra Odds API cost.

    Why: closing_pin_pct was never captured for props (_maybe_fetch_pre_close_pinnacle
    skips NBA, and _lookup_pin_prob_for_bet only supports totals), so there was no sharp
    reference to test whether Kalshi's own close is efficient. Every NBA props scan already
    re-prices every Kalshi rung off Pinnacle's CURRENT line, so each scan's snapshot row IS
    Pinnacle's view of this bet right now. Overwrite it on every scan until tip; the last
    value before the game starts is the closing line. Nothing is written once the game has
    started (in-play lines are not a close). Forward-only: older bets have no Pinnacle history.

    Fields written on the bet (all side-aware, i.e. for the side we hold):
      pin_fair_close          model fair P(bet wins) off Pinnacle's latest line (band point for off-line)
      pin_line_close/pin_over_close   Pinnacle's own line + de-vigged P(over), at that scan
      pin_close_ts / pin_close_min_to_start   when captured, and minutes before tip (how stale)
    Does NOT touch closing_pin_pct / clv / clv_source -- the CLV definition is unchanged."""
    if not snap:
        return 0
    now = datetime.now(timezone.utc)
    n = 0
    with _bets_lock:
        for b in _bets:
            if b.get("status") != "open" or b.get("clv_frozen"):
                continue
            tk = (b.get("ticker") or "")
            if not tk.upper().startswith(_NBA_PROP_PREFIXES):
                continue
            row = snap.get(f"{tk}|{b.get('side', 'YES')}")
            if not row or row.get("fair") is None:
                continue
            gs = _clv_mid_game_start(b)
            if gs is None or now >= gs:
                continue                      # unknown start or already underway: never record
            b["pin_fair_close"]   = row["fair"]
            b["pin_line_close"]   = row.get("pin_line")
            b["pin_over_close"]   = row.get("pin_over")
            b["pin_close_ts"]     = now.isoformat()
            b["pin_close_min_to_start"] = round((gs - now).total_seconds() / 60, 1)
            n += 1
        if n:
            _save_bets(_bets)
    return n


def _stamp_snapshot(snap: dict) -> dict:
    """Tag each snapshot row with the epoch second it was computed, so the
    tracker can show how old a row's fair value is (rows persist via .update()
    until their own sport's next sweep refreshes them)."""
    ts = time.time()
    return {k: {**v, "ts": ts} for k, v in snap.items()}

def _tracker_live_overlay(b: dict, srow: Optional[dict], now_ts: float) -> dict:
    """Fresh bet-side Kalshi price + re-derived edge for an open-position row.

    The market snapshot only refreshes on each sport's paid Odds API sweep (NFL
    props: 30min-2h, none overnight), but the free CLV-capture loop polls Kalshi
    for every open bet each ~60s. Pair that live price with the fair value
    implied by the last sweep: the fair is backed out of the snapshot's own
    adj_edge (so any per-side band/conservative fair is preserved) and re-run
    through the same fee/haircut formula the scanner uses."""
    out: dict = {}
    if srow and srow.get("ts"):
        out["fair_age_s"] = int(now_ts - srow["ts"])
    cy, cts = b.get("closing_yes_pct"), b.get("closing_ts")
    if cy is None or not cts or b.get("clv_frozen"):
        return out
    try:
        age = now_ts - datetime.fromisoformat(cts).timestamp()
    except (TypeError, ValueError):
        return out
    if age > 900:
        return out
    price = cy / 100 if b.get("side", "YES") == "YES" else 1 - cy / 100
    out["live_kalshi"] = round(price, 4)
    out["live_kalshi_age_s"] = int(age)
    if srow and srow.get("adj_edge") is not None and srow.get("kalshi") is not None:
        p0 = srow["kalshi"]
        denom = 1 - KALSHI_FEE_RATE * (1 - p0)
        if denom > 0:
            fair = (srow["adj_edge"] / (1 - EV_HAIRCUT) + p0) / denom
            adj = ((fair - price) - KALSHI_FEE_RATE * fair * (1 - price)) * (1 - EV_HAIRCUT)
            out["live_edge_pct"] = round(adj * 100, 1)
    return out

_last_soccer_scan: float = 0.0      # epoch seconds of last soccer sweep (all leagues)
_last_tennis_scan: float = 0.0      # epoch seconds of last tennis sweep (ATP + WTA)
_last_freshness_scan: float = 0.0   # epoch seconds of last market-freshness watch run
FRESHNESS_REFRESH_SECONDS = 24 * 60 * 60   # once/day -- new Kalshi series don't appear that often,
                                            # and the free discovery half doesn't need to be fast
_last_mma_scan: float = 0.0         # epoch seconds of last UFC/MMA fight-card watch run
MMA_REFRESH_SECONDS = 24 * 60 * 60         # once/day -- each fight only needs checking once
                                            # (state persists which have already alerted), and
                                            # cards turn over roughly weekly. See kalshi_mma_watcher.py.

# ── NFL scheduling (added 2026-09-03) ─────────────────────────────────────────
# Built the week Pinnacle started pricing the season opener (Sept 10) -- real
# player-prop odds for game 1 are live a week out, and Kalshi already has
# matching KXNFLPASSYDS/KXNFLRSHYDS/KXNFLRECYDS/KXNFLREC/KXNFLPASSTDS +
# KXNFLGAME/SPREAD/TOTAL events open for it. Unlike MLB/WNBA there's no
# free/events short-circuit here yet and no dedicated background odds-cache
# loop -- both scan_sport (game lines) and scan_player_props (props) just
# self-fetch inline, gated by this one window/interval, same lightweight
# shape as the soccer/tennis inline calls. NFL games only run Thu/Sun/Mon in
# the regular season, but the PROP LINES themselves are live and moving all
# week before kickoff -- exactly the "freshly listed, not yet arbed" window
# this build exists to catch -- so the window is NOT restricted to game days.
NFL_SCANNING_ENABLED = True   # shadow-first via SHADOW_MARKETS regardless of this flag
NFL_WINDOW_START_H   = 6    # 6am PDT
NFL_WINDOW_END_H     = 22   # 10pm PDT -- covers MNF kickoff (5:15pm PT) through the game
NFL_GAME_REFRESH_SECONDS  = 45 * 60   # spread/total/ml: cheap (3 credits/call incl. h2h) --
                                       # ~1,900 credits/month flat, a rounding error next to
                                       # props, so no day/hour gating needed here. Kept simple
                                       # deliberately: user confirmed 2026-09-03 the thesis is
                                       # game lines won't yield edges (near-misses only, -3.0%
                                       # to +0.1pp on the first live scan) -- this is a cheap
                                       # insurance check, not where NFL's build effort goes.
_last_nfl_scan: float = 0.0         # epoch seconds of last NFL game-line sweep

def _nfl_window_open() -> bool:
    if not NFL_SCANNING_ENABLED:
        return False
    h = _pdt_hour()
    return NFL_WINDOW_START_H <= h < NFL_WINDOW_END_H

def _nfl_refresh_interval() -> int:
    return NFL_GAME_REFRESH_SECONDS if _nfl_window_open() else 10 ** 9

# ── NFL props scheduling -- day/hour-gated two-tier (added 2026-09-04) ───────
# Real measured cost (live 2026-09-03): 10 credits/event (5 base + 5 alternate
# market keys -- verified live that DraftKings/FanDuel now post real alternate
# data even though Pinnacle hasn't yet, so trimming the alternates to save
# credits would cost real matching power, not just credits -- not worth it).
# scan_player_props caps at MAX_PROP_EVENTS=15, so once Kalshi lists the full
# ~16-game week (observed to happen most of the week, not just Sunday) one
# props call costs up to 15*10 + 3 (game index) = 153 credits.
#
# A flat 45min/16h-window cadence (the original build) projected to roughly
# 64-80k credits/month for props ALONE once the full slate is loaded most
# days -- most of the 100k/month cap, on a schedule that scans exactly as
# often at 3am Tuesday as during Sunday's window. That's backwards: real
# closing-line movement (the thing every proven edge this session actually
# traced back to -- Outs, Pecko, the MLB Peak-Trading CLV data) concentrates
# in the hours around actual kickoffs, not idle weekday mornings. So cadence
# is redirected there instead of spread flat across the whole day/week:
#   TIGHT   (real kickoff windows -- Thu evening, all Sunday, Mon evening):
#     30min cadence -- catches closing-line movement near real kickoffs.
#   COARSE  (everything else in the 6am-10pm PDT daily window):
#     2h cadence -- still catches a freshly-listed line settling in in a
#     dead midweek morning, at a fraction of the cost.
# Projects to roughly ~53k credits/month for props (~55k incl. game lines) --
# well inside the 100k cap alongside MLB's ~17-27k/month baseline, with real
# margin left over (vs. the freed ~18-26k/month from pausing WNBA+soccer).
# Retune against the live credit readout (/api/scan -> odds_credits) once a
# full real week has run, same iterate-from-live-data pattern as WNBA/soccer.
NFL_PROPS_TIGHT_REFRESH_SECONDS  = 30 * 60
NFL_PROPS_COARSE_REFRESH_SECONDS = 2 * 60 * 60
_last_nfl_props_scan: float = 0.0   # epoch seconds of last NFL props sweep

def _nfl_props_tight_window() -> bool:
    """True during real NFL kickoff windows (PDT): Thu 3-9pm (TNF ~5:15pm),
    all Sunday 7am-9pm (early/late/SNF slate), Mon 3-9pm (MNF ~5:15pm).
    Python weekday(): Mon=0 .. Sun=6."""
    from datetime import timedelta as _td
    now = datetime.now(timezone.utc) - _td(hours=7)
    wd, h = now.weekday(), now.hour
    if wd == 3:                      # Thursday
        return 15 <= h < 21
    if wd == 6:                      # Sunday
        return 7 <= h < 21
    if wd == 0:                      # Monday
        return 15 <= h < 21
    return False

def _nfl_props_refresh_interval() -> int:
    if not _nfl_window_open():
        return 10 ** 9
    return NFL_PROPS_TIGHT_REFRESH_SECONDS if _nfl_props_tight_window() else NFL_PROPS_COARSE_REFRESH_SECONDS

# ── NCAAF scheduling (added 2026-09-09, game lines only) ─────────────────────
# No player props exist on Kalshi for college football -- confirmed by
# scoping the full CFB series list: only season-long stat-leader/award
# futures (e.g. "who leads the SEC in passing yards"), not per-game threshold
# props like NFL's KXNFLREC-style markets. scan_player_props doesn't apply
# here at all -- this is spread/total/moneyline only.
#
# Game-line cost is trivial regardless of the much larger slate (100+ games/
# week vs NFL's 16): fetch_odds_index bills per UNIQUE MARKET KEY returned in
# the bulk call (h2h+spread+total = 3 credits), not per game, so one CFB
# index refresh costs exactly what NFL's does. Flat cadence, same as NFL's
# game lines and for the same reason: a live spot check (2026-09-09, 31 real
# games, moneyline only) found Kalshi's CFB pricing meaningfully less
# efficient than NFL's -- 4 of 62 side-comparisons cleared 2%+ raw edge vs
# zero ever on NFL's game lines -- worth the same attention all week, not
# just Saturday (lines move and get posted throughout the week regardless).
NCAAF_SCANNING_ENABLED    = False  # PAUSED 2026-09-21 (user call, "we scrapped ncaa entirely") --
                                    # found the code still had this flag on, a real mismatch from
                                    # what the user believed was already off. No open NCAAF
                                    # positions at pause time (checked live). Code intact; the
                                    # data collected (moneyline/spread/total edges + the real
                                    # School-vs-School-State matching bug this session found and
                                    # fixed) stays as a real, settled reference if CFB is
                                    # revisited later.
NCAAF_WINDOW_START_H      = 6    # 6am PDT
NCAAF_WINDOW_END_H        = 22   # 10pm PDT
NCAAF_GAME_REFRESH_SECONDS = 45 * 60
_last_ncaaf_scan: float = 0.0   # epoch seconds of last NCAAF game-line sweep

def _ncaaf_refresh_interval() -> int:
    if not NCAAF_SCANNING_ENABLED:
        return 10 ** 9
    h = _pdt_hour()
    return NCAAF_GAME_REFRESH_SECONDS if (NCAAF_WINDOW_START_H <= h < NCAAF_WINDOW_END_H) else 10 ** 9

def _scan_due(now_ts: float, last_ts: float, interval: int) -> bool:
    """True when a gated scan should run. An interval >= 10**9 means OFF
    (disabled / outside window). Without this check, `now_ts - last >= 10**9`
    is TRUE on the first cycle after every restart (last starts at 0 and epoch
    time is ~1.76e9), so every paused sport fired one paid sweep per deploy.
    Found 2026-10-20 when NCAAF (paused 2026-09-21) fetched after a deploy."""
    return interval < 10 ** 9 and now_ts - last_ts >= interval

_zero_edge_alerted     = False      # suppresses duplicate alerts per drought
_ZERO_EDGE_ALERT_SCANS = 60         # 60 × 2-min scan = 2 hours of silence

# ── Scan staleness detector ───────────────────────────────────────────────────
# Separate watchdog thread checks _state["last_scan"] every 60s.
# If >10 minutes pass without a completed scan during game hours, the scan
# thread is considered HUNG (blocked on network I/O but still alive) — fire
# alert + force-restart it regardless of is_alive() status.
_scan_stale_alerted    = False      # suppresses duplicate stale alerts
_SCAN_STALE_MINUTES    = 20         # minutes without a scan = hung thread (20 min allows for cold-start on Railway)
_watchdog_last_tick: float = 0.0    # epoch seconds of last watchdog loop tick — exposed in /api/scan
_BOOT_TIME: float      = time.time()  # process start time — used by watchdog cold-start check
_cold_start_alerted    = False      # fires once if last_scan stays None >10 min during game hours
_save_bets_alerted     = False      # fires once per session if _save_bets fails (disk/permission error)

# ── Kalshi auth failure detector ──────────────────────────────────────────────
_kalshi_auth_failed    = False      # set True on first 401; cleared on successful scan
_kalshi_auth_alerted   = False      # suppresses duplicate auth-failure Discord alerts

# ── Odds staleness detector ────────────────────────────────────────────────────
# Fires a Discord alert when the odds index hasn't refreshed in >2 hours during
# game hours — catches a silent odds-thread hang that watchdog misses (thread alive but stuck).
_odds_stale_alerted    = False      # suppresses duplicate odds-stale alerts
_ODDS_STALE_MINUTES    = 120        # 2 hours without an odds refresh = alert

# ── Discord alert log (visible in UI) ─────────────────────────────────────────
_discord_log: List[dict] = []
_discord_log_lock = threading.Lock()
_DISCORD_LOG_MAX  = 25


def _log_discord(ok: bool, preview: str, error: str = ""):
    with _discord_log_lock:
        _discord_log.append({
            "ts":      datetime.now().isoformat(),
            "ok":      ok,
            "preview": preview[:80],
            "error":   error[:200] if error else "",
        })
        if len(_discord_log) > _DISCORD_LOG_MAX:
            _discord_log.pop(0)


def send_discord(embed: dict, content: str = "") -> bool:
    """Send a Rich Embed to Discord via webhook. Returns True on success.

    content  = text shown in the phone push notification preview (plain text).
    embed    = Discord embed object (color, title, fields, footer, etc).

    Discord mobile shows `content` in the lock-screen notification, so we put
    the most critical info (edge %, Kelly $) there so no unlock needed.
    """
    if not _DISCORD_WEBHOOK:
        _log_discord(False, content, "DISCORD_WEBHOOK not set")
        return False
    try:
        import requests as _req
        resp = _req.post(
            _DISCORD_WEBHOOK,
            json={"content": content, "embeds": [embed]},
            timeout=10,
        )
        ok = resp.status_code in (200, 204)
        _log_discord(ok, content, "" if ok else resp.text[:200])
        print(f"  Discord alert {'sent ✓' if ok else f'FAIL {resp.status_code}'}")
        return ok
    except Exception as exc:
        _log_discord(False, content, str(exc))
        print(f"  Discord ERROR: {exc}")
        return False


def _prob_to_american_str(p: Optional[float]) -> str:
    """Convert decimal probability to a cents price string, e.g. 0.55 → '55¢'.
    (Named *american for back-compat; now returns Kalshi-style cents prices.)"""
    if p is None or p <= 0 or p >= 1:
        return "?"
    return f"{round(p * 100)}¢"


def _sms_kelly(e: dict) -> float:
    """Compute 0.25 fractional Kelly (with CLV multiplier) matching the model."""
    k    = e.get("kalshi", 0.5)
    edge = e.get("edge", 0)          # post-haircut adj. edge (0–1 decimal)
    if k <= 0 or k >= 1 or edge <= 0:
        return 0.0
    full_kelly = edge / (1.0 - k)
    clv_mults  = _get_clv_multipliers()
    clv_mult   = clv_mults.get(_calib_bucket(e), 1.0)
    return min(full_kelly * 0.25 * clv_mult, 0.05)


# ── Ready-to-post tweet drafts ────────────────────────────────────────────────
# When a FUNDED edge alert fires, also emit a formatted, ready-to-post tweet to
# Discord for the user to review and post MANUALLY. Deliberately NOT auto-posted:
# publishing to a public account is a per-post human decision, and these are
# still-validating edges. Only rides the funded-edge alert path (shadow/$0 bets
# never reach here), so drafts are only for picks worth standing behind.
TWEET_DRAFTS_ENABLED = True

def _pick_phrase(e: dict) -> str:
    """Readable pick text, e.g. 'Spencer Strider: 6+ Ks — NO' or 'ATL @ NYM — YES'."""
    title = (e.get("title") or e.get("matchup") or "").strip()
    side  = e.get("side", "")
    return f"{title} — {side}" if title else (side or "—")

def _format_edge_tweet(group_edges: list, best: dict) -> str:
    """Build a <=280-char tweet draft for a game's best edge. Punchy but honest —
    the hook is the sharp-fair-vs-market-price gap, no tout language."""
    ep   = round(best.get("edge_pct", 0), 1)
    kc   = round(best.get("kalshi", 0.5) * 100)
    fair = best.get("fair")
    fc   = round(fair * 100) if fair is not None else None
    stars = "🔥" if ep >= 10 else "⚡" if ep >= 7 else "📈"
    lines = [f"{stars} EV edge — {best.get('matchup','')}", "",
             f"Pick: {_pick_phrase(best)}"]
    lines.append(f"Sharp fair {fc}% vs Kalshi {kc}¢  →  +{ep}% edge"
                 if fc is not None else f"Kalshi {kc}¢  →  +{ep}% edge")
    if len(group_edges) > 1:
        lines.append(f"(+{len(group_edges)-1} more on this game)")
    lines += ["", "Fair value = Pinnacle no-vig. Tracking to close. #Kalshi"]
    txt = "\n".join(lines)
    return txt if len(txt) <= 280 else txt[:279] + "…"


def _alert_top10(newly_logged: list = None):
    """
    After each scan, alert on newly logged bets + gone-edge follow-ups.

    Alerts fire exactly once per bet (keyed by matchup+title+side+date).
    Retry-safe: if send_discord fails, the key is NOT added to _alerted_keys,
    so the next cycle will retry by catching the bet in the recent-unalerted
    sweep (flagged within last 30 min, still open, not yet alerted).
    """
    global _alerted_keys

    # Always read current scan edges — needed for gone-edge follow-up
    with _lock:
        game_edges = list(_state.get("edges", []))

    min_edge = _ALERT_MIN

    # Primary: bets logged this cycle. Excludes shadow bets ($0 stake, not a
    # real position) — the retry safety net below already excluded them; this
    # path didn't, so a shadow bet (TB overconfident-tail, WNBA, MLB
    # moneyline) clearing edge threshold could fire a "new bet" alert for a
    # position that was never actually staked. Fixed 2026-07-17 for consistency.
    this_cycle = sorted(
        [b for b in (newly_logged or [])
         if b.get("edge_pct", 0) >= min_edge * 100 and not b.get("shadow")],
        key=lambda x: x.get("edge_pct", 0), reverse=True,
    )

    # Retry safety net: open bets flagged in the last 30 min that never got
    # an alert (covers send_discord failures and any edge-case skip paths).
    _cutoff = (datetime.now(timezone.utc) - __import__('datetime').timedelta(minutes=30)).isoformat()
    with _bets_lock:
        recent_bets = list(_bets)
    retry_bets = [
        b for b in recent_bets
        if b["status"] == "open"
        and b.get("edge_pct", 0) >= min_edge * 100
        and not b.get("shadow")
        and b.get("flagged_at", "") >= _cutoff
        and _edge_key(b) not in _alerted_keys
        and b not in this_cycle   # don't double-count bets already in this_cycle
    ]
    if retry_bets:
        print(f"  Discord retry: {len(retry_bets)} unalerted bet(s) from last 30 min")

    all_edges = this_cycle + retry_bets

    now_utc = datetime.now(timezone.utc)
    clv_mults = _get_clv_multipliers()

    # ── Filter: skip already-alerted and started games ────────────────────────
    to_alert = []
    for e in all_edges:
        key = _edge_key(e)
        if key in _alerted_keys:
            continue   # already alerted — skip

        ticker = e.get("ticker", "")
        game_start = _parse_ticker_start_time(ticker)
        if game_start is None:
            exp_str = e.get("expiration_time") or e.get("expected_expiration_time") or ""
            if exp_str:
                try:
                    from datetime import timedelta as _tda
                    exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
                    is_bball = "NBA" in ticker.upper()   # matches KXNBA* and KXWNBA*
                    game_start = exp_dt - _tda(hours=4.0 if is_bball else 3.5)
                except (ValueError, AttributeError):
                    pass
        if game_start and game_start < now_utc:
            # Game already started — silence without alerting
            _alerted_keys.add(key)
            _save_alerted_keys(_alerted_keys, _gone_alerted_keys)
            continue

        to_alert.append(e)

    # ── Group by game so one game → one Discord ping ──────────────────────────
    # Multiple markets on the same game (e.g. Total YES + Spread YES) get
    # bundled into a single embed instead of firing separate notifications.
    import re as _re_alert
    def _game_group_key(e: dict) -> str:
        norm = _re_alert.sub(r"[^a-z0-9]", "", e.get("matchup", "").lower())
        return f"{norm}|{_parse_ticker_date(e.get('ticker','')) or ''}"

    from collections import OrderedDict
    groups: OrderedDict = OrderedDict()
    for e in to_alert:
        gk = _game_group_key(e)
        groups.setdefault(gk, []).append(e)

    ts = datetime.now().strftime("%I:%M %p")

    for gk, group_edges in groups.items():
        # Sort markets within group: highest edge first
        group_edges.sort(key=lambda x: x.get("edge_pct", 0), reverse=True)
        best = group_edges[0]   # lead with the strongest edge

        best_ep    = round(best.get("edge_pct", 0), 1)
        best_k     = best.get("kalshi", 0.5)
        best_fair  = best.get("fair")
        best_side  = best.get("side", "?")
        best_kelly = _sms_kelly(best)
        best_kelly_bet = round(best_kelly * PERF_BANKROLL, 2)
        best_kelly_pct = round(best_kelly * 100, 2)

        # Lock-screen preview — shows the top edge + total count
        stars = "🔥" if best_ep >= 10 else "⚡" if best_ep >= 7 else "📈"
        extra = f" (+{len(group_edges)-1} more)" if len(group_edges) > 1 else ""
        clv_tag = " (½ cal)" if clv_mults.get(_calib_bucket(best), 1.0) == 0.5 else ""
        content = (f"{stars} **{best.get('matchup','')}**{extra}  "
                   f"+{best_ep}% edge | Kelly **${best_kelly_bet:.0f}**{clv_tag}")

        # Embed color driven by best edge in group
        color = 0x00c853 if best_ep >= 10 else 0xffe57a if best_ep >= 7 else 0x2979ff
        conf_label = ("★★★ HIGH CONF" if best.get("confidence", 0) >= 0.80
                      else "★★ MED CONF" if best.get("confidence", 0) >= 0.50
                      else "★ LOW CONF")

        # Build one field block per market in the group
        market_fields = []
        for e in group_edges:
            ep        = round(e.get("edge_pct", 0), 1)
            k         = e.get("kalshi", 0.5)
            fair_p    = e.get("fair")
            side      = e.get("side", "?")
            mtype     = e.get("mkt_type", "").upper()
            kf        = _sms_kelly(e)
            kb        = round(kf * PERF_BANKROLL, 2)
            kp        = round(kf * 100, 2)
            ka        = _prob_to_american_str(k)
            fa        = _prob_to_american_str(fair_p)
            ct        = " (½ cal)" if clv_mults.get(_calib_bucket(e), 1.0) == 0.5 else ""
            market_fields.append({
                "name":   f"[{mtype}] {e.get('title','')}  —  {side}",
                "value":  (f"`+{ep}%` adj EV  •  Kelly `${kb:.0f}` ({kp}%){ct}\n"
                           f"Kalshi `{ka}`  •  Fair `{fa}`"),
                "inline": False,
            })

        embed = {
            "color":       color,
            "author":      {"name": f"Kalshi EV Scanner  •  {ts}"},
            "title":       best.get("matchup", ""),
            "description": f"{conf_label}  •  {len(group_edges)} market{'s' if len(group_edges)>1 else ''} flagged",
            "fields":      market_fields,
            "footer":      {"text": "⚠ Prices from scan time — verify live before betting  •  Pinnacle fair value"},
            "timestamp":   datetime.now(timezone.utc).isoformat(),
        }

        ok = send_discord(embed, content)
        if ok:
            for e in group_edges:
                key = _edge_key(e)
                _alerted_keys.add(key)
            _save_alerted_keys(_alerted_keys, _gone_alerted_keys)
            # Ready-to-post tweet draft (manual post — never auto-published)
            if TWEET_DRAFTS_ENABLED:
                try:
                    _tw = _format_edge_tweet(group_edges, best)
                    send_discord(None, f"🐦 **Draft tweet** ({len(_tw)}/280) — review & post manually:\n```\n{_tw}\n```")
                except Exception as _tw_exc:
                    print(f"  tweet draft error: {_tw_exc}")

    # ── Follow-up: alert when a previously flagged edge is gone ──────────────
    # Fires once per edge when it drops out of the current scan results,
    # giving you a heads-up before you place the bet.
    current_keys = {_edge_key(e) for e in game_edges}
    for key in list(_alerted_keys):
        if key in _gone_alerted_keys:
            continue   # already sent the correction notice
        if key in current_keys:
            continue   # edge still live

        # Edge was alerted but is no longer in current scan — line corrected.
        parts = key.split("|")
        matchup, title, side = parts[0], parts[1], parts[2]

        # Gate (2026-07-29, user request): only fire "LINE CORRECTED" when KALSHI's
        # own price actually moved >= 1 cent. An edge drops out of the scan for many
        # reasons that are NOT a Kalshi line move — a Pinnacle shift, threshold
        # noise, or a scan cycle that simply didn't include the market — and those
        # were firing a false "line corrected" ping right after the edge alert.
        # kalshi_pct is the bet-side price in cents (kalshi * 100), so a >=1c change
        # in it IS the Kalshi line moving 1 cent. Exact-key lookup (alerted key ==
        # edge-history key, both from _edge_key); matchup-prefix only as a fallback.
        with _edge_history_lock:
            hist = _edge_price_history.get(key) or next(
                (h for k2, h in _edge_price_history.items() if k2.startswith(f"{matchup}|")),
                None,
            )
        _first_k = hist.get("first_kalshi_pct") if hist else None
        _last_k  = hist.get("last_kalshi_pct")  if hist else None
        kalshi_shift = (_last_k - _first_k) if (_first_k is not None and _last_k is not None) else None
        if kalshi_shift is None or abs(kalshi_shift) < 1.0:
            # Kalshi line hasn't moved >= 1c → not a real correction. Don't alert,
            # and don't mark it gone-alerted, so a genuine >=1c move later can still fire.
            continue

        _first_pin = hist.get("first_pin_pct") if hist else None
        _last_pin  = hist.get("last_pin_pct")  if hist else None
        pin_shift  = (_last_pin - _first_pin) if (_first_pin is not None and _last_pin is not None) else None
        reason = f"Kalshi line moved {kalshi_shift:+.0f}¢"
        if pin_shift is not None and abs(pin_shift) >= 1:
            reason += f" (Pinnacle also shifted {pin_shift:+.1f}pp)"

        ts = datetime.now().strftime("%I:%M %p")
        content_gone = f"🚫 **EDGE GONE** — {title} ({side}) | {reason}"
        embed_gone = {
            "color": 0xf85149,   # red
            "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  LINE CORRECTED"},
            "title": matchup,
            "description": f"**{title}**  —  Side: **{side}**",
            "fields": [
                {"name": "Status",  "value": "❌ Edge no longer +EV — do not bet", "inline": False},
                {"name": "Reason",  "value": reason,                                "inline": False},
            ],
            "footer": {"text": "This fires once when a flagged edge disappears from the scan"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        ok = send_discord(embed_gone, content_gone)
        if ok:
            _gone_alerted_keys.add(key)
            _save_alerted_keys(_alerted_keys, _gone_alerted_keys)


def _alert_min_threshold() -> float:
    return _ALERT_MIN


def send_test_discord() -> bool:
    """Fire a test Discord embed with a dummy edge — call this to verify the webhook."""
    ts = datetime.now().strftime("%I:%M %p")
    content = "⚡ **+6.1% edge** | Kelly **$23** (2.3%)  ← TEST ALERT"
    embed = {
        "color": 0x2979ff,
        "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  TEST"},
        "title": "Atlanta Braves @ Arizona Diamondbacks",
        "description": "**Total Runs Over 8.5**  —  Side: **YES**",
        "fields": [
            {"name": "Adj. Edge",    "value": "`+6.1%`",           "inline": True},
            {"name": "Kelly Stake",  "value": "`$23` (2.3%)",       "inline": True},
            {"name": "Confidence",   "value": "★★ MED CONF",        "inline": True},
            {"name": "Kalshi Price", "value": "`-120`  (55¢)",      "inline": True},
            {"name": "Fair Value",   "value": "`-138`",             "inline": True},
            {"name": "Books",        "value": "PIN+DK+FD",          "inline": True},
        ],
        "footer": {"text": f"Bankroll $1000  •  Min edge {round(_ALERT_MIN*100,1)}%  •  Pinnacle fair value · DK+FD confirm"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return send_discord(embed, content)


def _send_zero_edge_alert(hours: float) -> None:
    """Fire a Discord health-check alert when no edges found for `hours` hours."""
    ts = datetime.now().strftime("%-I:%M %p")
    embed = {
        "color": 0xFF4444,   # red
        "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  HEALTH CHECK"},
        "title": "⚠️ No edges found in the last {:.0f} hours".format(hours),
        "description": (
            "The scanner has been running but found **zero qualifying edges** "
            "for the past **{:.0f} hours** during game hours.\n\n"
            "This likely means a **silent data pipeline failure** — "
            "not a market condition. Common causes:\n"
            "• Odds API returning an error (bad market param, quota, timeout)\n"
            "• Kalshi API auth failure\n"
            "• All Pinnacle lines failing to match any Kalshi threshold\n\n"
            "Check the scanner logs immediately."
        ).format(hours),
        "footer": {"text": "Alert fires once per drought — resets when next edge is found"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    content = f"⚠️ Scanner health check: no edges in {hours:.0f}h — possible pipeline failure"
    ok = send_discord(embed, content)
    print(f"  Zero-edge alert sent (streak={_zero_edge_streak} scans / {hours:.1f}h): {'✓' if ok else 'FAILED'}")


def _send_scan_stale_alert(minutes: float) -> None:
    """Fire a Discord alert when the scan thread appears hung — no scan in `minutes` min."""
    ts = datetime.now().strftime("%-I:%M %p")
    embed = {
        "color": 0xE74C3C,   # red
        "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  THREAD WATCHDOG"},
        "title": f"🚨 Scan thread hung — {minutes:.0f} min without a scan",
        "description": (
            f"The scan thread has **not completed a scan in {minutes:.0f} minutes** "
            f"during game hours, but `is_alive()` returns True.\n\n"
            f"This is a **hung thread** — blocked on a network call that never timed out "
            f"(Mac sleep / stalled Kalshi or Odds API connection).\n\n"
            f"**Auto-restarting the scan thread now.**\n\n"
            f"You may miss edges during this window. Check scanner logs."
        ),
        "fields": [
            {"name": "Common causes", "value":
             "• Mac went to sleep during a scan cycle\n"
             "• Kalshi API connection hung (no timeout triggered)\n"
             "• Network reconnected after long offline period\n"
             "• Odds API response stalled mid-stream", "inline": False},
        ],
        "footer": {"text": "Watchdog checks staleness every 60s — fires once per hung episode"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    content = f"🚨 Scan thread hung {minutes:.0f}min — watchdog auto-restarting"
    ok = send_discord(embed, content)
    print(f"  Scan-stale alert sent ({minutes:.0f} min since last scan): {'✓' if ok else 'FAILED'}")


def _send_auth_failed_alert(status_code: int) -> None:
    """Fire a Discord alert when Kalshi returns 401/403 — API key or private key issue."""
    ts = datetime.now().strftime("%-I:%M %p")
    embed = {
        "color": 0xE74C3C,
        "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  AUTH FAILURE"},
        "title": f"🔑 Kalshi API auth failed (HTTP {status_code})",
        "description": (
            f"Every Kalshi API call is returning **HTTP {status_code}**.\n\n"
            "The scanner is running but **cannot fetch any markets** — "
            "no edges will be found until this is fixed.\n\n"
            "**Possible causes:**\n"
            "• `KALSHI_API_KEY` env var is missing or wrong\n"
            "• `mannyxolo.txt` private key file is missing or corrupted\n"
            "• Kalshi rotated your API credentials\n"
            "• Clock skew on the server (signature timestamp rejected)"
        ),
        "footer": {"text": "Fires once per auth-failure episode — clears when scans resume"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    content = f"🔑 Kalshi auth failed (HTTP {status_code}) — scanner cannot fetch markets"
    ok = send_discord(embed, content)
    print(f"  Auth-failed alert sent (HTTP {status_code}): {'✓' if ok else 'FAILED'}")


def _send_odds_stale_alert(minutes: float) -> None:
    """Fire a Discord alert when the odds index hasn't refreshed in >2 hours."""
    ts = datetime.now().strftime("%-I:%M %p")
    embed = {
        "color": 0xFF9800,   # orange
        "author": {"name": f"Kalshi EV Scanner  •  {ts}  •  ODDS STALE"},
        "title": f"⚠️ Odds index stale — {minutes:.0f} min since last refresh",
        "description": (
            f"The Odds API index hasn't updated in **{minutes:.0f} minutes** during game hours.\n\n"
            "Edges may be based on stale book lines. Common causes:\n"
            "• Odds API monthly quota exhausted (check your dashboard)\n"
            "• Odds API returned an error / rate-limited\n"
            "• `odds` background thread is hung on a slow request"
        ),
        "footer": {"text": "Fires once per stale episode — clears when odds refresh resumes"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    content = f"⚠️ Odds index stale {minutes:.0f}min — possible Odds API quota/error"
    ok = send_discord(embed, content)
    print(f"  Odds-stale alert sent ({minutes:.0f} min since last refresh): {'✓' if ok else 'FAILED'}")


def _run_odds_refresh():
    """
    Fetch fresh Pinnacle odds (MLB — NBA faded, WNBA runs its own loop) and
    update the cached index. MLB: totals only = 1 credit/call (measured live
    2026-08-12; each of h2h/spreads bills as a separate credit on top).

    Spread + moneyline paused 2026-08-12 (user call, "waste of credits"):
    KXMLBSPREAD had produced ZERO bets ever (verified against the live bet
    record) despite being funded, not shadow — a fully efficient market that
    never found an edge. KXMLBGAME (moneyline) was already shadow with only 3
    bets total, awaiting a CLV track record it was never going to get fast
    enough to justify the h2h fetch. Together they cost ~2 extra credits/call
    (~1,000/day, ~30k/month) for nothing. Flip include_h2h/include_spreads
    back to True below to restore either.
    """
    global _cached_mlb_index, _cached_nba_index, _last_odds_refresh, \
           _last_odds_cache_success, _odds_game_count
    if not MLB_SCANNING_ENABLED:
        return
    print(f"\n  ── Odds index refresh  {datetime.now().strftime('%H:%M:%S')} ──")

    try:
        mlb_idx, _ = fetch_odds_index(
            "baseball_mlb", total_range=(5.0, 14.0), spread_limit=3.0,
            include_h2h=False, include_spreads=False,
        )
        _record_component_credit("MLB Totals", LAST_ODDS_USAGE.get("last_cost"))
        if mlb_idx is not None:
            n_games = len(mlb_idx) // max(1, 2)
            with _odds_cache_lock:
                _cached_mlb_index       = mlb_idx
                _last_odds_cache_success = time.time()
                _odds_game_count        = n_games
            print(f"  MLB index cached: {n_games} matchups")
        else:
            print("  WARNING: fetch_odds_index returned None — Pinnacle cache not updated")
    except Exception as exc:
        print(f"  ERROR refreshing MLB odds index: {exc}")
        # On 401 (credits exhausted), wipe the cache — stale odds produce phantom
        # edges when compared against current Kalshi prices (especially in-game).
        if "401" in str(exc):
            with _odds_cache_lock:
                _cached_mlb_index = None
            print("  MLB odds cache cleared — will not scan until credits restore")

    # NBA odds fetch removed — NBA faded permanently 2026-05-26; credits reallocated to 1-min MLB scans

    with _odds_cache_lock:
        _last_odds_refresh = time.time()


def _background_odds_loop():
    """Refresh book-odds cache on an adaptive schedule (costs 2 credits/refresh — spreads+totals)."""
    # On Railway, give the HTTP server 10 s to start accepting connections before
    # making any outbound network calls — keeps cold-start inside the healthcheck window.
    if os.environ.get("RAILWAY_ENVIRONMENT"):
        time.sleep(10)
    try:
        _run_odds_refresh()      # run immediately so first Kalshi scan has data
    except Exception as exc:
        print(f"  Odds refresh (initial) error: {exc}")
    while True:
        time.sleep(_odds_refresh_interval())
        try:
            _run_odds_refresh()
        except Exception as exc:
            print(f"  Odds refresh loop error: {exc}")


def _run_wnba_odds_refresh():
    """Fetch fresh Pinnacle WNBA odds and update the cached index. Separate
    from _run_odds_refresh() because WNBA runs its own single-window schedule
    (see _wnba_odds_refresh_interval()), not MLB's four-window day."""
    global _cached_wnba_index, _last_wnba_odds_refresh, _last_wnba_cache_success, _wnba_game_count
    print(f"\n  ── WNBA odds index refresh  {datetime.now().strftime('%H:%M:%S')} ──")
    try:
        wnba_idx, _ = fetch_odds_index(
            "basketball_wnba", total_range=(130.0, 190.0), spread_limit=25.0
        )
        _record_component_credit("WNBA Game Lines", LAST_ODDS_USAGE.get("last_cost"))
        if wnba_idx is not None:
            n_games = len(wnba_idx) // max(1, 2)
            with _odds_cache_lock:
                _cached_wnba_index        = wnba_idx
                _last_wnba_cache_success  = time.time()
                _wnba_game_count          = n_games
            print(f"  WNBA index cached: {n_games} matchups")
        else:
            print("  WARNING: WNBA fetch_odds_index returned None — cache not updated")
    except Exception as exc:
        print(f"  ERROR refreshing WNBA odds index: {exc}")
        if "401" in str(exc):
            with _odds_cache_lock:
                _cached_wnba_index = None
            print("  WNBA odds cache cleared — will not scan until credits restore")
    with _odds_cache_lock:
        _last_wnba_odds_refresh = time.time()


def _background_wnba_odds_loop():
    """WNBA odds cache refresh — sleeps hard outside the evening window since
    _wnba_odds_refresh_interval() returns 10**9 seconds when off."""
    if os.environ.get("RAILWAY_ENVIRONMENT"):
        time.sleep(10)
    while True:
        interval = _wnba_odds_refresh_interval()
        if interval >= 10 ** 9:
            # Outside the window — sleep in 30-min chunks so a mid-sleep
            # restart (watchdog) doesn't leave us waiting a full "forever".
            time.sleep(30 * 60)
            continue
        try:
            _run_wnba_odds_refresh()
        except Exception as exc:
            print(f"  WNBA odds refresh loop error: {exc}")
        time.sleep(interval)


def _run_scan():
    """
    Main scan cycle.

    SOURCE OF TRUTH: Pinnacle line only.
      • Gaussian model removed.
      • DraftKings / FanDuel confirmation steps removed.
      • Edges are invalidated when Pinnacle's no-vig probability shifts ≥ 2 pp
        from the value recorded on the first scan the edge was seen ("pin_first_pct").
        This catches market corrections before we log stale bets.

    Staleness is still tracked via Kalshi price drift (≥ 5 pp) as a secondary
    signal, but the primary invalidation gate is the Pinnacle line shift.
    """
    # Pinnacle-line shift threshold for invalidating an edge (percentage points)
    PIN_SHIFT_THRESHOLD = 2.0   # pp — Pinnacle moved ≥2 pp → edge is stale

    with _lock:
        _state["scanning"] = True
        _state["error"]    = None

    try:
        # Read cached indices (populated by _background_odds_loop).
        # IMPORTANT: if the cache is still cold (background loop hasn't finished
        # its first refresh), we skip this scan cycle entirely rather than letting
        # scan_sport fall back to a live fetch.  That fallback costs 1 credit every
        # 2 minutes — ~720 credits/day — with zero detection benefit over waiting
        # for the scheduled refresh (which runs within seconds of startup).
        with _odds_cache_lock:
            mlb_idx  = _cached_mlb_index
            nba_idx  = _cached_nba_index
            wnba_idx = _cached_wnba_index

        if mlb_idx is None and MLB_SCANNING_ENABLED:
            print("  Odds cache cold — skipping scan cycle (background refresh in progress)")
            with _lock:
                _state["scanning"] = False
            return

        # MLB Totals only. Spread (KXMLBSPREAD) and moneyline (KXMLBGAME) paused
        # 2026-08-12 — spread was funded but had produced zero bets ever;
        # moneyline was shadow with 3 bets total, never near a CLV verdict. The
        # underlying fetch no longer requests h2h/spreads at all (see
        # _run_odds_refresh()), so mlb_idx has no data for those series anyway;
        # spread_series/ml_series dropped here to match rather than run scan
        # logic against an index that will never have anything for them. Pass
        # them back in (and flip the fetch flags) to restore either.
        if MLB_SCANNING_ENABLED:
            mlb, mlb_stats, mlb_snapshot = scan_sport(
                label="MLB — Totals",
                spread_series=None,
                total_series="KXMLBTOTAL",
                ml_series=None,
                odds_sport="baseball_mlb",
                abbr_map=MLB_ABBR,
                spread_std=MLB_SPREAD_STD,
                total_std=MLB_TOTAL_STD,
                game_index=mlb_idx,
            )
        else:
            # Never call scan_sport with an empty index -- its self-fetch
            # fallback would spend credits on a live Pinnacle pull.
            mlb, mlb_stats, mlb_snapshot = [], {}, {}

        # NBA faded permanently — credits reallocated to faster MLB scans
        nba = []
        nba_stats = {}

        # Player props — MLB Outs only. Strikeouts retired from the live scan
        # 2026-08-12: the edge died in the Aug 4-5 Kalshi repricing (Kalshi now
        # quotes within ~1c of Pinnacle fair) and never came back; scanning it
        # at K's old 10-15min cadence cost ~950-1,050 credits/day for zero
        # funded bets. k_edge_snapshot.py keeps a ~15 credits/day tripwire
        # running (1 credit/game/day) — if that shows the edge is back, restore
        # this block to fold "pitcher_strikeouts" into the markets string.
        #
        # Outs now runs on its own independent throttle (previously piggybacked
        # on K's props-scan gate, which only existed to serve K's cadence).
        global _last_outs_scan
        now_ts = time.time()
        _outs_due = (MLB_SCANNING_ENABLED
                     and now_ts - _last_outs_scan >= OUTS_REFRESH_SECONDS
                     and not _all_games_commenced())
        if _outs_due:
            try:
                mlb_props, _fresh_prop_snap, _outs_credits = scan_player_props(
                    odds_sport="baseball_mlb", abbr_map=MLB_ABBR, prop_markets="pitcher_outs")
                _record_component_credit("MLB Outs", _outs_credits)
            except Exception as _prop_exc:
                print(f"  Props scan error: {_prop_exc}")
                mlb_props, _fresh_prop_snap = [], {}
            _last_outs_scan = now_ts
        else:
            mlb_props, _fresh_prop_snap = [], {}

        # WNBA — single evening window, own cache/cadence (added 2026-07-10).
        # Cold cache (outside the window, or before first successful fetch)
        # just means no WNBA edges this cycle — doesn't block MLB scanning.
        # WNBA_SCANNING_ENABLED check is a belt-and-suspenders guard: the
        # pre-close CLV fetch (for the one already-open WNBA bet) can still
        # repopulate _cached_wnba_index as a side effect even while scanning
        # is paused, so "wnba_idx is not None" alone isn't a reliable off switch.
        if WNBA_SCANNING_ENABLED and wnba_idx is not None:
            try:
                wnba, wnba_stats, _wnba_snapshot = scan_sport(
                    label="WNBA — Spread & Totals",
                    spread_series="KXWNBASPREAD",
                    total_series="KXWNBATOTAL",
                    ml_series=None,
                    odds_sport="basketball_wnba",
                    abbr_map=WNBA_ABBR,
                    spread_std=WNBA_SPREAD_STD,
                    total_std=WNBA_TOTAL_STD,
                    game_index=wnba_idx,
                )
            except Exception as _wnba_exc:
                print(f"  WNBA scan error: {_wnba_exc}")
                wnba, wnba_stats = [], {}
        else:
            wnba, wnba_stats = [], {}

        global _last_wnba_props_scan
        if _scan_due(now_ts, _last_wnba_props_scan, _wnba_props_refresh_interval()):
            try:
                wnba_props, _fresh_wnba_prop_snap, _wnba_props_credits = scan_wnba_player_props()
                _record_component_credit("WNBA Props", _wnba_props_credits)
            except Exception as _wnba_prop_exc:
                print(f"  WNBA props scan error: {_wnba_prop_exc}")
                wnba_props, _fresh_wnba_prop_snap = [], {}
            _last_wnba_props_scan = now_ts
        else:
            wnba_props, _fresh_wnba_prop_snap = [], {}

        # NBA props — re-added 2026-10-02 (see NBA_PROPS_ENABLED comment above
        # for the scheduling rationale and credit estimate). Game lines stay at
        # the permanent nba=[] placeholder a few lines up — props only, by
        # design. scan_nba_player_props() takes no args: NBA_ABBR/NBA_PROP_SERIES/
        # NBA_PLAYER_PROP_MARKETS are baked into the wrapper in kalshi_ev_scanner.py.
        global _last_nba_props_scan
        if _scan_due(now_ts, _last_nba_props_scan, _nba_props_refresh_interval()):
            try:
                nba_props, _fresh_nba_prop_snap, _nba_props_credits = scan_nba_player_props(
                    lookahead_hours=NBA_PROPS_LOOKAHEAD_HOURS)
                _record_component_credit("NBA Props", _nba_props_credits)
            except Exception as _nba_prop_exc:
                print(f"  NBA props scan error: {_nba_prop_exc}")
                nba_props, _fresh_nba_prop_snap = [], {}
            _last_nba_props_scan = now_ts
        else:
            nba_props, _fresh_nba_prop_snap = [], {}

        # NHL goalie saves (added 2026-10-20) -- see NHL_PROPS_ENABLED block.
        global _last_nhl_props_scan
        if _scan_due(now_ts, _last_nhl_props_scan, _nhl_props_refresh_interval()):
            try:
                nhl_props, _fresh_nhl_prop_snap, _nhl_props_credits = scan_nhl_player_props(
                    lookahead_hours=NHL_PROPS_LOOKAHEAD_HOURS)
                _record_component_credit("NHL Saves", _nhl_props_credits)
            except Exception as _nhl_prop_exc:
                print(f"  NHL props scan error: {_nhl_prop_exc}")
                nhl_props, _fresh_nhl_prop_snap = [], {}
            _last_nhl_props_scan = now_ts
        else:
            nhl_props, _fresh_nhl_prop_snap = [], {}

        # NFL — game lines (spread/total/ml) + player props, added 2026-09-03.
        # No cached background index like MLB/WNBA — self-fetches inline on its
        # own gate (see _nfl_refresh_interval() for why). Total/spread ranges
        # sized for real NFL magnitudes (totals ~30-55, spreads ~1-20), unlike
        # scan_sport's built-in self-fetch fallback which is NBA/WNBA-shaped
        # (170-280 total range) -- so the index is always fetched here rather
        # than left to that fallback. Shadow-first via SHADOW_MARKETS.
        global _last_nfl_scan
        nfl: list = []
        _nfl_snapshot: dict = {}
        if _scan_due(now_ts, _last_nfl_scan, _nfl_refresh_interval()):
            try:
                nfl_idx, _ = fetch_odds_index(
                    "americanfootball_nfl",
                    total_range=(25.0, 65.0), spread_limit=25.0,
                    include_h2h=True, include_spreads=True,
                )
                _record_component_credit("NFL Game Lines", LAST_ODDS_USAGE.get("last_cost"))
                nfl, _nfl_stats, _nfl_snapshot = scan_sport(
                    label="NFL — Spread, Total & Moneyline",
                    spread_series="KXNFLSPREAD",
                    total_series="KXNFLTOTAL",
                    ml_series="KXNFLGAME",
                    odds_sport="americanfootball_nfl",
                    abbr_map=NFL_ABBR,
                    spread_std=NFL_SPREAD_STD,
                    total_std=NFL_TOTAL_STD,
                    game_index=nfl_idx,
                )
            except Exception as _nfl_exc:
                print(f"  NFL scan error: {_nfl_exc}")
                nfl, _nfl_snapshot = [], {}
            _last_nfl_scan = now_ts

        global _last_nfl_props_scan
        nfl_props: list = []
        _fresh_nfl_prop_snap: dict = {}
        if _scan_due(now_ts, _last_nfl_props_scan, _nfl_props_refresh_interval()):
            try:
                nfl_props, _fresh_nfl_prop_snap, _nfl_props_credits = scan_player_props(
                    odds_sport="americanfootball_nfl", abbr_map=NFL_ABBR,
                    max_events=16,   # full Sunday slate can hit 16 games; the shared
                                     # MAX_PROP_EVENTS default (15, sized for MLB) would
                                     # silently drop one game on a full week
                    prop_series=NFL_PROP_SERIES,
                    prop_markets=NFL_PLAYER_PROP_MARKETS,
                    sport_label="NFL", mkt_type_label="prop",
                    parse_event_fn=_parse_nfl_event,
                    lookahead_hours=240,   # ~10 days -- default 48h zeroed every NFL game
                                           # live 2026-09-03 (nearest kickoff was 6+ days out
                                           # even though real Pinnacle odds already existed)
                    retail_fallback_books=NFL_RETAIL_FALLBACK_BOOKS,   # added 2026-09-11 --
                                           # lets 2+ mainstream retail books (DK/FD/BetMGM/
                                           # BetRivers/Fanatics) agreeing stand in for Pinnacle
                                           # on rungs Pinnacle never prices. Structurally
                                           # weaker signal -- forced shadow below regardless
                                           # of SHADOW_MARKETS, tracked as its own row.
                )
                _record_component_credit("NFL Props", _nfl_props_credits)
            except Exception as _nfl_prop_exc:
                print(f"  NFL props scan error: {_nfl_prop_exc}")
                nfl_props, _fresh_nfl_prop_snap = [], {}
            _last_nfl_props_scan = now_ts

        # NCAAF — game lines only, added 2026-09-09 (see NCAAF_SCANNING_ENABLED
        # comment for why: no player props exist on Kalshi for CFB). Same
        # inline-self-fetch shape as NFL's game-line block -- total_range/
        # spread_limit sized wider than NFL's (CFB blowouts routinely run
        # 40-50+ point spreads and 80+ point totals, unlike NFL's tighter
        # range). Shadow-first via SHADOW_MARKETS.
        global _last_ncaaf_scan
        ncaaf: list = []
        _ncaaf_snapshot: dict = {}
        if _scan_due(now_ts, _last_ncaaf_scan, _ncaaf_refresh_interval()):
            try:
                ncaaf_idx, _ = fetch_odds_index(
                    "americanfootball_ncaaf",
                    total_range=(20.0, 100.0), spread_limit=60.0,
                    include_h2h=True, include_spreads=True,
                )
                _record_component_credit("NCAAF Game Lines", LAST_ODDS_USAGE.get("last_cost"))
                ncaaf, _ncaaf_stats, _ncaaf_snapshot = scan_sport(
                    label="NCAAF — Spread, Total & Moneyline",
                    spread_series="KXNCAAFSPREAD",
                    total_series="KXNCAAFTOTAL",
                    ml_series="KXNCAAFGAME",
                    odds_sport="americanfootball_ncaaf",
                    abbr_map=NCAAF_ABBR,
                    spread_std=NCAAF_SPREAD_STD,
                    total_std=NCAAF_TOTAL_STD,
                    game_index=ncaaf_idx,
                )
            except Exception as _ncaaf_exc:
                print(f"  NCAAF scan error: {_ncaaf_exc}")
                ncaaf, _ncaaf_snapshot = [], {}
            _last_ncaaf_scan = now_ts

        # Soccer — one sweep on a shared cadence across every configured league,
        # but only leagues with enabled=True in SOCCER_LEAGUES actually scan
        # (MLS through Chile Primera stay individually paused; La Liga/EPL run).
        # Each active league self-gates via the FREE /events short-circuit
        # inside scan_soccer (0 credits on off-days); only active leagues spend
        # the paid Pinnacle call. All shadow-first via SHADOW_MARKETS.
        global _last_soccer_scan
        soccer: list = []
        if _scan_due(now_ts, _last_soccer_scan, _soccer_refresh_interval()):
            for _cfg in SOCCER_LEAGUES:
                if not _cfg.get("enabled", True):
                    continue
                try:
                    _league_edges, _ = scan_soccer(_cfg)
                    soccer.extend(_league_edges)
                except Exception as _soc_exc:
                    print(f"  {_cfg['label']} scan error: {_soc_exc}")
            _last_soccer_scan = now_ts

        # Tennis — ATP + WTA match-winner, one sweep on a shared cadence. Each
        # tour self-gates via the FREE upcoming-match short-circuit inside
        # scan_tennis (0 credits when nothing is close); only tours with a match
        # in the window spend a 1-credit Pinnacle h2h call. All shadow-first via
        # SHADOW_MARKETS.
        global _last_tennis_scan
        tennis: list = []
        if _scan_due(now_ts, _last_tennis_scan, _tennis_refresh_interval()):
            for _tcfg in TENNIS_LEAGUES:
                try:
                    _tour_edges, _ = scan_tennis(_tcfg)
                    tennis.extend(_tour_edges)
                except Exception as _ten_exc:
                    print(f"  {_tcfg['label']} tennis scan error: {_ten_exc}")
            _last_tennis_scan = now_ts

        # Market-freshness watcher — once/day. Free discovery (poll Kalshi's
        # public /series list, diff against everything seen before) plus a
        # tightly-bounded paid watch on anything newly-listed that looks like
        # a game-line market in a sport we already have team-matching infra
        # for. Never produces edges/bets of its own -- Discord-alerts only,
        # for a human to act on. See kalshi_freshness_watcher.py.
        global _last_freshness_scan
        if now_ts - _last_freshness_scan >= FRESHNESS_REFRESH_SECONDS:
            try:
                _fresh_summary = _freshness.discover_and_watch(
                    os.path.join(DATA_DIR, "freshness_watch.json"), send_discord)
                # Approximation: discover_and_watch can make several credit-
                # spending calls internally (up to MAX_ACTIVE_WATCH series),
                # but only the LAST one's cost survives in LAST_ODDS_USAGE.
                # Fine here -- this component is small and bounded (max ~8
                # series x once/day) -- but not the accumulate-per-loop fix
                # applied to props, where undercounting would have hidden a
                # real cost driver.
                _record_component_credit("Freshness Watcher", LAST_ODDS_USAGE.get("last_cost"))
                print(f"  Freshness watcher: {_fresh_summary}")
            except Exception as _fresh_exc:
                print(f"  Freshness watcher error: {_fresh_exc}")
            _last_freshness_scan = now_ts

        # UFC/MMA fight-card watcher — once/day. Checks open Kalshi fight
        # markets against Pinnacle moneyline; the closest signal found in a
        # full cross-sport sweep (2026-08-25) but not yet over the funding
        # bar. Discord-alerts only, same as the freshness watcher -- never
        # produces edges/bets of its own. See kalshi_mma_watcher.py.
        global _last_mma_scan
        if now_ts - _last_mma_scan >= MMA_REFRESH_SECONDS:
            try:
                _mma_summary = _mma.run(
                    os.path.join(DATA_DIR, "mma_watch.json"), send_discord)
                _record_component_credit("MMA Watcher", LAST_ODDS_USAGE.get("last_cost"))
                print(f"  MMA watcher: {_mma_summary}")
            except Exception as _mma_exc:
                print(f"  MMA watcher error: {_mma_exc}")
            _last_mma_scan = now_ts

        all_edges = sorted(mlb + nba + mlb_props + wnba + wnba_props + nba_props + nhl_props + nfl + nfl_props + ncaaf + soccer + tennis, key=lambda x: x["edge"], reverse=True)

        # Deduplicate: keep only best edge per (matchup, mkt_type, side)
        edges = _best_edge_per_game(all_edges)

        # Secondary dedup: normalize matchup name to catch whitespace/case differences
        # across multiple Kalshi event tickers for the same game.
        import re as _re2
        _seen_norm = set()
        _deduped = []
        for _e in edges:
            _norm_key = (
                _re2.sub(r"[^a-z0-9]", "", _e.get("matchup","").lower()),
                _e.get("mkt_type",""),
                _e.get("side",""),
            )
            if _norm_key not in _seen_norm:
                _seen_norm.add(_norm_key)
                _deduped.append(_e)
        edges = _deduped

        # ── Per-edge: compute derived fields + Pinnacle line-movement tracking ─
        for e in edges:
            e["kalshi_pct"] = round(e["kalshi"] * 100, 1)
            e["fair_pct"]   = round(e["fair"]   * 100, 1)
            e["edge_pct"]   = round(e["edge"]   * 100, 1)

            # ── Pinnacle probability for this edge's side ──────────────────
            bd = e.get("books_detail", {})
            pin_raw = bd.get("pinnacle")   # no-vig prob for YES side

            if pin_raw is not None:
                # Convert to the probability for the side we're betting
                pin_side_pct = round(
                    (pin_raw if e["side"] == "YES" else 1.0 - pin_raw) * 100, 1
                )
                e["pin_prob_pct"]      = round(pin_raw * 100, 1)
                e["pin_side_pct"]      = pin_side_pct   # pin prob aligned to our bet side
                e["projected_clv_pct"] = round(pin_side_pct - e["kalshi_pct"], 1)
            else:
                pin_side_pct           = None
                e["pin_prob_pct"]      = None
                e["pin_side_pct"]      = None
                e["projected_clv_pct"] = None

            # ── Pinnacle line-movement tracking (primary invalidation gate) ─
            ek = _edge_key(e)
            with _edge_history_lock:
                hist = _edge_price_history.get(ek)

                if hist is None:
                    # First time we see this edge — record Pinnacle baseline
                    _edge_price_history[ek] = {
                        "first_kalshi_pct": e["kalshi_pct"],
                        "first_pin_pct":    pin_side_pct,   # may be None if PIN unavailable
                        "first_ts":         now_ts,
                    }
                    hist = _edge_price_history[ek]

                hist["last_kalshi_pct"] = e["kalshi_pct"]
                hist["last_pin_pct"]    = pin_side_pct
                hist["last_ts"]         = now_ts

                age_sec = now_ts - hist["first_ts"]
                e["age_min"] = round(age_sec / 60, 1)

                # ── Kalshi drift (secondary signal) ────────────────────────
                kalshi_drift = e["kalshi_pct"] - hist["first_kalshi_pct"]
                if e["side"] == "NO":
                    kalshi_drift = -kalshi_drift   # rising YES = bad for NO
                e["drift_pct"] = round(kalshi_drift, 1)
                e["stale"]     = kalshi_drift >= 5.0   # kept for UI display

                # ── Pinnacle line shift (primary invalidation) ─────────────
                # Compare current Pinnacle prob to the baseline recorded at
                # first detection.  A shift ≥ PIN_SHIFT_THRESHOLD pp means
                # the sharp market has moved against the edge; discard it.
                first_pin = hist.get("first_pin_pct")
                if pin_side_pct is not None and first_pin is not None:
                    pin_shift = pin_side_pct - first_pin  # + = line moved our way
                    e["pin_shift_pct"] = round(pin_shift, 1)
                    # Invalidated when Pinnacle moved AWAY from our bet by ≥ threshold
                    e["pin_invalidated"] = (pin_shift <= -PIN_SHIFT_THRESHOLD)
                    if e["pin_invalidated"]:
                        e["invalidation_reason"] = (
                            f"Pinnacle shifted {abs(pin_shift):.1f}pp against "
                            f"our {e['side']} — line moved from "
                            f"{first_pin:.1f}% → {pin_side_pct:.1f}%"
                        )
                else:
                    # No Pinnacle data — can't confirm the edge; mark invalid
                    e["pin_shift_pct"]    = None
                    e["pin_invalidated"]  = (pin_side_pct is None)
                    e["invalidation_reason"] = (
                        "No Pinnacle line available — cannot confirm edge"
                        if pin_side_pct is None else ""
                    )

        # ── Invalidation filter (Pinnacle-led) ────────────────────────────────
        # Remove edges where Pinnacle has shifted against us OR is unavailable.
        # We keep stale-Kalshi edges visible (shown in UI with a warning) but
        # hard-drop Pinnacle-invalidated ones — they are not real edges.
        valid_edges = [e for e in edges if not e.get("pin_invalidated")]
        invalidated = [e for e in edges if e.get("pin_invalidated")]
        if invalidated:
            print(f"  Invalidated {len(invalidated)} edge(s) by Pinnacle line shift: "
                  + ", ".join(e["title"] for e in invalidated))
        edges = valid_edges

        # ── Recency-premium sort ──────────────────────────────────────────────
        # Fresh edges (< 5 min) get a 20% boost so they bubble above older
        # equal-confidence edges.  Confidence × adjusted EV is the base score.
        def _sort_score(e):
            fresh_mult = 1.2 if e["age_min"] < 5 else 1.0
            return fresh_mult * e.get("confidence", 0.5) * e["edge_pct"]
        edges.sort(key=_sort_score, reverse=True)

        now_iso = datetime.now(timezone.utc).isoformat()
        snapshot = {
            "ts":         now_iso,
            "edge_count": len(edges),
            "top_edge":   round(edges[0]["edge_pct"], 1) if edges else 0,
            "edges": [
                {"matchup": e["matchup"], "title": e["title"],
                 "side": e["side"], "edge_pct": e["edge_pct"],
                 "mkt_type": e["mkt_type"]}
                for e in edges
            ],
        }
        _history.append(snapshot)
        _save_history(_history)

        with _lock:
            _state["edges"]           = edges
            if edges:
                _state["edges_cache"] = edges   # persist last non-empty result for quiet windows
            _state["last_scan"]       = now_iso
            _state["scanning"]        = False
            _state["last_scan_stats"] = mlb_stats   # diagnostic counters for /api/scan
            try:
                _state["odds_credits"] = _update_credit_tracker()
            except Exception as _cred_exc:
                print(f"  credit tracker error: {_cred_exc}")
            try:
                _state["credit_by_component"] = _get_component_credit_report(30)
            except Exception as _comp_cred_exc:
                print(f"  component credit report error: {_comp_cred_exc}")

            # ── Build full market snapshot: game lines + props, all sports ─────
            # MLB Totals scans every 30s, so mlb_snapshot is always fresh — merged
            # straight in. Everything else (MLB props, NFL game lines, NFL
            # props, NCAAF game lines) runs on its own slower cadence and is
            # []/{} most cycles, so each fresh result is MERGED (not replacing
            # the whole dict) into _last_market_snapshot — a single miss on
            # one ticker doesn't erase every other market's last-known-good
            # comparison (see its declaration for the Colby Parkinson case
            # that prompted this).
            global _last_market_snapshot
            if _fresh_prop_snap:
                _last_market_snapshot.update(_stamp_snapshot(_fresh_prop_snap))
            if _nfl_snapshot:
                _last_market_snapshot.update(_stamp_snapshot(_nfl_snapshot))
            if _fresh_nfl_prop_snap:
                _last_market_snapshot.update(_stamp_snapshot(_fresh_nfl_prop_snap))
            if _fresh_nba_prop_snap:
                _last_market_snapshot.update(_stamp_snapshot(_fresh_nba_prop_snap))
            if _fresh_nhl_prop_snap:
                _last_market_snapshot.update(_stamp_snapshot(_fresh_nhl_prop_snap))
            if _ncaaf_snapshot:
                _last_market_snapshot.update(_stamp_snapshot(_ncaaf_snapshot))

            _state["market_snapshot"] = {**_last_market_snapshot, **_stamp_snapshot(mlb_snapshot)}

        # Per-scan best-edge history -- THIS cycle's fresh results only (see
        # _log_best_edges); each component is throttled to one record per 10 min.
        for _be_label, _be_snap in (
            ("MLB Totals",       mlb_snapshot),
            ("MLB Props",        _fresh_prop_snap),
            ("NFL Game Lines",   _nfl_snapshot),
            ("NFL Props",        _fresh_nfl_prop_snap),
            ("NBA Props",        _fresh_nba_prop_snap),
            ("NCAAF Game Lines", _ncaaf_snapshot),
        ):
            _log_best_edges(_be_label, _be_snap)

        # Pinnacle closing line for open NBA-prop bets (free: reuses this scan's snapshot).
        try:
            _record_nba_prop_pin_close(_fresh_nba_prop_snap)
        except Exception as _pc_exc:
            print(f"  NBA prop pin-close capture error: {_pc_exc}")

        # Log new bets and capture what was just added for the alert
        newly_logged = _add_new_bets(edges)

        # ── Zero-edge drought check ───────────────────────────────────────────
        pass  # zero-edge health check removed — scanner stability confirmed

    except Exception as exc:
        newly_logged = []
        with _lock:
            _state["error"]    = str(exc)
            _state["scanning"] = False

        # ── Kalshi auth failure detection ─────────────────────────────────────
        global _kalshi_auth_failed, _kalshi_auth_alerted
        exc_str = str(exc)
        is_auth_error = ("401" in exc_str or "403" in exc_str or
                         "Unauthorized" in exc_str or "Forbidden" in exc_str)
        if is_auth_error:
            _kalshi_auth_failed = True
            if not _kalshi_auth_alerted:
                _kalshi_auth_alerted = True
                status = 401 if "401" in exc_str else 403
                _send_auth_failed_alert(status)
        else:
            # Non-auth error — clear auth flags so a real auth failure later still fires
            _kalshi_auth_failed   = False
            _kalshi_auth_alerted  = False

    # ── Alert only on bets that were just logged this cycle ──────────────────
    # Notification and paper portfolio are now always in sync.
    _alert_top10(newly_logged)

    # ── Order-book forward-capture (2026-09-28, see ORDERBOOK_LATENCY_CAPTURE_SECONDS) ──
    # After alerts so this best-effort network work never delays a real-time ping.
    try:
        _capture_orderbook_for_new_bets(newly_logged)
    except Exception as _obe:
        print(f"  Order-book capture error: {_obe}")

    # ── Odds staleness check (runs every scan cycle, outside the try block) ──
    global _odds_stale_alerted
    in_game_hours_now = 10 <= _et_hour() <= 20
    with _odds_cache_lock:
        odds_age_min = (time.time() - _last_odds_refresh) / 60 if _last_odds_refresh else None
    if odds_age_min is not None and in_game_hours_now:
        if odds_age_min >= _ODDS_STALE_MINUTES and not _odds_stale_alerted:
            _odds_stale_alerted = True
            _send_odds_stale_alert(odds_age_min)
        elif odds_age_min < _ODDS_STALE_MINUTES:
            _odds_stale_alerted = False   # reset when odds refresh resumes

    # ── Prune _edge_price_history to prevent memory growth ───────────────────
    # Keep only entries seen in the last 48 hours
    _EDGE_HISTORY_TTL = 48 * 3600
    now_ts = time.time()
    with _edge_history_lock:
        stale_keys = [k for k, v in _edge_price_history.items()
                      if now_ts - v.get("last_ts", now_ts) > _EDGE_HISTORY_TTL]
        for k in stale_keys:
            del _edge_price_history[k]
    if stale_keys:
        print(f"  Pruned {len(stale_keys)} stale edge price history entries")

    # Persist Pinnacle prices so they survive restarts
    _save_pin_prices()


def _background_loop():
    while True:
        try:
            _run_scan()
        except Exception as exc:
            print(f"  Scan loop error: {exc}")
            traceback.print_exc()
        time.sleep(REFRESH_SECONDS)



RESOLUTION_POLL_SECONDS  = 5 * 60   # check for settled games every 5 minutes
CLV_CAPTURE_SECONDS      = 60       # refresh closing prices for open bets every 60 sec
PRE_CLOSE_WINDOW_MINUTES = 45       # outer window: start capturing Pinnacle within 45 min of gametime
PRE_CLOSE_FINAL_MINUTES  = 10       # inner window: re-capture within 10 min for the true closing line

# Two-stage pre-close capture:
#   Stage 1 (early)  — fires when 10 < mins_to_start ≤ 45. Gets a baseline.
#   Stage 2 (final)  — fires when mins_to_start ≤ 10. Overwrites with the
#                       truest available closing line, closest to first pitch.
# Tracking sets are session-only; Railway restarts reset them (acceptable —
# the CLV loop will pick up last_pin_pct from edge history as a fallback).
_pre_close_early_done: set = set()    # bet IDs that completed stage-1 capture
_pre_close_final_done: set = set()    # bet IDs that completed stage-2 (final) capture
_odds_refresh_lock = threading.Lock()  # prevents concurrent Pinnacle fetches across threads


def _norm_matchup(s: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _lookup_pin_prob_for_bet(bet: dict, game_idx: dict) -> Optional[float]:
    """
    Extract Pinnacle's current no-vig probability for a bet's side from a game index.
    Returns the probability as a percentage (e.g. 47.8), or None if not found.

    Line-matching priority for totals (prevents stale-line CLV mismatch):
      1. pin_line_at_flag — the exact Pinnacle line active when the edge was detected.
         If Pinnacle still posts odds for that specific hook (e.g. 7.5 even after the
         main line moved to 8.5), we use those odds so CLV measures the same threshold
         we entered at.  This is the fix for the "line moved from 7.5→8.5" audit finding.
      2. Kalshi-threshold-derived line — parse ticker suffix (e.g. -8 → 8.0, implies
         Pinnacle 7.5) as a secondary target when pin_line_at_flag is absent (bets
         flagged before today's deploy won't have it stored).
      3. Pinnacle main line — current posted line regardless of what we entered at.
         Only used when neither #1 nor #2 finds a match in pin_lines.
      4. Consensus probability — last resort when Pinnacle per_book is absent.

    Logs a warning when the entry line is no longer in Pinnacle's alternate array
    so we can audit cases where the closing reference had to fall back.
    """
    if not game_idx:
        return None

    import re as _re2

    mkt_type = bet.get("mkt_type", "total")
    side     = bet.get("side", "YES")
    matchup  = bet.get("matchup", "")
    ticker   = bet.get("ticker", "")

    # Match game by normalised away+home team names
    game_info = None
    norm_matchup = _norm_matchup(matchup)
    for info in game_idx.values():
        away = _norm_matchup(info.get("away", ""))
        home = _norm_matchup(info.get("home", ""))
        if away and home and away in norm_matchup and home in norm_matchup:
            game_info = info
            break
    if game_info is None:
        return None

    if mkt_type in ("total", ""):
        total_info = game_info.get("total", {})
        if not total_info:
            return None

        pin_lines = total_info.get("pin_lines", {})  # {float_pt: {over_prob, under_prob}}

        def _prob_from_pin_lines(target_line: float) -> Optional[float]:
            """Look up over/under prob for target_line in pin_lines (tolerance ±0.26)."""
            for pt, probs in pin_lines.items():
                if abs(float(pt) - target_line) <= 0.26:
                    prob = probs.get("over_prob") if side == "YES" else probs.get("under_prob")
                    if prob is not None:
                        return round(prob * 100, 1)
            return None

        # ── Priority 1: pin_line_at_flag (exact entry-time Pinnacle line) ──────
        # This is the critical fix — ensures CLV is always measured at the hook
        # we actually entered, even if Pinnacle's main line has since moved.
        pin_line_at_flag = bet.get("pin_line_at_flag")
        if pin_line_at_flag is not None and pin_lines:
            result = _prob_from_pin_lines(float(pin_line_at_flag))
            if result is not None:
                return result
            # Entry line no longer in Pinnacle's alternate array — log and fall through
            print(f"  CLV lookup: entry line {pin_line_at_flag} not in PIN alternates "
                  f"for {matchup} ({side}) — falling back to Kalshi-threshold method. "
                  f"Available PIN lines: {sorted(pin_lines.keys())}")

        # ── Priority 2: Kalshi-threshold-derived Pinnacle line ─────────────────
        # Parse ticker suffix (e.g. KXMLBTOTAL-...-8 → threshold=8.0).
        # Kalshi floor N maps to Pinnacle line N-0.5 (both require >N-0.5 runs).
        # Try both the direct value and the N-0.5 convention.
        threshold = None
        m = _re2.search(r"-(\d+(?:\.\d+)?)$", ticker)
        if m:
            threshold = float(m.group(1))

        if threshold is not None and pin_lines:
            # Try Kalshi-floor convention (N → Pinnacle N-0.5) first, then direct
            for target in (threshold - 0.5, threshold):
                result = _prob_from_pin_lines(target)
                if result is not None:
                    return result

        # ── Priority 3: Pinnacle per_book main line ────────────────────────────
        # Current posted main line — may differ from entry line if market moved.
        # Only reached when neither entry line nor Kalshi threshold found in alternates.
        per_book = total_info.get("per_book", {})
        pin_book = per_book.get("pinnacle", {})
        if pin_book:
            prob = pin_book.get("over_prob") if side == "YES" else pin_book.get("under_prob")
            if prob is not None:
                if pin_line_at_flag is not None:
                    main_pt = pin_book.get("over_point", "?")
                    print(f"  CLV lookup: using PIN main line {main_pt} (entry was "
                          f"{pin_line_at_flag}) for {matchup} {side} — line moved, "
                          f"CLV will be approximate")
                return round(prob * 100, 1)

        # ── Priority 4: Consensus (last resort) ────────────────────────────────
        prob = total_info.get("over_prob") if side == "YES" else total_info.get("under_prob")
        return round(prob * 100, 1) if prob is not None else None

    return None   # spread/moneyline pre-close not yet implemented


def _sport_for_ticker(ticker: str) -> str:
    """Map a Kalshi ticker prefix to its Odds API sport key."""
    t = ticker.upper()
    if t.startswith("KXWNBA"):
        return "basketball_wnba"
    if t.startswith("KXNBA"):
        return "basketball_nba"
    if t.startswith("KXNCAAF"):
        return "americanfootball_ncaaf"
    # Check NFL after NCAAF -- "KXNCAAF..." doesn't start with "KXNFL" so
    # there's no real prefix collision, but keep the more specific college
    # check first on general principle. Found live 2026-09-21: this function
    # had no NFL branch at all and silently mistagged every NFL bet as
    # "baseball_mlb", which would have made _maybe_fetch_pre_close_pinnacle
    # fetch the wrong sport's odds entirely for any NFL bet that reached it.
    if t.startswith("KXNFL"):
        return "americanfootball_nfl"
    if t.startswith("KXNHL"):
        return "icehockey_nhl"
    return "baseball_mlb"


def _maybe_fetch_pre_close_pinnacle():
    """
    If any open bet is within PRE_CLOSE_WINDOW_MINUTES of gametime and hasn't had
    a pre-close Pinnacle fetch this session, fetch fresh Pinnacle odds for that sport
    and update closing_pin_pct + _edge_price_history before CLV is frozen.

    Costs 1 Odds API credit per sport needed (max 2). Thread-safe — skips if the
    regular odds loop is already fetching (data will be fresh enough).
    """
    global _pre_close_early_done, _pre_close_final_done, _cached_mlb_index, _cached_nba_index, _cached_wnba_index

    now_utc = datetime.now(timezone.utc)
    with _bets_lock:
        open_bets = [b for b in _bets if b["status"] == "open" and not b.get("clv_frozen")]

    if not open_bets:
        return

    # Identify which bets need a pre-close fetch and which sports are needed.
    # Two-stage: early capture (10–45 min out) then final capture (≤10 min out).
    # A bet gets a second fetch when it crosses into the final window, overwriting
    # the early snapshot with the truest available closing line.
    bets_to_refresh: List[dict] = []
    sports_needed:   set        = set()

    for bet in open_bets:
        game_start = _parse_ticker_start_time(bet.get("ticker", ""))
        if game_start is None:
            gt = bet.get("game_time")
            if gt:
                try:
                    game_start = datetime.fromisoformat(gt.replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    pass
        if game_start is None:
            continue

        mins_to_start = (game_start - now_utc).total_seconds() / 60

        # Outside capture window entirely — skip
        if mins_to_start > PRE_CLOSE_WINDOW_MINUTES or mins_to_start < -5.0:
            continue

        in_final_window = mins_to_start <= PRE_CLOSE_FINAL_MINUTES
        bid = bet["id"]

        if in_final_window:
            # Stage 2: final capture — skip only if already done the final fetch
            if bid in _pre_close_final_done:
                continue
        else:
            # Stage 1: early capture — skip if either stage already done
            if bid in _pre_close_early_done or bid in _pre_close_final_done:
                continue

        ticker = bet.get("ticker", "").upper()
        sport  = _sport_for_ticker(ticker)
        sports_needed.add(sport)
        bets_to_refresh.append(bet)

    if not bets_to_refresh:
        return

    # Non-blocking — if odds loop holds the lock, our cache is already fresh
    if not _odds_refresh_lock.acquire(blocking=False):
        print("  Pre-close: odds lock held, skipping (regular refresh in progress)")
        return

    # Odds API params per sport for the pre-close fetch (mirrors the regular
    # per-sport refresh loops' filter ranges).
    _PRE_CLOSE_FETCH_PARAMS = {
        "baseball_mlb":    dict(total_range=(5.0, 14.0),    spread_limit=3.0),
        "basketball_wnba": dict(total_range=(130.0, 190.0), spread_limit=25.0),
        # NFL added 2026-09-21: NFL/NCAAF had NO pre-close entry at all, so
        # closing_pin_pct (the cross-market diagnostic field) was frozen at
        # whatever Pinnacle price the last routine 30min/2h scan happened to
        # still have cached before a game dropped off the scan list. Closes
        # that gap for NFL "total"/game-line bets the same way MLB/WNBA
        # already get it.
        # NOTE: this does NOT touch NFL props' real CLV number. _true_clv()
        # (kalshi_ev_ui.py _true_clv, ~line 3372) -- the metric that actually
        # drives every CLV figure shown anywhere -- is pure Kalshi
        # entry-vs-close and never reads closing_pin_pct. Checked live
        # 2026-09-21: NFL's observed -0.87c avg true CLV (9 of 15 bets
        # negative) does NOT clear the game-clustered significance bar this
        # codebase already uses elsewhere (t=-0.98, ~16% confidence real,
        # 95% CI [-2.8, +0.93] straddles zero) -- looks like noise at n=15/12
        # games, not a real structural problem, so no prop-specific pre-close
        # mechanism was built to "fix" it. Revisit if the sample grows and
        # the significance test actually flags something.
        # Same total_range/spread_limit as the regular NFL game-line fetch.
        # NCAAF stays excluded -- scanning paused 2026-09-21 (user call), and
        # this mechanism only serves bets still open when it runs.
        "americanfootball_nfl": dict(total_range=(25.0, 65.0), spread_limit=25.0,
                                      include_h2h=True, include_spreads=True),
        # basketball_nba intentionally excluded — NBA faded permanently for
        # credit conservation (2026-05-26); no pre-close fetch for it.
    }

    try:
        fresh_indices: dict = {}
        for sport in sports_needed:
            params = _PRE_CLOSE_FETCH_PARAMS.get(sport)
            if params is None:
                continue   # NBA removed, or unrecognized sport
            try:
                print(f"  Pre-close Pinnacle fetch: {sport} (closing line capture)")
                idx, _ = fetch_odds_index(sport, **params)
                _record_component_credit(f"Pre-Close ({sport})", LAST_ODDS_USAGE.get("last_cost"))
                if idx is not None:
                    fresh_indices[sport] = idx
                    with _odds_cache_lock:
                        if sport == "baseball_mlb":
                            _cached_mlb_index = idx
                        elif sport == "basketball_wnba":
                            _cached_wnba_index = idx
            except Exception as exc:
                print(f"  Pre-close fetch error ({sport}): {exc}")
                # On credit exhaustion, fall through — use last_pin_pct from history

        # For each bet, look up Pinnacle close and write it
        bets_updated = 0
        for bet in bets_to_refresh:
            ticker  = bet.get("ticker", "").upper()
            sport   = _sport_for_ticker(ticker)
            game_idx = fresh_indices.get(sport)

            # _lookup_pin_prob_for_bet only implements the "total" market lookup —
            # it unconditionally returns None for props/spread/moneyline. The bug
            # (see Makani WNBA prop CLV correction below): the old code treated
            # that None the SAME as "Pinnacle briefly unavailable" and fell back to
            # last_pin_pct (which, for an unsupported market type, is just the
            # FLAG-TIME snapshot, since no real close was ever fetched) — then
            # labeled it clv_source="pin" as if it were a confirmed close. That
            # silently produced clv == entry_discount (closing_pin_pct frozen
            # exactly at pin_prob_at_flag, pin_drift==0.0) and blocked the correct
            # Kalshi-drift CLV fallback at settlement. Only allow the
            # last-known-value fallback for market types the lookup genuinely
            # supports; everything else is left alone here so the real,
            # correctly-updating closing_yes_pct drives clv_source="kalshi" at
            # settlement instead.
            _pin_close_supported = bet.get("mkt_type", "total") in ("total", "")

            pin_prob = _lookup_pin_prob_for_bet(bet, game_idx) if game_idx else None

            if pin_prob is None and _pin_close_supported:
                # Pinnacle suspended this market or game not found — use last known
                ek = _edge_key(bet)
                with _edge_history_lock:
                    hist = _edge_price_history.get(ek, {})
                    pin_prob = hist.get("last_pin_pct")
                if pin_prob is not None:
                    print(f"  Pre-close: {bet.get('matchup','')} — Pinnacle unavailable, using last known {pin_prob}%")

            got_close = pin_prob is not None and _pin_close_supported

            if got_close:
                # Update edge history with fresh/fallback Pinnacle close
                ek = _edge_key(bet)
                with _edge_history_lock:
                    hist = _edge_price_history.setdefault(ek, {})
                    hist["last_pin_pct"]      = pin_prob
                    hist["pre_close_pin_pct"] = pin_prob   # debug audit trail

                # Write closing_pin_pct and CLV to bet record
                with _bets_lock:
                    for b in _bets:
                        if b["id"] == bet["id"]:
                            entry_k = b.get("kalshi_price", 0) * 100
                            b["closing_pin_pct"] = pin_prob
                            b["clv_source"]      = "pin"
                            if entry_k:
                                _clv = round(pin_prob - entry_k, 1)
                                b["clv"]     = _clv
                                b["clv_pct"] = _clv_pct(_clv, entry_k)
                            break

            # Mark which stage completed so the two-stage logic advances correctly —
            # unconditional (even when we skipped writing) so unsupported market
            # types don't get re-selected into bets_to_refresh (and re-trigger a
            # full odds fetch) every single cycle for the rest of the window.
            game_start_chk = _parse_ticker_start_time(bet.get("ticker", ""))
            if game_start_chk is None:
                gt = bet.get("game_time")
                if gt:
                    try:
                        game_start_chk = datetime.fromisoformat(gt.replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        pass
            mins_chk = (game_start_chk - now_utc).total_seconds() / 60 if game_start_chk else 999
            if mins_chk <= PRE_CLOSE_FINAL_MINUTES:
                _pre_close_final_done.add(bet["id"])
                stage_label = "FINAL"
            else:
                _pre_close_early_done.add(bet["id"])
                stage_label = "EARLY"

            if got_close:
                bets_updated += 1
                print(f"  Pre-close CLV [{stage_label}] {bet.get('matchup','')} | "
                      f"{bet.get('side','')} | PIN close={pin_prob}% | {mins_chk:.0f} min to game")
            elif not _pin_close_supported:
                print(f"  Pre-close CLV [{stage_label}] {bet.get('matchup','')} — "
                      f"mkt_type={bet.get('mkt_type')!r} not supported by pin-close lookup, "
                      f"skipped (no fabricated 'pin' close written)")

        if bets_updated:
            with _bets_lock:
                _save_bets(_bets)

    finally:
        _odds_refresh_lock.release()


def _capture_clv_prices():
    """
    Continuously refresh the 'closing' Kalshi price for every open bet.

    We call the Kalshi API for each open bet and overwrite `closing_yes_pct`
    with the current mid-price.  The last write before the market resolves
    becomes the true closing line — which is what CLV measures.

    Strategy:
      • While market status == "open" (pre-game): always update.  This is
        the true closing line — the last pre-game price.
      • Once status changes (game started / market closed): STOP updating.
        The last captured pre-game price is the closing line.  In-game prices
        reflect live game state and would produce wildly wrong CLV.
      • If a bet was flagged close to game time and we never captured a
        pre-game price, the initial closing_yes_pct (set to entry price at
        flag time) remains, giving CLV = 0 (neutral, not misleading).
    """
    # First: grab fresh Pinnacle close for any bet within 20 min of gametime
    try:
        _maybe_fetch_pre_close_pinnacle()
    except Exception as _pce:
        print(f"  Pre-close fetch error: {_pce}")

    with _bets_lock:
        open_bets = [b for b in _bets if b["status"] == "open"]

    if not open_bets:
        return

    updated = 0
    for bet in open_bets:
        # Skip bets where game has already started — CLV is frozen
        if bet.get("clv_frozen"):
            continue
        try:
            time.sleep(0.15)          # gentle rate-limit (~6–7 calls/sec max)
            data = kalshi_get(f"/markets/{bet['ticker']}")
            mkt  = data.get("market", {})

            # Skip already-resolved markets
            if mkt.get("result"):
                continue

            status = mkt.get("status", "")
            if status not in ("active", "open"):
                continue

            # Freeze CLV at game start time — do NOT update with in-game prices.
            # Kalshi keeps markets "active" during the game, so status alone can't
            # tell us if the game has started. Parse the start time from the ticker;
            # fall back to close_time - 4.0h for NBA, 3.5h for MLB.
            game_start = _parse_ticker_start_time(bet["ticker"])
            if game_start is None:
                # Use game_time stored on the bet if available
                gt = bet.get("game_time")
                if gt:
                    try:
                        game_start = datetime.fromisoformat(gt.replace("Z", "+00:00"))
                    except (ValueError, AttributeError):
                        pass
            # No trustworthy game-start anchor: ticker has no embedded time AND
            # game_time is missing. This is the WNBA/NBA-prop failure mode (see
            # the Makani one-time fix at load) — commence_time occasionally never
            # reaches the edge, so game_time is None. The close_time − Nh
            # heuristic below has twice put game-start too late for these,
            # letting closing_yes_pct creep to a live in-game value and
            # fabricating CLV. Basketball markets stay "active" through the game,
            # so without an anchor we CANNOT distinguish pre-game from in-game —
            # freeze at entry (CLV stays 0, neutral) rather than trust the clock.
            if game_start is None and bet.get("game_time") is None \
                    and ("NBA" in bet["ticker"].upper()      # matches KXNBA* and KXWNBA*
                         or "NHL" in bet["ticker"].upper()):   # NHL tickers omit the time too
                with _bets_lock:
                    for b in _bets:
                        if b["id"] == bet["id"] and not b.get("clv_frozen"):
                            b["clv_frozen"] = True
                            print(f"  CLV capture: no game-start anchor for {bet['ticker']} "
                                  f"(game_time=None, ticker has no time) — froze at entry, "
                                  f"CLV neutral (avoids in-game contamination)")
                            break
                continue
            if game_start is None:
                close_str = mkt.get("close_time") or mkt.get("expected_expiration_time")
                if close_str:
                    try:
                        from datetime import timedelta as _tdc
                        close_dt = datetime.fromisoformat(close_str.replace("Z", "+00:00"))
                        is_bball   = "NBA" in bet["ticker"].upper()   # matches KXNBA* and KXWNBA*
                        game_start = close_dt - _tdc(hours=4.0 if is_bball else 3.5)
                    except (ValueError, AttributeError):
                        pass
            if game_start and datetime.now(timezone.utc) >= game_start:
                # Game has started — closing price is already frozen from last update.
                # Mark clv_frozen so we stop calling the API for this bet.
                with _bets_lock:
                    for b in _bets:
                        if b["id"] == bet["id"] and not b.get("clv_frozen"):
                            b["clv_frozen"] = True
                            break
                continue

            # API returns prices as dollar decimals in yes_bid_dollars/yes_ask_dollars
            # (e.g. 0.33 = 33¢).  Multiply by 100 to get percentage points.
            # Fallback to yes_bid/yes_ask integer fields (0–100 scale) if dollar
            # fields are missing — same fallback logic as kalshi_prices() in scanner.
            bid_c = float(mkt.get("yes_bid_dollars") or 0) * 100
            ask_c = float(mkt.get("yes_ask_dollars") or 0) * 100
            if bid_c <= 0 or ask_c <= 0:
                bid_c = float(mkt.get("yes_bid") or 0)
                ask_c = float(mkt.get("yes_ask") or 0)
            if bid_c <= 0 or ask_c <= 0:
                continue

            # Use the side-appropriate transactable price, not the mid.
            # Entry was captured as: YES bets → YES ask, NO bets → YES bid.
            # Comparing to the mid would introduce a structural negative bias
            # equal to ~half the spread (typically 2–4 pp) on every bet.
            side = bet.get("side", "YES")
            yes_close_pct = round(ask_c if side == "YES" else bid_c, 1)

            # Safety guard: reject prices that have collapsed to in-game extremes.
            # Pre-game markets rarely close below 8¢ or above 92¢ — anything
            # beyond those bounds is almost certainly a live in-game price
            # reflecting a near-decided outcome, not a true closing line.
            # This is a backstop for the game_start guard above.
            if yes_close_pct >= 92.0 or yes_close_pct <= 8.0:
                continue

            # Second backstop, added 2026-07-17: reject implausibly large
            # single-cycle jumps, not just absolute extremes. Two real WNBA
            # bets (Mystics@Tempo 55->12, Sparks@Atlanta 55->90) both landed
            # JUST inside the 8-92 bound above while still swinging 35-43pp in
            # one capture — a jump that size between ~2-min polls is almost
            # certainly a live score-driven move, not genuine pre-game drift,
            # even when the absolute level isn't extreme. This guard is
            # independent of (and redundant with) the game_time/commence_time
            # root-cause fix — it's a safety net for any future case where
            # game_start still can't be resolved reliably.
            _prev_close = bet.get("closing_yes_pct")
            if _prev_close is not None and abs(yes_close_pct - _prev_close) > 20.0:
                print(f"  CLV capture: rejected implausible jump for {bet['ticker']} "
                      f"({_prev_close}->{yes_close_pct}, {abs(yes_close_pct-_prev_close):.1f}pp in one cycle) "
                      f"— likely in-game, not a closing-line move")
                continue

            # True CLV: compare entry Kalshi price to the last known Pinnacle
            # probability for this bet's side.  `last_pin_pct` is already
            # side-aligned (YES prob for YES bets, NO prob for NO bets) and is
            # updated every scan cycle (~2 min during game hours).
            # Formula: closing_pin_pct − entry_kalshi_pct
            #   • Positive = Pinnacle valued the side MORE than you paid → +EV ✓
            #   • Negative = Pinnacle valued the side LESS than you paid → −EV
            # Falls back to Kalshi drift when Pinnacle data is unavailable.
            ek = _edge_key(bet)
            with _edge_history_lock:
                pin_hist    = _edge_price_history.get(ek, {})
                closing_pin = pin_hist.get("last_pin_pct")   # side-specific Pinnacle %

            with _bets_lock:
                for b in _bets:
                    if b["id"] == bet["id"]:
                        b["closing_yes_pct"] = yes_close_pct
                        b["closing_ts"]      = datetime.now(timezone.utc).isoformat()   # live-price age for the tracker
                        b["closing_pin_pct"] = closing_pin   # persist for resolution time

                        entry_k = b.get("kalshi_price", 0) * 100   # effective bet-side entry price
                        if closing_pin is not None and entry_k:
                            # Primary: true CLV vs Pinnacle closing line.
                            _clv = round(closing_pin - entry_k, 1)
                            b["clv"]        = _clv
                            b["clv_pct"]    = _clv_pct(_clv, entry_k)
                            b["clv_source"] = "pin"
                        else:
                            # Fallback: Kalshi drift using matched ask/bid prices
                            entry_yes = b.get("kalshi_yes_at_flag")
                            if entry_yes is not None:
                                _clv = round(
                                    yes_close_pct - entry_yes if side == "YES"
                                    else entry_yes - yes_close_pct,
                                    1,
                                )
                                b["clv"]        = _clv
                                b["clv_pct"]    = _clv_pct(_clv, entry_yes)
                                b["clv_source"] = "kalshi"
                            else:
                                b["clv_source"] = "none"
                        break
            updated += 1
        except Exception as exc:
            print(f"  CLV capture error ({bet['ticker']}): {exc}")

    if updated:
        with _bets_lock:
            _save_bets(_bets)
        print(f"  CLV capture: updated {updated} open bet(s)")


def _background_clv_capture_loop():
    """Refresh live Kalshi prices for open bets every CLV_CAPTURE_SECONDS."""
    # Let the main scan run first so open bets exist before we start polling
    time.sleep(30)
    while True:
        try:
            _capture_clv_prices()
        except Exception as exc:
            print(f"  CLV capture loop error: {exc}")
        time.sleep(CLV_CAPTURE_SECONDS)


# ── Mid-to-mid CLV restatement / capture (2026-11-01) ────────────────────────
# Fills entry_mid_pct / close_mid_pct on every bet from Kalshi 1-minute candles
# (see kalshi_clv_mid.py for why). One code path for history AND new bets: a bet
# is picked up ~20 min after its game starts. The old fields (closing_yes_pct,
# clv, ...) are left untouched -- this only ADDS fields, so the audit trail of
# what was previously reported stays intact.
CLV_MID_FINAL        = ("ok", "no_tight_close", "in_play_entry")   # answers that won't change
CLV_MID_MIN_AGE_S    = 20 * 60    # wait this long after game start before closing out a bet
CLV_MID_MAX_ATTEMPTS = 5          # no_data / no_entry_quote / error retry this many times
CLV_MID_BATCH        = 80         # bets per pass; more than this -> run again in 30s


def _clv_mid_game_start(b: dict) -> Optional[datetime]:
    """Same anchor order the live CLV capture uses: ticker time, then stored game_time."""
    gs = _parse_ticker_start_time(b.get("ticker", ""))
    if gs is None and b.get("game_time"):
        try:
            gs = datetime.fromisoformat(b["game_time"].replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            gs = None
    if gs is not None and gs.tzinfo is None:
        gs = gs.replace(tzinfo=timezone.utc)
    return gs


def _backfill_clv_mid(limit: int = CLV_MID_BATCH) -> int:
    """One pass: compute entry/close midpoints for bets that don't have a final
    answer yet. Returns how many bets were processed."""
    now = datetime.now(timezone.utc)
    todo = []
    with _bets_lock:
        for b in _bets:
            if b.get("clv_mid_status") in CLV_MID_FINAL or b.get("clv_mid_attempts", 0) >= CLV_MID_MAX_ATTEMPTS:
                continue
            gs = _clv_mid_game_start(b)
            if gs is None or (now - gs).total_seconds() < CLV_MID_MIN_AGE_S:
                continue
            try:
                fl = datetime.fromisoformat(b["flagged_at"])
            except (KeyError, ValueError):
                continue
            if fl.tzinfo is None:
                fl = fl.replace(tzinfo=timezone.utc)
            todo.append((b["id"], b["ticker"], fl.timestamp(), gs.timestamp()))
            if len(todo) >= limit:
                break
    if not todo:
        return 0
    done = 0
    counts: dict = {}
    for bet_id, ticker, flag_ts, game_ts in todo:
        if flag_ts >= game_ts:
            res = {"status": "in_play_entry"}      # flagged after start: no pre-game entry quote exists
        else:
            try:
                res = _restate_bet_mid(kalshi_get, ticker, flag_ts, game_ts)
            except Exception as exc:
                res = {"status": "error"}
                print(f"  CLV-mid: {ticker} error: {exc}")
            time.sleep(0.3)                        # gentle rate-limit (1-2 calls per bet)
        counts[res["status"]] = counts.get(res["status"], 0) + 1
        with _bets_lock:
            for b in _bets:
                if b["id"] == bet_id:
                    b["clv_mid_status"]   = res["status"]
                    b["clv_mid_attempts"] = b.get("clv_mid_attempts", 0) + 1
                    for k in ("entry_mid_pct", "entry_spread_c", "close_mid_pct", "close_spread_c", "close_quote_ts"):
                        if res.get(k) is not None or res["status"] != "error":
                            b[k] = res.get(k)
                    break
            done += 1
            if done % 20 == 0:
                _save_bets(_bets)
    with _bets_lock:
        _save_bets(_bets)
    print(f"  CLV-mid: processed {done} bet(s) {counts}")
    return done


def _background_clv_mid_loop():
    """Restate/capture mid-to-mid CLV. Batches back-to-back while work remains
    (first boot after the 2026-11-01 deploy restates all history), then idles."""
    time.sleep(150)    # let the scan + open-bet capture settle first
    while True:
        n = 0
        try:
            n = _backfill_clv_mid()
        except Exception as exc:
            print(f"  CLV-mid loop error: {exc}")
        time.sleep(30 if n >= CLV_MID_BATCH else 20 * 60)


def _background_resolution_loop():
    """
    Dedicated fast-resolution thread.
    Runs every 5 minutes — completely independent of the main scan so settled
    games show up in the performance tracker as soon as the final score lands,
    without waiting for the next full scan cycle.
    Uses the free /scores endpoint first (0 credits), then Kalshi API for anything
    not yet score-settled.
    """
    # Wait for the first main scan to populate open bets before we start checking
    time.sleep(90)
    while True:
        try:
            _check_resolutions()
        except Exception as exc:
            print(f"  Resolution loop error: {exc}")
        time.sleep(RESOLUTION_POLL_SECONDS)


# ── HTML template ─────────────────────────────────────────────────────────────
HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kalshi EV Scanner</title>
<style>
  :root {
    --bg:      #0d1117;
    --surface: #161b22;
    --border:  #30363d;
    --text:    #e6edf3;
    --muted:   #8b949e;
    --green:   #3fb950;
    --yellow:  #d29922;
    --blue:    #58a6ff;
    --red:     #f85149;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    font-size: 13px;
    padding: 14px 18px;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 10px;
    flex-wrap: wrap;
    gap: 8px;
  }
  .header-left { display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
  h1 { font-size: 16px; font-weight: 700; white-space: nowrap; }
  h1 span { color: var(--green); }
  .meta { color: var(--muted); font-size: 11px; }
  .header-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .bankroll-inline { display: flex; align-items: center; gap: 6px; }
  .bankroll-inline label { font-size: 11px; color: var(--muted); white-space: nowrap; }
  .bankroll-inline input {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 5px;
    color: var(--text);
    font-size: 12px;
    padding: 3px 7px;
    width: 90px;
  }
  .bankroll-inline input:focus { outline: none; border-color: var(--blue); }
  .badge {
    display: inline-block;
    padding: 2px 7px;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 600;
  }
  .badge-scanning { background: #1f2d3d; color: var(--blue); }
  .badge-ok       { background: #1a2d1a; color: var(--green); }
  .badge-error    { background: #2d1a1a; color: var(--red); }
  button#refresh {
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 4px 10px;
    border-radius: 5px;
    cursor: pointer;
    font-size: 11px;
  }
  button#refresh:hover { background: #21262d; }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 7px;
    overflow: hidden;
    margin-bottom: 8px;
  }
  .card-header {
    padding: 7px 12px;
    border-bottom: 1px solid var(--border);
    font-weight: 600;
    font-size: 11px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.05em;
    display: flex;
    align-items: center;
    justify-content: space-between;
    cursor: pointer;
    user-select: none;
  }
  .card-header:hover { background: #1c2128; }
  .card-toggle { font-size: 10px; color: var(--muted); }
  .card-body.collapsed { display: none; }
  table { width: 100%; border-collapse: collapse; }
  th, td { padding: 6px 10px; text-align: left; white-space: nowrap; }
  th {
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    border-bottom: 1px solid var(--border);
    font-weight: 600;
  }
  td { border-bottom: 1px solid #1c2128; transition: background 0.15s ease; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: #1c2128; }
  /* Smooth card content transitions — prevents jarring full-page repaints */
  .card-body { transition: opacity 0.1s ease; }
  .card-body.updating { opacity: 0.7; }
  .prop-col { white-space: normal; max-width: 260px; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .side-yes { color: var(--green); font-weight: 600; }
  .side-no  { color: var(--red);   font-weight: 600; }
  .badge-new {
    display: inline-block;
    background: #1f3a5f;
    color: #58a6ff;
    font-size: 9px;
    font-weight: 700;
    padding: 1px 4px;
    border-radius: 3px;
    margin-left: 5px;
    vertical-align: middle;
  }
  .empty { padding: 18px; text-align: center; color: var(--muted); font-size: 12px; }
  .spinner {
    display: inline-block;
    width: 12px; height: 12px;
    border: 2px solid var(--border);
    border-top-color: var(--blue);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
    vertical-align: middle;
    margin-right: 5px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes pulse { 0%,100% { opacity:1; } 50% { opacity:0.4; } }
  .countdown { color: var(--muted); font-size: 11px; }
  .kelly-val { color: #a5d6a7; font-weight: 600; }
  .kelly-na  { color: var(--muted); }
  .pin-line  { color: var(--muted); font-size: 11px; }
  .matchup-header td {
    background: #1c2128;
    color: var(--text);
    font-weight: 600;
    font-size: 12px;
    padding: 5px 10px;
    border-bottom: 1px solid var(--border);
    border-left: 3px solid var(--sport-color, #30363d);
  }
  .matchup-inline {
    font-size: 11px;
    color: var(--muted);
    white-space: nowrap;
    max-width: 180px;
  }
  .team-logo {
    width: 20px; height: 20px;
    vertical-align: middle;
    margin-right: 5px;
    border-radius: 3px;
    object-fit: contain;
  }
  .card-mlb-spread { --sport-color: #58a6ff; }
  .card-mlb-total  { --sport-color: #79c0ff; }
  .card-nba-spread { --sport-color: #ff7b72; }
  .card-nba-total  { --sport-color: #ffa657; }
  .card-header.mlb { border-left: 3px solid #58a6ff; }
  .card-header.nba { border-left: 3px solid #ff7b72; }
  .stat-row { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 10px; }
  .stat-pill {
    background: #1c2128; border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px;
  }
  .stat-pill .label { color: var(--muted); font-size: 10px; text-transform: uppercase; letter-spacing: 0.04em; }
  .stat-pill .value { font-weight: 700; font-size: 14px; margin-top: 1px; }
  .pnl-pos { color: #3fb950; }
  .pnl-neg { color: var(--red); }
  .pnl-neu { color: var(--muted); }
  .result-won  { color: #3fb950; font-weight: 700; }
  .result-lost { color: var(--red); font-weight: 700; }
  .result-open { color: var(--muted); }
  .rank-num { color: var(--muted); font-weight: 700; width: 24px; display: inline-block; font-size: 11px; }
  #history-card canvas { display: block; width: 100% !important; height: 160px !important; }
  .chart-empty { padding: 20px; text-align: center; color: var(--muted); font-size: 12px; }
  .badge-stale { display:inline-block; font-size:9px; background:#2d1a1a; color:#f85149; padding:1px 5px; border-radius:3px; margin-left:5px; vertical-align:middle; }
  .badge-drift { font-size:10px; color:var(--muted); margin-left:4px; }
  .badge-unvalidated { display:inline-block; font-size:9px; background:#2d200a; color:#e3a53a; padding:1px 5px; border-radius:3px; margin-left:5px; vertical-align:middle; letter-spacing:0.03em; }
  .badge-sharp { display:inline-block; font-size:9px; background:#0d2137; color:#58a6ff; border:1px solid #1f4e79; padding:1px 5px; border-radius:3px; margin-left:5px; vertical-align:middle; font-weight:700; letter-spacing:0.04em; }
  .exec-card-header { background:linear-gradient(90deg,#1a2637 0%,#161b22 100%); border-left:3px solid #58a6ff; }

  /* ── Scanner status strip ───────────────────────────────────────────────── */
  #status-strip {
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 6px 14px;
    background: #0d1117;
    border: 1px solid var(--border);
    border-radius: 7px;
    margin-bottom: 8px;
    flex-wrap: wrap;
    font-size: 11px;
    color: var(--muted);
  }
  .ss-item { display: flex; align-items: center; gap: 5px; white-space: nowrap; }
  .ss-dot {
    width: 7px; height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
    transition: background 0.4s;
  }
  .ss-green  { background: #3fb950; box-shadow: 0 0 5px #3fb95055; }
  .ss-yellow { background: #e3a53a; box-shadow: 0 0 5px #e3a53a55; }
  .ss-red    { background: #f85149; box-shadow: 0 0 5px #f8514955; }
  .ss-muted  { background: #444; box-shadow: none; }

  /* ── Market temperature gauge ───────────────────────────────────────────── */
  #temp-wrap {
    flex: 1;
    min-width: 180px;
    max-width: 320px;
    display: flex;
    align-items: center;
    gap: 7px;
  }
  #temp-label { font-size: 10px; color: var(--muted); white-space: nowrap; }
  #temp-track {
    flex: 1;
    height: 7px;
    background: #21262d;
    border: 1px solid #30363d;
    border-radius: 4px;
    position: relative;
    overflow: hidden;
  }
  #temp-fill {
    height: 100%;
    border-radius: 4px;
    transition: width 0.7s cubic-bezier(.4,0,.2,1), background 0.5s;
  }
  #temp-threshold {
    position: absolute;
    top: -1px; bottom: -1px;
    width: 2px;
    background: #3fb950cc;
    border-radius: 1px;
    pointer-events: none;
  }
  #temp-value {
    font-size: 11px;
    font-weight: 700;
    white-space: nowrap;
    min-width: 40px;
    transition: color 0.4s;
  }

  .clv-pos { color:#3fb950; font-weight:700; }
  .clv-neg { color:#f85149; font-weight:700; }
  .clv-neu { color:var(--muted); }
  .conf-cell { white-space:nowrap; }
  .insufficient-data { color:var(--muted); font-style:italic; font-size:11px; }
</style>
</head>
<body>
<header>
  <div class="header-left">
    <h1>Kalshi EV &nbsp;<span>Scanner</span></h1>
    <div class="meta" id="last-scan">Loading…</div>
  </div>
  <div class="header-right">
    <div class="bankroll-inline">
      <label for="bankroll">Bankroll $</label>
      <input type="number" id="bankroll" min="0" step="100" value="1000" oninput="renderAll()">
    </div>
    <span class="countdown" id="countdown"></span>
    <span class="badge badge-scanning" id="status-badge">
      <span class="spinner"></span>Scanning…
    </span>
    <button id="refresh" onclick="fetchData()">↻ Refresh</button>
  </div>
</header>

<div id="status-strip">
  <div class="ss-item">
    <span class="ss-dot ss-muted" id="ss-scan-dot"></span>
    <span id="ss-scan-txt">Scan —</span>
  </div>
  <div class="ss-item">
    <span class="ss-dot ss-muted" id="ss-pin-dot"></span>
    <span id="ss-pin-txt">Pinnacle —</span>
  </div>
  <div class="ss-item">
    <span class="ss-dot ss-muted" id="ss-games-dot"></span>
    <span id="ss-games-txt">— MLB games</span>
  </div>
  <div class="ss-item" title="Odds API credits — month-to-date usage vs plan cap">
    <span class="ss-dot ss-muted" id="ss-credits-dot"></span>
    <span id="ss-credits-txt">Credits —</span>
  </div>
  <div id="temp-wrap">
    <span id="temp-label">Best market</span>
    <div id="temp-track">
      <div id="temp-fill"></div>
      <div id="temp-threshold"></div>
    </div>
    <span id="temp-value" style="color:var(--muted);">—</span>
  </div>
</div>

<div id="nba-tonight" style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 18px;padding:8px 14px;margin:0 0 12px;border:1px solid var(--border);border-left:3px solid #58a6ff;border-radius:6px;background:var(--surface);font-size:12px;"><span style="color:var(--muted);">🏀 NBA — loading…</span></div>

<div id="credit-breakdown-card" class="card">
  <div class="card-header" onclick="toggleCard('credit-breakdown-body')" style="border-left:3px solid #58a6ff;">💳 Credit Spend by Component &nbsp;<span style="font-size:10px;color:var(--muted);font-weight:400;">real per-call cost, tagged at the source — last 30 days</span> <span class="card-toggle" id="credit-breakdown-body-toggle">▸</span></div>
  <div id="credit-breakdown-body" class="card-body collapsed"><div class="empty">No component spend recorded yet — added 2026-09-21, data accumulates from here.</div></div>
</div>

<div id="today-edges-card" class="card">
  <div class="card-header exec-card-header" onclick="toggleCard('today-edges-body')">📡 Live Portfolio Tracker &nbsp;<span style="font-size:10px;color:var(--muted);font-weight:400;">all open bets · updates every 2 min</span> <span class="card-toggle" id="today-edges-body-toggle">▾</span></div>
  <div id="today-edges-body" class="card-body"><div class="empty">No open positions. Edges will appear here when flagged.</div></div>
</div>



<div id="paper-card" class="card">
  <div class="card-header" onclick="toggleCard('paper-body')" style="border-left:3px solid #3fb950;">📊 PAPER PORTFOLIO (V2.0 - POST-THROTTLE) — Quarter-Kelly · Edges 2%+ · $1,000 Starting Balance <span class="card-toggle" id="paper-body-toggle">▾</span></div>
  <div id="paper-body" class="card-body"><div class="empty"><span class="spinner"></span>Loading portfolio…</div></div>
</div>

<div id="perf-card" class="card">
  <div class="card-header" onclick="toggleCard('perf-body-wrap')">Performance — Model Accuracy <span class="card-toggle" id="perf-body-wrap-toggle">▾</span></div>
  <div id="perf-body-wrap" class="card-body">
    <div style="display:flex;align-items:center;gap:10px;padding:6px 0 12px 0;flex-wrap:wrap;">
      <label style="font-size:12px;color:var(--muted);white-space:nowrap;">Filter from:</label>
      <input type="date" id="perf-since" style="background:var(--bg2);color:var(--fg);border:1px solid var(--border);border-radius:4px;padding:3px 8px;font-size:12px;" oninput="fetchPerformance()">
      <button onclick="document.getElementById('perf-since').value='';fetchPerformance();"
        style="font-size:11px;padding:3px 10px;background:var(--bg2);color:var(--muted);border:1px solid var(--border);border-radius:4px;cursor:pointer;">
        All time
      </button>
      <span id="perf-filter-label" style="font-size:11px;color:var(--muted);"></span>
    </div>
    <div id="perf-stats"></div>
    <div id="perf-body"><div class="empty">No resolved bets yet.</div></div>
  </div>
</div>


<div id="history-card" class="card">
  <div class="card-header" onclick="toggleCard('history-body')">Portfolio ROI — paper account % <span style="font-size:10px;font-weight:400;color:var(--muted);margin-left:6px;">cumulative actual return on the stakes placed, % of the start bank</span> <span class="card-toggle" id="history-body-toggle">▾</span></div>
  <div id="history-body" class="card-body" style="padding:16px 12px 12px;">
    <div class="chart-empty">Loading units chart…</div>
  </div>
</div>


<div id="scanner-history-card" class="card" style="border-color:#2a2a2a;background:#0f1117;opacity:0.88;">
  <div class="card-header" onclick="toggleCard('scanner-history-body')" style="border-left:3px solid #3d3d3d;color:#6e7681;">
    📋 Recent Scanner History (Past 24 Hours)
    <span style="font-size:10px;font-weight:400;color:#4d5461;margin-left:6px;">read-only audit log · sorted newest first</span>
    <span class="card-toggle" id="scanner-history-body-toggle">▸</span>
  </div>
  <div id="scanner-history-body" class="card-body collapsed">
    <div id="scanner-history-table" style="color:#6e7681;"><div class="empty">Loading history…</div></div>
  </div>
</div>

<script>
const REFRESH_MS = """ + str(REFRESH_SECONDS * 1000) + """;
let nextRefresh = Date.now() + REFRESH_MS;
let lastEdges        = [];   // MLB spreads/totals
let marketSnapshot   = {};   // {ticker|side: {adj_edge, kalshi, fair, edge_pct}} — all scanned markets
let prevEdgeKeys     = new Set();
let _roiPoints       = null;
let clvMultipliers   = {};   // {"prop": 0.5, "spread": 1.0, …} — set by fetchPerformance()

let _slowRefreshCounter = 0;  // perf+history refresh every 3 scan cycles

// Safe innerHTML — only writes if content changed (prevents scroll-jump / flicker)
function _setHTML(id, html) {
  const el = document.getElementById(id);
  if (!el) return;
  if (el.innerHTML === html) return;
  // Keep <details> sections the user opened/closed across re-renders: the page
  // rebuilds these panels every few refresh cycles, which would otherwise snap every
  // collapsible back to its default. Restored by position, and only when the number
  // of <details> is unchanged (so a layout change falls back to the defaults).
  const wasOpen = [...el.querySelectorAll('details')].map(d => d.open);
  el.innerHTML = html;
  if (wasOpen.length) {
    const now = el.querySelectorAll('details');
    if (now.length === wasOpen.length) now.forEach((d, i) => { d.open = wasOpen[i]; });
  }
}

// Small collapsed "how to read this" block for the long explanatory footnotes.
function howTo(html) {
  return `<details style="margin:2px 0 10px;"><summary style="cursor:pointer;font-size:10px;color:var(--muted);user-select:none;list-style:none;">ⓘ How to read this</summary><p style="font-size:10px;color:var(--muted);margin:4px 0 0;line-height:1.35;">${html}</p></details>`;
}

function toggleCard(bodyId) {
  const el = document.getElementById(bodyId);
  const tog = document.getElementById(bodyId + '-toggle');
  if (!el) return;
  el.classList.toggle('collapsed');
  if (tog) tog.textContent = el.classList.contains('collapsed') ? '▸' : '▾';
}

function fmtDate(iso) {
  const d = new Date(iso);
  return d.toLocaleString([], {month:'short', day:'numeric', hour:'2-digit', minute:'2-digit'});
}

function edgeKey(e) { return e.matchup + '|' + e.title + '|' + e.side; }

// MLB team logo for a player-prop ticker. The player's team is the prefix of
// the player segment (e.g. KXMLBKS-...SEAPIT-SEABMILLER50-6 => SEA). Disambiguate
// 2- vs 3-letter abbrs against the matchup teams. Logos from ESPN CDN; broken
// loads hide themselves. Returns '' for non-player-prop tickers (game lines etc).
const _MLB_TEAMS = new Set(['ARI','AZ','ATL','BAL','BOS','CHC','CWS','CIN','CLE','COL','DET','HOU','KC','LAA','LAD','MIA','MIL','MIN','NYM','NYY','OAK','ATH','PHI','PIT','SD','SF','SEA','STL','TB','TEX','TOR','WSH']);
const _MLB_ID = {LAA:108,ARI:109,AZ:109,BAL:110,BOS:111,CHC:112,CIN:113,CLE:114,COL:115,DET:116,HOU:117,KC:118,LAD:119,WSH:120,NYM:121,OAK:133,ATH:133,PIT:134,SD:135,SEA:136,SF:137,STL:138,TB:139,TEX:140,TOR:141,MIN:142,PHI:143,ATL:144,CWS:145,MIA:146,NYY:147,MIL:158};
function mlbLogo(ticker) {
  if (!ticker) return '';
  // (?:G\d+)? tolerates doubleheader suffixes (e.g. PITNYYG1) that sit between
  // the team codes and the dash — without it, game-1/2 props render no logo.
  const m = ticker.match(/^KXMLB(?:KS|TB|HIT|RBI|HR|OUTS)-\d{2}[A-Z]{3}\d{6}([A-Z]+)(?:G\d+)?-([A-Z]+?)\d/);
  if (!m) return '';
  const matchup = m[1], playerSeg = m[2];
  let away, home;
  for (const n of [3, 2]) {
    const a = matchup.slice(0, n), h = matchup.slice(n);
    if (_MLB_TEAMS.has(a) && _MLB_TEAMS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  const team = playerSeg.startsWith(away) ? away : (playerSeg.startsWith(home) ? home : null);
  const id = team && _MLB_ID[team];
  if (!id) return '';
  // MLB's official asset CDN (not ad-blocked, unlike espncdn).
  return `<img src="https://www.mlbstatic.com/team-logos/${id}.svg" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// WNBA team logo for a player-prop ticker (e.g. KXWNBAPTS-26JUL22PHXLA-PHXMAKOAMAKANI8-10
// => player team PHX). Same disambiguation approach as mlbLogo. Notes: the WNBA
// date segment has NO time digits, and CONN is a 4-letter code so splits try
// longest-first. ESPN CDN slugs differ from Kalshi codes on CONN→con, PDX→por.
const _WNBA_TEAMS_JS = new Set(['ATL','CHI','CONN','DAL','GS','IND','LA','LV','MIN','NY','PHX','SEA','WSH','PDX','TOR']);
const _WNBA_SLUG = {ATL:'atl',CHI:'chi',CONN:'con',DAL:'dal',GS:'gs',IND:'ind',LA:'la',LV:'lv',MIN:'min',NY:'ny',PHX:'phx',SEA:'sea',WSH:'wsh',PDX:'por',TOR:'tor'};
function wnbaLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXWNBA(?:PTS|REB|AST)-\d{2}[A-Z]{3}\d{2}([A-Z]+)-([A-Z]+?)\d/);
  if (!m) return '';
  const matchup = m[1], playerSeg = m[2];
  let away, home;
  for (const n of [4, 3, 2]) {
    const a = matchup.slice(0, n), h = matchup.slice(n);
    if (_WNBA_TEAMS_JS.has(a) && _WNBA_TEAMS_JS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  const team = playerSeg.startsWith(away) ? away : (playerSeg.startsWith(home) ? home : null);
  const slug = team && _WNBA_SLUG[team];
  if (!slug) return '';
  return `<img src="https://a.espncdn.com/i/teamlogos/wnba/500/${slug}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// MLS team logo for a moneyline/total ticker (e.g. KXMLSGAME-26JUL25SJLAG-SJ
// => player-side team not applicable; use the two team codes from the segment).
// For team markets the market suffix IS a team code (SJ/LAG/TIE); TIE has no
// logo. For totals the ticker carries no team suffix, so fall back to the first
// code in the segment. ESPN soccer logos are by numeric team id.
const _MLS_TEAM_ID = {ATL:'18418',ATX:'20906',MTL:'9720',CLT:'21300',CHI:'182',COL:'184',CLB:'183',DCU:'193',CIN:'18267',DAL:'185',HOU:'6077',MIA:'20232',LAG:'187',LAFC:'18966',MIN:'17362',NSH:'18986',NE:'189',NYC:'17606',NYRB:'190',ORL:'12011',PHI:'10739',POR:'9723',RSL:'4771',SD:'22529',SJ:'191',SEA:'9726',SKC:'186',STL:'21812',TOR:'7318',VAN:'9727'};
const _MLS_CODES = new Set(Object.keys(_MLS_TEAM_ID));
function mlsLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXMLS(?:GAME|TOTAL)-\d{2}[A-Z]{3}\d{2}([A-Z]+)(?:-([A-Z]+))?/);
  if (!m) return '';
  const seg = m[1], suffix = m[2] || '';
  // Team markets: suffix is the team code (skip TIE — no single team).
  if (suffix && suffix !== 'TIE' && _MLS_TEAM_ID[suffix]) {
    return `<img src="https://a.espncdn.com/i/teamlogos/soccer/500/${_MLS_TEAM_ID[suffix]}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
  }
  // Totals / TIE: show the home (first) team logo from the segment.
  for (const n of [4, 3, 2]) {
    const a = seg.slice(0, n), h = seg.slice(n);
    if (_MLS_CODES.has(a) && _MLS_CODES.has(h)) {
      return `<img src="https://a.espncdn.com/i/teamlogos/soccer/500/${_MLS_TEAM_ID[a]}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
    }
  }
  return '';
}

// MLB game-line logo (KXMLBGAME/SPREAD/TOTAL — not player props, which mlbLogo
// already covers). GAME's suffix is a plain team code ("ATL"); SPREAD's is a
// team code + margin digits ("DET8", unconfirmed live but matches the
// KXNFLSPREAD/mlsLogo team+digit convention already used elsewhere in this
// file); TOTAL has no team suffix at all (just the strike number), so falls
// back to the away team — same convention mlsLogo() uses for its Totals.
function mlbGameLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXMLB(?:GAME|SPREAD|TOTAL)-\d{2}[A-Z]{3}\d{6}([A-Z]+)-([A-Z0-9]+)/);
  if (!m) return '';
  const seg = m[1], suffix = m[2];
  let away, home;
  for (const n of [3, 2]) {
    const a = seg.slice(0, n), h = seg.slice(n);
    if (_MLB_TEAMS.has(a) && _MLB_TEAMS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  let team = away;
  for (const n of [3, 2]) {
    const cand = suffix.slice(0, n);
    if (cand === away || cand === home) { team = cand; break; }
  }
  const id = _MLB_ID[team];
  if (!id) return '';
  return `<img src="https://www.mlbstatic.com/team-logos/${id}.svg" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// WNBA game-line logo (KXWNBASPREAD/TOTAL — not player props, which wnbaLogo
// already covers). Same suffix conventions as mlbGameLogo.
function wnbaGameLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXWNBA(?:SPREAD|TOTAL)-\d{2}[A-Z]{3}\d{2}([A-Z]+)-([A-Z0-9]+)/);
  if (!m) return '';
  const seg = m[1], suffix = m[2];
  let away, home;
  for (const n of [4, 3, 2]) {
    const a = seg.slice(0, n), h = seg.slice(n);
    if (_WNBA_TEAMS_JS.has(a) && _WNBA_TEAMS_JS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  let team = away;
  for (const n of [4, 3, 2]) {
    const cand = suffix.slice(0, n);
    if (cand === away || cand === home) { team = cand; break; }
  }
  const slug = _WNBA_SLUG[team];
  if (!slug) return '';
  return `<img src="https://a.espncdn.com/i/teamlogos/wnba/500/${slug}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// NBA player-prop logo (KXNBAPTS/REB/AST/3PT/PRA). Ticker has no time component
// (KXNBAAST-26OCT20BOSDET-BOSJTATUM0-6); every NBA code is 3 letters and the
// player segment starts with the player's team (BOS). ESPN's CDN slugs differ
// from Kalshi's codes on 5 teams: GSW->gs, NOP->no, NYK->ny, SAS->sa, UTA->utah
// (and WAS->wsh), same kind of mapping as the WNBA/NFL logos above.
const _NBA_SLUG = {ATL:'atl',BKN:'bkn',BOS:'bos',CHA:'cha',CHI:'chi',CLE:'cle',DAL:'dal',DEN:'den',DET:'det',GSW:'gs',HOU:'hou',IND:'ind',LAC:'lac',LAL:'lal',MEM:'mem',MIA:'mia',MIL:'mil',MIN:'min',NOP:'no',NYK:'ny',OKC:'okc',ORL:'orl',PHI:'phi',PHX:'phx',POR:'por',SAC:'sac',SAS:'sa',TOR:'tor',UTA:'utah',WAS:'wsh'};
function nbaLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXNBA(?:PTS|REB|AST|3PT|PRA)-\d{2}[A-Z]{3}\d{2}([A-Z]{6})-([A-Z]+?)\d/);
  if (!m) return '';
  const away = m[1].slice(0, 3), home = m[1].slice(3), playerSeg = m[2];
  const team = playerSeg.startsWith(away) ? away : (playerSeg.startsWith(home) ? home : null);
  const slug = team && _NBA_SLUG[team];
  if (!slug) return '';
  return `<img src="https://a.espncdn.com/i/teamlogos/nba/500/${slug}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// NFL team code -> ESPN CDN slug. ESPN's own abbreviations differ from
// Kalshi's/NFL_ABBR's on two teams: Jacksonville (JAC here, but ESPN's slug
// is "jax") and Washington (WAS here, ESPN's slug is "wsh") — same kind of
// Kalshi-vs-ESPN mismatch already handled for WNBA (PDX->por, CONN->con) and
// MLB (OAK/ATH->133). Codes are all 2 or 3 letters, same shape as MLB's.
const _NFL_TEAMS = new Set(['ARI','ATL','BAL','BUF','CAR','CHI','CIN','CLE','DAL','DEN','DET','GB','HOU','IND','JAC','KC','LV','LAC','LAR','MIA','MIN','NE','NO','NYG','NYJ','PHI','PIT','SF','SEA','TB','TEN','WAS']);
const _NFL_SLUG = {ARI:'ari',ATL:'atl',BAL:'bal',BUF:'buf',CAR:'car',CHI:'chi',CIN:'cin',CLE:'cle',DAL:'dal',DEN:'den',DET:'det',GB:'gb',HOU:'hou',IND:'ind',JAC:'jax',KC:'kc',LV:'lv',LAC:'lac',LAR:'lar',MIA:'mia',MIN:'min',NE:'ne',NO:'no',NYG:'nyg',NYJ:'nyj',PHI:'phi',PIT:'pit',SF:'sf',SEA:'sea',TB:'tb',TEN:'ten',WAS:'wsh'};

// NFL player-prop logo (KXNFLPASSYDS/RSHYDS/RECYDS/REC/PASSTDS). Ticker has
// no time component (KXNFLREC-26SEP10SFLAR-LARCPARKINSON84-3) — same shape
// as WNBA's prop tickers, unlike MLB's date+time.
function nflLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXNFL(?:PASSYDS|RSHYDS|RECYDS|REC|PASSTDS)-\d{2}[A-Z]{3}\d{2}([A-Z]+)-([A-Z]+?)\d/);
  if (!m) return '';
  const matchup = m[1], playerSeg = m[2];
  let away, home;
  for (const n of [3, 2]) {
    const a = matchup.slice(0, n), h = matchup.slice(n);
    if (_NFL_TEAMS.has(a) && _NFL_TEAMS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  const team = playerSeg.startsWith(away) ? away : (playerSeg.startsWith(home) ? home : null);
  const slug = team && _NFL_SLUG[team];
  if (!slug) return '';
  return `<img src="https://a.espncdn.com/i/teamlogos/nfl/500/${slug}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// NFL game-line logo (KXNFLGAME/SPREAD/TOTAL — not player props, which
// nflLogo already covers). GAME's suffix is a plain team code ("SEA",
// confirmed live); SPREAD's is team+margin ("DET8", same convention as
// MLB/MLS); TOTAL has no team suffix at all (just the strike number, e.g.
// KXNFLTOTAL-26SEP09NESEA-45), so falls back to the away team — same
// convention mlbGameLogo/mlsLogo use for their Totals.
function nflGameLogo(ticker) {
  if (!ticker) return '';
  const m = ticker.match(/^KXNFL(?:GAME|SPREAD|TOTAL)-\d{2}[A-Z]{3}\d{2}([A-Z]+)-([A-Z0-9]+)/);
  if (!m) return '';
  const seg = m[1], suffix = m[2];
  let away, home;
  for (const n of [3, 2]) {
    const a = seg.slice(0, n), h = seg.slice(n);
    if (_NFL_TEAMS.has(a) && _NFL_TEAMS.has(h)) { away = a; home = h; break; }
  }
  if (!away) return '';
  let team = away;
  for (const n of [3, 2]) {
    const cand = suffix.slice(0, n);
    if (cand === away || cand === home) { team = cand; break; }
  }
  const slug = _NFL_SLUG[team];
  if (!slug) return '';
  return `<img src="https://a.espncdn.com/i/teamlogos/nfl/500/${slug}.png" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:6px;object-fit:contain;">`;
}

// Sport-agnostic logo dispatch from a TICKER — use this at render sites.
// NOTE: named sportLogo (not teamLogo) to avoid colliding with the name-based
// teamLogo(name) used by matchupHtml further below; JS would let the later
// declaration win and silently break ticker-based logos.
function sportLogo(ticker) {
  return mlbLogo(ticker) || mlbGameLogo(ticker) || wnbaLogo(ticker) || wnbaGameLogo(ticker) || nbaLogo(ticker) || nflLogo(ticker) || nflGameLogo(ticker) || mlsLogo(ticker);
}

// Edge color by strength: orange (weakest) → yellow → green → bright green (strongest)
function edgeColor(pct) {
  if (pct >= 12) return '#00e676';   // bright green  — 12%+
  if (pct >= 8)  return '#3fb950';   // green         — 8–12%
  if (pct >= 5)  return '#d29922';   // yellow        — 5–8%
  return '#ff8c42';                  // orange        — 3–5%
}

function edgeClass(pct) { return ''; }  // kept for compatibility, color now inline

// Safely escape a string for use inside an HTML attribute value (data-*)
function hesc(s) { return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;'); }

async function fetchHistory() {
  try {
    const r = await fetch('/api/roi');
    const data = await r.json();
    renderRoiChart(data);
  } catch (e) { console.error('ROI chart fetch failed', e); }
}

function renderRoiChart(points) {
  _roiPoints = points;
  const el = document.getElementById('history-body');
  if (!points || points.length < 2) {
    el.innerHTML = '<div class="chart-empty">No settled bets yet.</div>';
    return;
  }

  const W = el.clientWidth || 640;
  const H = 260;
  const PAD = { top: 18, right: 16, bottom: 36, left: 52 };
  const cW = W - PAD.left - PAD.right;
  const cH = H - PAD.top - PAD.bottom;

  const rois   = points.map(p => p.roi);   // y-axis = cumulative ACTUAL paper-account ROI %
  const minR   = Math.min(...rois, 0);
  const maxR   = Math.max(...rois, 0);
  const span   = maxR - minR || 1;
  const padded = span * 0.12;
  const yMin   = minR - padded;
  const yMax   = maxR + padded;
  const ySpan  = yMax - yMin;

  const toX = i => PAD.left + (i / (points.length - 1)) * cW;
  const toY = v => PAD.top  + (1 - (v - yMin) / ySpan) * cH;

  const currentRoi = rois[rois.length - 1];
  const stroke = currentRoi >= 0 ? '#3fb950' : '#f85149';
  const fillId = 'roi-fill';

  // polyline points
  const pts = points.map((p, i) => toX(i).toFixed(1) + ',' + toY(p.roi).toFixed(1)).join(' ');

  // closed area polygon (go to baseline then back)
  const baseY = toY(0).toFixed(1);
  const areaPath = 'M ' + toX(0).toFixed(1) + ',' + baseY
    + ' ' + points.map((p, i) => 'L ' + toX(i).toFixed(1) + ',' + toY(p.roi).toFixed(1)).join(' ')
    + ' L ' + toX(points.length - 1).toFixed(1) + ',' + baseY + ' Z';

  // Y-axis ticks (5 ticks)
  const yTicks = [];
  const tickStep = (yMax - yMin) / 4;
  for (let t = 0; t <= 4; t++) {
    const v = yMin + t * tickStep;
    yTicks.push({ v, y: toY(v) });
  }

  // X-axis labels (up to 10 evenly spaced)
  const maxLabels = Math.min(10, points.length);
  const xLabels = [];
  for (let i = 0; i < maxLabels; i++) {
    const idx = Math.round(i * (points.length - 1) / (maxLabels - 1));
    const p = points[idx];
    const label = p.date ? new Date(p.date + 'T12:00:00').toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : 'Start';
    xLabels.push({ x: toX(idx), label });
  }

  // Zero line
  const zeroLine = (yMin < 0 && yMax > 0)
    ? `<line x1="${PAD.left}" y1="${toY(0).toFixed(1)}" x2="${PAD.left + cW}" y2="${toY(0).toFixed(1)}" stroke="#30363d" stroke-width="1" stroke-dasharray="4,3"/>`
    : '';

  const svg = `<svg id="roi-svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="display:block;overflow:visible">
  <defs>
    <linearGradient id="${fillId}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="${stroke}" stop-opacity="0.18"/>
      <stop offset="100%" stop-color="${stroke}" stop-opacity="0.01"/>
    </linearGradient>
  </defs>
  ${yTicks.map(t => `<line x1="${PAD.left}" y1="${t.y.toFixed(1)}" x2="${PAD.left+cW}" y2="${t.y.toFixed(1)}" stroke="#21262d" stroke-width="1"/>`).join('')}
  ${zeroLine}
  <path d="${areaPath}" fill="url(#${fillId})"/>
  <polyline points="${pts}" fill="none" stroke="${stroke}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
  ${points.map((p, i) => `<circle cx="${toX(i).toFixed(1)}" cy="${toY(p.roi).toFixed(1)}" r="3" fill="${stroke}" class="roi-dot" data-idx="${i}" style="cursor:pointer"/>`).join('')}
  ${yTicks.map(t => `<text x="${PAD.left - 6}" y="${(t.y + 4).toFixed(1)}" text-anchor="end" fill="#8b949e" font-size="10">${t.v >= 0 ? '+' : ''}${t.v.toFixed(1)}%</text>`).join('')}
  ${xLabels.map(l => `<text x="${l.x.toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="#8b949e" font-size="10">${l.label}</text>`).join('')}
</svg>
<div id="roi-tooltip" style="display:none;position:absolute;background:#161b22;border:1px solid #30363d;border-radius:6px;padding:8px 10px;font-size:12px;color:#e6edf3;pointer-events:none;z-index:10;white-space:nowrap;"></div>`;

  el.style.position = 'relative';
  el.innerHTML = svg;

  // hover tooltip
  el.querySelectorAll('.roi-dot').forEach(dot => {
    dot.addEventListener('mouseenter', function(ev) {
      const idx = parseInt(this.getAttribute('data-idx'));
      const p = _roiPoints[idx];
      const tip = document.getElementById('roi-tooltip');
      let html = '';
      if (!p.result) {
        html = '<b>Start</b><br>Account ROI: +0.00%';
      } else {
        const icon = p.result === 'won' ? '✓' : '✗';
        html = `<b>${p.matchup || p.title || ''}</b><br>`
          + `${icon} ${p.result.toUpperCase()}  ${p.pnl >= 0 ? '+$' : '-$'}${Math.abs(p.pnl).toFixed(2)}<br>`
          + `Account: $${p.balance.toFixed(2)} (${p.roi >= 0 ? '+' : ''}${p.roi.toFixed(2)}%)`;
      }
      tip.innerHTML = html;
      const rect = el.getBoundingClientRect();
      const dotRect = this.getBoundingClientRect();
      let left = dotRect.left - rect.left + 10;
      if (left + 220 > W) left = dotRect.left - rect.left - 230;
      tip.style.left = left + 'px';
      tip.style.top  = (dotRect.top - rect.top - 10) + 'px';
      tip.style.display = 'block';
    });
    dot.addEventListener('mouseleave', () => {
      const tip = document.getElementById('roi-tooltip');
      if (tip) tip.style.display = 'none';
    });
  });
}

function pct(v) { return v.toFixed(1) + '%'; }

/** Convert a decimal (no-vig) probability to a cents price string.
 *  e.g. probToAmerican(0.55) → "55¢"   probToAmerican(0.40) → "40¢"
 *  (Named *American for back-compat; now displays Kalshi-style cents prices.)
 *  Returns "—" for null / out-of-range inputs.
 */
function probToAmerican(p) {
  if (p == null || p <= 0 || p >= 1) return '—';
  return Math.round(p * 100) + '¢';
}

/** Format a Kalshi decimal price (0–1) as a cents price. */
function kalshiToAmerican(k) { return probToAmerican(k); }

function getBankroll() {
  const val = parseFloat(document.getElementById('bankroll').value);
  return isNaN(val) || val <= 0 ? 1000 : val;
}

// 0.25 Fractional Kelly for a binary prediction market.
//   full Kelly   = (fair − kalshi) / (1 − kalshi)
//   adjusted     = full × 0.25 × clvMultiplier(mktType)
//   hard cap     = 5% of bankroll per bet
// bucket is the Kalshi series prefix (KXMLBKS, KXMLBTB, ...); if that bucket has
// a calibration penalty, stake is halved. Use calibBucket(e) to derive it.
function calibBucket(e) {
  return e && e.ticker ? String(e.ticker).split('-')[0].toUpperCase() : ((e && e.mkt_type) || '');
}
function kellyBet(fair, kalshi, bankroll, bucket) {
  if (!bankroll || fair == null || kalshi == null) return null;
  const edge = fair - kalshi;
  if (edge <= 0 || kalshi <= 0 || kalshi >= 1) return 0;
  const fullKelly   = edge / (1 - kalshi);
  const clvMult     = (bucket && clvMultipliers[bucket] != null) ? clvMultipliers[bucket] : 1.0;
  const adjFraction = Math.min(fullKelly * 0.25 * clvMult, 0.05);   // 5% hard cap
  return adjFraction * bankroll;
}

// Moneyline clarity: which real team you're actually betting. The ticker's last
// segment is the team the market resolves YES for (YES = that team wins, NO = the
// other). The event code ends with the HOME abbrev, which disambiguates away/home.
function mlBetTeam(b) {
  const parts = (b.ticker || '').split('-');
  const yesAbbr = parts[parts.length - 1];
  const eventCode = parts[1] || '';
  const m = (b.matchup || '').split(' @ ');
  if (m.length !== 2 || !yesAbbr) return null;
  const away = m[0], home = m[1];
  const yesTeam = eventCode.endsWith(yesAbbr) ? home : away;
  return b.side === 'YES' ? yesTeam : (yesTeam === home ? away : home);
}
// Side-cell label: for a moneyline bet the team you back IS the answer (YES/NO is
// meaningless to the user), so show the team; everything else keeps YES/NO.
function sideLabel(b) {
  if (b && (b.mkt_type === 'moneyline' || (b.ticker || '').startsWith('KXMLBGAME'))) {
    const t = mlBetTeam(b);
    if (t) return t;
  }
  return b ? b.side : '';
}

// ESPN team logo CDN map
const LOGOS = {
  // MLB
  'Arizona Diamondbacks':    'https://a.espncdn.com/i/teamlogos/mlb/500/ari.png',
  'Atlanta Braves':          'https://a.espncdn.com/i/teamlogos/mlb/500/atl.png',
  'Baltimore Orioles':       'https://a.espncdn.com/i/teamlogos/mlb/500/bal.png',
  'Boston Red Sox':          'https://a.espncdn.com/i/teamlogos/mlb/500/bos.png',
  'Chicago Cubs':            'https://a.espncdn.com/i/teamlogos/mlb/500/chc.png',
  'Chicago White Sox':       'https://a.espncdn.com/i/teamlogos/mlb/500/chw.png',
  'Cincinnati Reds':         'https://a.espncdn.com/i/teamlogos/mlb/500/cin.png',
  'Cleveland Guardians':     'https://a.espncdn.com/i/teamlogos/mlb/500/cle.png',
  'Colorado Rockies':        'https://a.espncdn.com/i/teamlogos/mlb/500/col.png',
  'Detroit Tigers':          'https://a.espncdn.com/i/teamlogos/mlb/500/det.png',
  'Houston Astros':          'https://a.espncdn.com/i/teamlogos/mlb/500/hou.png',
  'Kansas City Royals':      'https://a.espncdn.com/i/teamlogos/mlb/500/kc.png',
  'Los Angeles Angels':      'https://a.espncdn.com/i/teamlogos/mlb/500/laa.png',
  'Los Angeles Dodgers':     'https://a.espncdn.com/i/teamlogos/mlb/500/lad.png',
  'Miami Marlins':           'https://a.espncdn.com/i/teamlogos/mlb/500/mia.png',
  'Milwaukee Brewers':       'https://a.espncdn.com/i/teamlogos/mlb/500/mil.png',
  'Minnesota Twins':         'https://a.espncdn.com/i/teamlogos/mlb/500/min.png',
  'New York Mets':           'https://a.espncdn.com/i/teamlogos/mlb/500/nym.png',
  'New York Yankees':        'https://a.espncdn.com/i/teamlogos/mlb/500/nyy.png',
  'Athletics':               'https://a.espncdn.com/i/teamlogos/mlb/500/oak.png',
  'Oakland Athletics':       'https://a.espncdn.com/i/teamlogos/mlb/500/oak.png',
  "A's":                     'https://a.espncdn.com/i/teamlogos/mlb/500/oak.png',
  'Philadelphia Phillies':   'https://a.espncdn.com/i/teamlogos/mlb/500/phi.png',
  'Pittsburgh Pirates':      'https://a.espncdn.com/i/teamlogos/mlb/500/pit.png',
  'San Diego Padres':        'https://a.espncdn.com/i/teamlogos/mlb/500/sd.png',
  'San Francisco Giants':    'https://a.espncdn.com/i/teamlogos/mlb/500/sf.png',
  'Seattle Mariners':        'https://a.espncdn.com/i/teamlogos/mlb/500/sea.png',
  'St. Louis Cardinals':     'https://a.espncdn.com/i/teamlogos/mlb/500/stl.png',
  'Tampa Bay Rays':          'https://a.espncdn.com/i/teamlogos/mlb/500/tb.png',
  'Texas Rangers':           'https://a.espncdn.com/i/teamlogos/mlb/500/tex.png',
  'Toronto Blue Jays':       'https://a.espncdn.com/i/teamlogos/mlb/500/tor.png',
  'Washington Nationals':    'https://a.espncdn.com/i/teamlogos/mlb/500/wsh.png',
  // NBA
  'Atlanta Hawks':           'https://a.espncdn.com/i/teamlogos/nba/500/atl.png',
  'Boston Celtics':          'https://a.espncdn.com/i/teamlogos/nba/500/bos.png',
  'Brooklyn Nets':           'https://a.espncdn.com/i/teamlogos/nba/500/bkn.png',
  'Charlotte Hornets':       'https://a.espncdn.com/i/teamlogos/nba/500/cha.png',
  'Chicago Bulls':           'https://a.espncdn.com/i/teamlogos/nba/500/chi.png',
  'Cleveland Cavaliers':     'https://a.espncdn.com/i/teamlogos/nba/500/cle.png',
  'Dallas Mavericks':        'https://a.espncdn.com/i/teamlogos/nba/500/dal.png',
  'Denver Nuggets':          'https://a.espncdn.com/i/teamlogos/nba/500/den.png',
  'Detroit Pistons':         'https://a.espncdn.com/i/teamlogos/nba/500/det.png',
  'Golden State Warriors':   'https://a.espncdn.com/i/teamlogos/nba/500/gs.png',
  'Houston Rockets':         'https://a.espncdn.com/i/teamlogos/nba/500/hou.png',
  'Indiana Pacers':          'https://a.espncdn.com/i/teamlogos/nba/500/ind.png',
  'Los Angeles Clippers':    'https://a.espncdn.com/i/teamlogos/nba/500/lac.png',
  'Los Angeles Lakers':      'https://a.espncdn.com/i/teamlogos/nba/500/lal.png',
  'Memphis Grizzlies':       'https://a.espncdn.com/i/teamlogos/nba/500/mem.png',
  'Miami Heat':              'https://a.espncdn.com/i/teamlogos/nba/500/mia.png',
  'Milwaukee Bucks':         'https://a.espncdn.com/i/teamlogos/nba/500/mil.png',
  'Minnesota Timberwolves':  'https://a.espncdn.com/i/teamlogos/nba/500/min.png',
  'New Orleans Pelicans':    'https://a.espncdn.com/i/teamlogos/nba/500/no.png',
  'New York Knicks':         'https://a.espncdn.com/i/teamlogos/nba/500/ny.png',
  'Oklahoma City Thunder':   'https://a.espncdn.com/i/teamlogos/nba/500/okc.png',
  'Orlando Magic':           'https://a.espncdn.com/i/teamlogos/nba/500/orl.png',
  'Philadelphia 76ers':      'https://a.espncdn.com/i/teamlogos/nba/500/phi.png',
  'Phoenix Suns':            'https://a.espncdn.com/i/teamlogos/nba/500/phx.png',
  'Portland Trail Blazers':  'https://a.espncdn.com/i/teamlogos/nba/500/por.png',
  'Sacramento Kings':        'https://a.espncdn.com/i/teamlogos/nba/500/sac.png',
  'San Antonio Spurs':       'https://a.espncdn.com/i/teamlogos/nba/500/sa.png',
  'Toronto Raptors':         'https://a.espncdn.com/i/teamlogos/nba/500/tor.png',
  'Utah Jazz':               'https://a.espncdn.com/i/teamlogos/nba/500/utah.png',
  'Washington Wizards':      'https://a.espncdn.com/i/teamlogos/nba/500/wsh.png',
  // NFL
  'Arizona Cardinals':       'https://a.espncdn.com/i/teamlogos/nfl/500/ari.png',
  'Atlanta Falcons':         'https://a.espncdn.com/i/teamlogos/nfl/500/atl.png',
  'Baltimore Ravens':        'https://a.espncdn.com/i/teamlogos/nfl/500/bal.png',
  'Buffalo Bills':           'https://a.espncdn.com/i/teamlogos/nfl/500/buf.png',
  'Carolina Panthers':       'https://a.espncdn.com/i/teamlogos/nfl/500/car.png',
  'Chicago Bears':           'https://a.espncdn.com/i/teamlogos/nfl/500/chi.png',
  'Cincinnati Bengals':      'https://a.espncdn.com/i/teamlogos/nfl/500/cin.png',
  'Cleveland Browns':        'https://a.espncdn.com/i/teamlogos/nfl/500/cle.png',
  'Dallas Cowboys':          'https://a.espncdn.com/i/teamlogos/nfl/500/dal.png',
  'Denver Broncos':          'https://a.espncdn.com/i/teamlogos/nfl/500/den.png',
  'Detroit Lions':           'https://a.espncdn.com/i/teamlogos/nfl/500/det.png',
  'Green Bay Packers':       'https://a.espncdn.com/i/teamlogos/nfl/500/gb.png',
  'Houston Texans':          'https://a.espncdn.com/i/teamlogos/nfl/500/hou.png',
  'Indianapolis Colts':      'https://a.espncdn.com/i/teamlogos/nfl/500/ind.png',
  'Jacksonville Jaguars':    'https://a.espncdn.com/i/teamlogos/nfl/500/jax.png',
  'Kansas City Chiefs':      'https://a.espncdn.com/i/teamlogos/nfl/500/kc.png',
  'Las Vegas Raiders':       'https://a.espncdn.com/i/teamlogos/nfl/500/lv.png',
  'Los Angeles Chargers':    'https://a.espncdn.com/i/teamlogos/nfl/500/lac.png',
  'Los Angeles Rams':        'https://a.espncdn.com/i/teamlogos/nfl/500/lar.png',
  'Miami Dolphins':          'https://a.espncdn.com/i/teamlogos/nfl/500/mia.png',
  'Minnesota Vikings':       'https://a.espncdn.com/i/teamlogos/nfl/500/min.png',
  'New England Patriots':    'https://a.espncdn.com/i/teamlogos/nfl/500/ne.png',
  'New Orleans Saints':      'https://a.espncdn.com/i/teamlogos/nfl/500/no.png',
  'New York Giants':         'https://a.espncdn.com/i/teamlogos/nfl/500/nyg.png',
  'New York Jets':           'https://a.espncdn.com/i/teamlogos/nfl/500/nyj.png',
  'Philadelphia Eagles':     'https://a.espncdn.com/i/teamlogos/nfl/500/phi.png',
  'Pittsburgh Steelers':     'https://a.espncdn.com/i/teamlogos/nfl/500/pit.png',
  'San Francisco 49ers':     'https://a.espncdn.com/i/teamlogos/nfl/500/sf.png',
  'Seattle Seahawks':        'https://a.espncdn.com/i/teamlogos/nfl/500/sea.png',
  'Tampa Bay Buccaneers':    'https://a.espncdn.com/i/teamlogos/nfl/500/tb.png',
  'Tennessee Titans':        'https://a.espncdn.com/i/teamlogos/nfl/500/ten.png',
  'Washington Commanders':   'https://a.espncdn.com/i/teamlogos/nfl/500/wsh.png',
};

function teamLogo(name) {
  const url = LOGOS[name];
  return url ? `<img class="team-logo" src="${url}" alt="" onerror="this.style.display='none'">` : '';
}

function matchupHtml(matchup) {
  const parts = matchup.split(' @ ');
  if (parts.length !== 2) return matchup;
  const [away, home] = parts;
  return `${teamLogo(away)}<span>${away}</span> <span style="color:var(--muted);font-weight:400;">@</span> ${teamLogo(home)}<span>${home}</span>`;
}

// Matchup cell that prefers backend-threaded ESPN logos (soccer: MLS/Argentina/
// Brazil; MLB moneyline/total/spread, matched by name so no per-league id
// maps). Falls back to the ticker/name logo dispatch for everything else.
//
// The two fallback pieces (sportLogo, a ticker-based dispatch that resolves
// ONE team, and matchupHtml, a name-based lookup that independently resolves
// BOTH teams via LOGOS) are alternatives, not additions -- concatenating them
// double-renders whichever team sportLogo happens to pick. Found live
// 2026-09-05 on MLB Totals: KXMLBTOTAL has no team suffix, so its ticker-based
// logo falls back to the away team (see mlbGameLogo's comment) -- which
// matchupHtml then ALSO draws by name, since MLB teams are in LOGOS. Net
// result: away team's logo twice, home team's once. Prefer matchupHtml alone
// whenever it can resolve at least one of the two names.
function matchupWithLogos(b) {
  const parts = (b.matchup || '').split(' @ ');
  if ((b.home_logo || b.away_logo) && parts.length === 2) {
    const img = u => u ? `<img src="${u}" onerror="this.style.display='none'" style="width:18px;height:18px;vertical-align:middle;margin-right:5px;object-fit:contain;">` : '';
    return `${img(b.away_logo)}<span>${parts[0]}</span> <span style="color:var(--muted);font-weight:400;">@</span> ${img(b.home_logo)}<span>${parts[1]}</span>`;
  }
  if (parts.length === 2 && (LOGOS[parts[0]] || LOGOS[parts[1]])) {
    return matchupHtml(b.matchup);
  }
  return `${sportLogo(b.ticker)}${matchupHtml(b.matchup)}`;
}

function pinLineLabel(e) {
  if (e.pin_line == null) return '—';
  if (e.mkt_type === 'spread') {
    const v = e.pin_line;
    return 'Fav ' + (v > 0 ? '+' : '') + v;
  }
  return 'O/U ' + e.pin_line;
}

function kalshiLineBadge(e) {
  if (e.kalshi_line == null) return '';
  let label;
  if (e.mkt_type === 'spread') {
    label = (e.kalshi_line > 0 ? '+' : '') + e.kalshi_line;
  } else {
    label = 'Over ' + e.kalshi_line;
  }
  return `<span style="display:inline-block;font-size:10px;font-weight:700;color:#58a6ff;background:rgba(88,166,255,0.1);border:1px solid rgba(88,166,255,0.3);border-radius:3px;padding:1px 5px;margin-left:5px;vertical-align:middle;" title="Kalshi line to bet">${label}</span>`;
}

function renderTable(edges) {
  if (!edges.length) return '<div class="empty">No edges ≥ 3% found.</div>';
  const bankroll = getBankroll();

  // Flat list sorted by edge descending — best edge always at top
  const sorted = [...edges].sort((a, b) => b.edge_pct - a.edge_pct);

  let rows = '';
  for (const e of sorted) {
    const bet = kellyBet(e.fair, e.kalshi, bankroll, calibBucket(e));
    const kellyCell = `<td class="num kelly-val">$${bet != null ? bet.toFixed(0) : '—'}</td>`;
    const isNew = !prevEdgeKeys.has(edgeKey(e));
    const newBadge = isNew ? '<span class="badge-new">NEW</span>' : '';
    const staleBadge = e.stale ? `<span class="badge-stale">STALE</span>` : '';
    const driftTxt = e.drift_pct != null && e.drift_pct !== 0
      ? `<span class="badge-drift">(${e.drift_pct > 0 ? '+' : ''}${e.drift_pct}%)</span>` : '';
    rows += `
    <tr>
      <td class="matchup-inline">${matchupWithLogos(e)}</td>
      <td class="prop-col">${e.title}${kalshiLineBadge(e)}${newBadge}${staleBadge}${driftTxt}</td>
      <td class="num pin-line">${pinLineLabel(e)}</td>
      <td class="side-${e.side.toLowerCase()}">${e.side}</td>
      <td class="num">${pct(e.kalshi_pct)}</td>
      <td class="num">${pct(e.fair_pct)}</td>
      <td class="num" style="color:${edgeColor(e.edge_pct)};font-weight:700;">+${pct(e.edge_pct)}</td>
      ${kellyCell}
    </tr>`;
  }

  return `<table>
    <thead><tr>
      <th>Matchup</th><th>Prop</th><th class="num">Pinnacle</th><th>Side</th>
      <th class="num">Kalshi</th><th class="num">Fair</th><th class="num">Edge</th>
      <th class="num">Kelly Bet</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
}

function sportOf(e) {
  // Infer sport from matchup teams or ticker prefix
  const t = (e.ticker || '').toUpperCase();
  if (t.startsWith('KXWNBA')) return 'wnba';
  if (t.startsWith('KXNBA')) return 'nba';
  if (t.startsWith('KXNHL')) return 'nhl';
  if (t.startsWith('KXMLB')) return 'mlb';
  return 'mlb';
}

function renderAll() {
  // Update tab title with live edge count
  const count = lastEdges.length;
  document.title = count > 0 ? `(${count}) Kalshi EV Scanner` : 'Kalshi EV Scanner';
}

// ── NBA tonight strip ───────────────────────────────────────────────────────
// Built entirely from data the page already has: the market snapshot (every NBA prop
// market the last scan priced), the open-bets list, and the 30-day credit report.
let _creditRpt = null;
const NBA_PROP_SERIES = {KXNBAPTS: 'PTS', KXNBAREB: 'REB', KXNBAAST: 'AST', KXNBA3PT: '3PT', KXNBAPRA: 'PRA'};
const NBA_EDGE_THRESHOLD_PCT = 2.0;   // mirrors EDGE_THRESHOLD in the scanner
function renderNbaTonight() {
  const el = document.getElementById('nba-tonight');
  if (!el) return;
  const MON = {JAN:1, FEB:2, MAR:3, APR:4, MAY:5, JUN:6, JUL:7, AUG:8, SEP:9, OCT:10, NOV:11, DEC:12};
  const parts = new Intl.DateTimeFormat('en-US', {timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date());
  const pv = t => parts.find(x => x.type === t).value;
  const todayNum = Number(pv('year') + pv('month') + pv('day'));
  const events = {}, tickers = new Set(), bySeries = {};
  let best = null, nOver = 0, lastTs = 0;
  for (const [k, v] of Object.entries(marketSnapshot || {})) {
    const tk = k.split('|')[0], tp = tk.split('-');
    if (!NBA_PROP_SERIES[tp[0]]) continue;
    const ev = tp[1] || '';
    const dn = (2000 + Number(ev.slice(0, 2))) * 10000 + (MON[ev.slice(2, 5)] || 0) * 100 + Number(ev.slice(5, 7));
    if (!(dn >= todayNum)) continue;          // drop games already played
    events[ev] = dn;
    if (!tickers.has(tk)) { tickers.add(tk); bySeries[tp[0]] = (bySeries[tp[0]] || 0) + 1; }
    if (v.edge_pct != null) {
      if (best == null || v.edge_pct > best) best = v.edge_pct;
      if (v.edge_pct >= NBA_EDGE_THRESHOLD_PCT) nOver++;
    }
    if (v.ts && v.ts > lastTs) lastTs = v.ts;
  }
  const evKeys = Object.keys(events);
  const gToday = evKeys.filter(e => events[e] === todayNum).length;
  const gLater = evKeys.length - gToday;
  const openN = (todayEdgesList || []).filter(b => (b.ticker || '').startsWith('KXNBA')).length;
  const nbaCr = _creditRpt && _creditRpt.by_component ? _creditRpt.by_component['NBA Props'] : null;
  const kfmt = n => n >= 1000 ? (n / 1000).toFixed(1) + 'k' : String(n);
  const item = (label, val, title) => `<span title="${title || ''}"><span style="color:var(--muted);">${label}</span> <span style="font-weight:600;">${val}</span></span>`;
  const bits = [`<span style="font-weight:700;">🏀 NBA</span>`];
  if (tickers.size) {
    const ageMin = lastTs ? Math.round((Date.now() / 1000 - lastTs) / 60) : null;
    const ageCls = ageMin == null ? 'var(--muted)' : ageMin <= 45 ? 'var(--green)' : ageMin <= 120 ? 'var(--yellow)' : 'var(--red)';
    bits.push(item('Games', `${gToday} today${gLater ? ' · ' + gLater + ' later' : ''}`, 'Distinct NBA games with a priced prop market in the last scan (ET date)'));
    bits.push(item('Markets', `${tickers.size} <span style="font-weight:400;color:var(--muted);">(${Object.keys(NBA_PROP_SERIES).filter(sr => bySeries[sr]).map(sr => NBA_PROP_SERIES[sr] + ' ' + bySeries[sr]).join(' · ')})</span>`, 'Prop markets priced in the last scan, by stat'));
    const bestCls = best == null ? '' : best >= NBA_EDGE_THRESHOLD_PCT ? 'var(--green)' : best >= NBA_EDGE_THRESHOLD_PCT - 1 ? 'var(--yellow)' : 'var(--muted)';
    bits.push(item('Best edge', best == null ? '—' : `<span style="color:${bestCls};">${best >= 0 ? '+' : ''}${best.toFixed(1)}%</span> <span style="font-weight:400;color:var(--muted);">· ${nOver} at/above ${NBA_EDGE_THRESHOLD_PCT}%</span>`, 'Best adjusted edge among priced NBA markets (either side), and how many sit at or above the flag threshold'));
    bits.push(item('Scanned', ageMin == null ? '—' : `<span style="color:${ageCls};">${ageMin}m ago</span>`, 'Age of the newest NBA prop pricing. NBA props rescan about every 30 minutes inside the 9am-10pm PT window.'));
  } else {
    bits.push(`<span style="color:var(--muted);">No NBA markets in the current snapshot — props scan runs ~9am–10pm PT on game days.</span>`);
  }
  bits.push(item('Open bets', openN, 'Open NBA prop bets (shadow, $0 stake)'));
  if (nbaCr != null) bits.push(item('Credits 30d', kfmt(nbaCr), 'Odds API credits spent on NBA props over the last 30 days'));
  el.innerHTML = bits.join('');
}

let autoRefreshTimer = null;

// ── Status strip + temperature gauge ─────────────────────────────────────────
function updateStatusStrip(d) {
  // ── Scan age ──────────────────────────────────────────────────────────────
  const scanDot = document.getElementById('ss-scan-dot');
  const scanTxt = document.getElementById('ss-scan-txt');
  if (d.last_scan) {
    const ageSec = Math.round((Date.now() - new Date(d.last_scan).getTime()) / 1000);
    const ageMin = ageSec / 60;
    scanTxt.textContent = ageSec < 60 ? `Scan ${ageSec}s ago` : `Scan ${ageMin.toFixed(1)}m ago`;
    if      (ageMin <  3) { scanDot.className = 'ss-dot ss-green'; }
    else if (ageMin <  6) { scanDot.className = 'ss-dot ss-yellow'; }
    else                  { scanDot.className = 'ss-dot ss-red'; }
  } else {
    scanTxt.textContent = 'Scan —';
    scanDot.className = 'ss-dot ss-muted';
  }

  // ── Pinnacle data age ─────────────────────────────────────────────────────
  const pinDot = document.getElementById('ss-pin-dot');
  const pinTxt = document.getElementById('ss-pin-txt');
  const pinAge = d.odds_cache_success_age;   // seconds since last successful fetch
  if (pinAge != null) {
    const pinMin = Math.round(pinAge / 60);
    pinTxt.textContent = pinMin < 1 ? 'Pinnacle <1m' : `Pinnacle ${pinMin}m old`;
    if      (pinAge < 900)  { pinDot.className = 'ss-dot ss-green'; }   // < 15 min
    else if (pinAge < 2100) { pinDot.className = 'ss-dot ss-yellow'; }  // < 35 min
    else                    { pinDot.className = 'ss-dot ss-red'; }
  } else {
    pinTxt.textContent = 'Pinnacle —';
    pinDot.className = 'ss-dot ss-muted';
  }

  // ── Game count ────────────────────────────────────────────────────────────
  const gamesDot = document.getElementById('ss-games-dot');
  const gamesTxt = document.getElementById('ss-games-txt');
  const gc = d.odds_game_count;
  if (gc != null) {
    gamesTxt.textContent = `${gc} MLB games`;
    gamesTxt.title = 'Pinnacle MLB matchups in the cached odds index (0 is normal in the off-season)';
    if      (gc >= 15) { gamesDot.className = 'ss-dot ss-green'; }
    else if (gc >= 5)  { gamesDot.className = 'ss-dot ss-yellow'; }
    else if (gc === 0) { gamesDot.className = 'ss-dot ss-muted'; }
    else               { gamesDot.className = 'ss-dot ss-red'; }
  } else {
    gamesTxt.textContent = '— MLB games';
    gamesDot.className = 'ss-dot ss-muted';
  }

  // ── Odds API credits (month-to-date vs plan cap) ──────────────────────────
  const credDot = document.getElementById('ss-credits-dot');
  const credTxt = document.getElementById('ss-credits-txt');
  const oc = d.odds_credits;
  if (oc && oc.used != null && oc.cap != null) {
    const pct = oc.pct != null ? oc.pct : Math.round(100 * oc.used / oc.cap);
    const k = n => n >= 1000 ? (n/1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n);
    const todayStr = oc.today != null ? `, +${k(oc.today)} today` : '';
    credTxt.textContent = `Credits ${pct}% (${k(oc.remaining)} left${todayStr})`;
    if      (pct >= 90) { credDot.className = 'ss-dot ss-red'; }
    else if (pct >= 75) { credDot.className = 'ss-dot ss-yellow'; }
    else                { credDot.className = 'ss-dot ss-green'; }
    credTxt.title = `Odds API: ${oc.used} used / ${oc.cap} cap this billing period · ${oc.remaining} remaining` +
                    (oc.today != null ? ` · ${oc.today} used today (UTC)` : '');
  } else {
    credTxt.textContent = 'Credits —';
    credDot.className = 'ss-dot ss-muted';
  }

  // ── Temperature gauge ─────────────────────────────────────────────────────
  // Range: -10% (cold) to +5% (well above threshold)
  // Threshold marker sits at 2% = (2-(-10))/(5-(-10)) = 12/15 = 80% from left
  const GAUGE_MIN  = -10;   // pp — leftmost (coldest)
  const GAUGE_MAX  =   5;   // pp — rightmost (hottest)
  const THRESHOLD  =   2;   // pp — where the green marker sits (matches EDGE_THRESHOLD, 2.0%)
  const GAUGE_SPAN = GAUGE_MAX - GAUGE_MIN;

  const fill  = document.getElementById('temp-fill');
  const mark  = document.getElementById('temp-threshold');
  const val   = document.getElementById('temp-value');

  // Position the threshold marker (doesn't change, but set it once)
  const threshPct = ((THRESHOLD - GAUGE_MIN) / GAUGE_SPAN) * 100;
  mark.style.left = threshPct.toFixed(1) + '%';

  const stats = d.last_scan_stats;
  const best  = stats && stats.best_adj_pct != null ? stats.best_adj_pct : null;

  if (best != null) {
    const clamped  = Math.max(GAUGE_MIN, Math.min(GAUGE_MAX, best));
    const fillPct  = ((clamped - GAUGE_MIN) / GAUGE_SPAN) * 100;
    fill.style.width = fillPct.toFixed(1) + '%';

    // Color the fill and value text
    let fillColor, textColor;
    if      (best >= THRESHOLD) { fillColor = '#3fb950'; textColor = '#3fb950'; }  // edge live — green
    else if (best >= -1)        { fillColor = '#e3a53a'; textColor = '#e3a53a'; }  // warm — yellow
    else if (best >= -4)        { fillColor = '#58a6ff'; textColor = '#58a6ff'; }  // cool — blue
    else                        { fillColor = '#444';    textColor = 'var(--muted)'; }  // cold — grey

    fill.style.background = fillColor;
    val.style.color = textColor;
    val.textContent = (best >= 0 ? '+' : '') + best.toFixed(1) + '%';
    val.title = `Best market adj. edge this scan: ${best.toFixed(1)}% (threshold: ${THRESHOLD}%)`;
  } else {
    fill.style.width = '0%';
    fill.style.background = '#444';
    val.style.color = 'var(--muted)';
    val.textContent = '—';
  }
}

// Per-component credit spend, added 2026-09-21 -- see _record_component_credit
// (kalshi_ev_ui.py). Real cost tagged at the source (x-requests-last), not a
// modeled estimate -- this exists because a report built from log timestamps
// alone couldn't be reconciled against the account's real month-to-date total.
function renderCreditBreakdown(rpt) {
  const el = document.getElementById('credit-breakdown-body');
  if (!el) return;
  if (!rpt || !rpt.total) {
    el.innerHTML = '<div class="empty">No component spend recorded yet.</div>';
    return;
  }
  const rows = Object.entries(rpt.by_component).map(([label, cr]) => {
    const pct = rpt.total ? (100 * cr / rpt.total) : 0;
    return `<tr>
      <td style="color:var(--text);">${label}</td>
      <td class="num" style="font-weight:600;">${cr.toLocaleString()}</td>
      <td class="num" style="color:var(--muted);">${pct.toFixed(1)}%</td>
      <td style="width:120px;">
        <div style="background:rgba(88,166,255,0.12);border-radius:3px;height:8px;overflow:hidden;">
          <div style="width:${pct.toFixed(1)}%;height:100%;background:#58a6ff;"></div>
        </div>
      </td>
    </tr>`;
  }).join('');
  el.innerHTML = `
    <table style="width:100%;font-size:12px;">
      <thead><tr>
        <th>Component</th><th class="num">Credits (${rpt.days_counted}d)</th>
        <th class="num">Share</th><th></th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <p style="font-size:10px;color:var(--muted);margin:6px 0 0;">
      Real per-call cost read directly from the Odds API's own x-requests-last header at the
      point of each fetch, tagged with which sport/market made the call, and summed since
      ${rpt.since}. This is exact going forward — no modeling or log reconstruction.
    </p>`;
}

function scheduleRefresh(ms) {
  if (autoRefreshTimer) clearTimeout(autoRefreshTimer);
  nextRefresh = Date.now() + ms;
  autoRefreshTimer = setTimeout(fetchData, ms);
}

async function fetchData() {
  try {
    const r = await fetch('/api/scan');
    const d = await r.json();

    const badge = document.getElementById('status-badge');
    if (d.scanning) {
      badge.className = 'badge badge-scanning';
      badge.innerHTML = '<span class="spinner"></span>Scanning…';
      // Poll every 3s while scan is running so results appear immediately
      scheduleRefresh(3000);
    } else if (d.error) {
      badge.className = 'badge badge-error';
      badge.textContent = 'Error: ' + d.error.slice(0, 60);
      scheduleRefresh(REFRESH_MS);
    } else {
      badge.className = 'badge badge-ok';
      badge.textContent = d.edges.length + ' edge' + (d.edges.length !== 1 ? 's' : '');
      scheduleRefresh(REFRESH_MS);
    }

    if (d.last_scan) {
      document.getElementById('last-scan').textContent = fmtDate(d.last_scan);
    }

    // ── Status strip + temperature gauge ─────────────────────────────────────
    updateStatusStrip(d);
    renderCreditBreakdown(d.credit_by_component);
    _creditRpt = d.credit_by_component || null;

    // While scanning: show spinner only if we have no data yet
    if (d.scanning) {
      // nothing to show while cold-start scanning — today-edges handles display
    } else {
      // Always update data and re-render
      prevEdgeKeys = new Set(lastEdges.map(edgeKey));
      lastEdges      = d.edges || [];
      marketSnapshot = d.market_snapshot || {};
      renderAll();
      try { renderNbaTonight(); } catch(e) { console.error('renderNbaTonight threw', e); }
      try { renderTodayEdges(); } catch(e) { console.error('renderTodayEdges (poll) threw', e); }

      // History + perf + today edges: first load always, then every 3 cycles
      _slowRefreshCounter++;
      if (_slowRefreshCounter <= 1 || _slowRefreshCounter % 3 === 0) {
        fetchHistory();
        fetchPerformance();
        fetchTodayEdges();
      }
    }

  } catch (err) {
    console.error('fetchData error:', err);
    scheduleRefresh(5000);
  }
}

function updateCountdown() {
  const secs = Math.max(0, Math.round((nextRefresh - Date.now()) / 1000));
  const el = document.getElementById('countdown');
  el.textContent = secs > 5 ? 'Next refresh in ' + secs + 's' : '';
}

// ── Best 10 — All Edges (MLB + NBA spreads/totals) ───────────────────────────
function confStars(c, booksUsed) {
  // Visual confidence indicator.
  // ★★★ = Triple-book confirmation: all 3 books (PIN+DK+FD) within ≤2pp (c ≥ 0.80)
  // ★★  = Dual-book agreement OR tight single-book (c ≥ 0.50)
  // ★   = High divergence or only 1 book
  if (c == null) return '<span style="color:var(--muted)" title="No confidence data">?</span>';
  const n = (booksUsed && booksUsed.length) ? booksUsed.length : 0;
  if (c >= 0.80 && n >= 3) {
    return `<span style="color:#3fb950" title="★★★ Triple-book confirmation — PIN+DK+FD all within 2pp">★★★</span>`;
  }
  if (c >= 0.50) {
    const tip = n >= 3 ? `3 books but spread >2pp (${Math.round((1-c)*10)}pp)` : `${n} book(s) — moderate agreement`;
    return `<span style="color:#ffe082" title="★★ ${tip}">★★</span>`;
  }
  return `<span style="color:#f85149" title="★ High divergence (${Math.round((1-c)*10)}pp spread) — possible Sharp-Led Move">★</span>`;
}

// ── Today's Edges ────────────────────────────────────────────────────────────
let todayEdgesList = [];

async function fetchTodayEdges() {
  try {
    const r = await fetch('/api/today_edges');
    if (!r.ok) throw new Error(`today_edges HTTP ${r.status}`);
    todayEdgesList = await r.json();
  } catch(e) { console.error('today_edges fetch failed', e); }
  try { renderNbaTonight(); } catch(e) { console.error('renderNbaTonight threw', e); }
  try {
    renderTodayEdges();
  } catch(e) { console.error('renderTodayEdges threw', e); }
}

function renderTodayEdges() {
  const el = document.getElementById('today-edges-body');
  if (!el) return;
  if (!todayEdgesList.length) {
    el.innerHTML = '<div class="empty">No live positions. Flagged edges will appear here.</div>';
    return;
  }

  // Build live lookup: ticker|side -> live edge object (flagged edges only, ≥2%)
  const liveMap = {};
  for (const e of lastEdges) {
    liveMap[e.ticker + '|' + e.side] = e;
  }

  const rows = [...todayEdgesList].reverse().map(b => {
    const key  = b.ticker + '|' + b.side;
    const live = liveMap[key];           // present only if flagged (≥2%) in last scan
    const snap = marketSnapshot[key];    // present for ANY market scanned this cycle

    // ── Resolve current edge from best available source ───────────────────
    // Priority: live (full edge obj) > snapshot (all scanned) > nothing (PASS)
    // b.live_* come from /api/today_edges: the free ~60s Kalshi poll of open bets,
    // re-run through the scanner's fee/haircut formula against the last sweep's fair.
    // They beat the snapshot/scan values, which only refresh when the sport's paid
    // Odds API sweep runs (NFL props: every 30min-2h, none overnight).
    const curEdgePct = b.live_edge_pct != null ? b.live_edge_pct
      : live != null
      ? (live.edge_pct != null ? live.edge_pct : 0)
      : (snap != null ? snap.edge_pct : null);
    const curFair    = live != null ? live.fair
                     : snap != null ? snap.fair : null;
    const curKalshi  = b.live_kalshi != null ? b.live_kalshi
                     : live != null ? live.kalshi
                     : snap != null ? snap.kalshi : null;
    const inSnapshot = snap != null || live != null;

    // ── Cutoff price: max Kalshi price (bet side) that still clears the flag threshold ──
    // The scanner flags on adj = (fair - p - FEE*fair*(1-p)) * (1-HAIRCUT) >= THRESHOLD,
    // where fair and p are both from the bet side's perspective (NO: fair=1-fair_yes,
    // p = NO price). Solving adj = THRESHOLD for p gives the exact cutoff:
    //   p = (fair*(1-FEE) - THRESHOLD/(1-HAIRCUT)) / (1 - FEE*fair)
    // The old shortcut (fair - 0.03) ignored the fee and haircut AND used a 3% bar,
    // so its "BET if ≤ X¢" didn't match the scanner's real bar (~1¢ off at typical fairs).
    // Constants mirror kalshi_ev_scanner.py (KALSHI_FEE_RATE, EV_HAIRCUT, EDGE_THRESHOLD).
    const FEE_RATE = 0.07, HAIRCUT = 0.05, FLAG_EDGE = 0.02;
    let cutoffLabel = null;
    let cutoffCents = null;
    if (curFair != null) {
      const maxPrice = (curFair * (1 - FEE_RATE) - FLAG_EDGE / (1 - HAIRCUT)) / (1 - FEE_RATE * curFair);
      if (maxPrice > 0 && maxPrice < 1) {
        cutoffCents = maxPrice;
        // Max price to pay, in cents — exactly what you type into Kalshi's
        // limit-order field. Avoids American-odds sign confusion (+112 vs +122).
        // floor, not round: rounding up would quote a price that is just below the bar
        cutoffLabel = `${b.side} ≤ ${Math.floor(maxPrice * 100 + 1e-9)}¢`;
      }
    }
    const liveKalshiSide = curKalshi != null
      ? (b.side === 'YES' ? curKalshi : curKalshi)   // snapshot already stores the bet-side price
      : null;
    const aboveCutoff = cutoffCents != null && liveKalshiSide != null
      && liveKalshiSide > cutoffCents + 0.0001;

    let recLabel, recColor, recTip;
    const drift    = live != null && live.drift_pct != null ? live.drift_pct : 0;
    const driftBad = drift <= -3;

    // ── Stale-entry detection ────────────────────────────────────────────────
    // If the FAIR value (Pinnacle) has moved >10pp since we flagged, the entry
    // line was likely stale/soft (the Marte case: NO fair 64%→50%). The entry
    // edge is suspect regardless of the current Kalshi price.
    // Use the bet's own fair (the fair at the Kalshi THRESHOLD) as the flag fair,
    // not pin_prob_at_flag (Pinnacle's prob at THEIR line — differs for WNBA props
    // priced by extrapolation, e.g. Pinnacle 8.5 anchor vs Kalshi 10+ rung). Both
    // this and curFair are then threshold fairs, so the comparison is apples-to-
    // apples and the displayed fair matches the edge.
    const entryFairPct = b.fair != null ? b.fair * 100 : b.pin_prob_at_flag;
    const curFairPct   = curFair != null ? curFair * 100 : null;
    const fairMoved    = (entryFairPct != null && curFairPct != null) ? (curFairPct - entryFairPct) : null;
    // Only a fair move AGAINST the bet marks the entry suspect (Marte). A move in
    // the bet's favour (e.g. lineup news lifting the whole market, Ajay Mitchell
    // 2026-11-22: fair 53->70) is good news, shown as a green tag, not a warning.
    const staleEntry   = fairMoved != null && fairMoved < -10;
    const fairUp       = fairMoved != null && fairMoved > 10;

    if (!inSnapshot) {
      // Not in scan at all — Pinnacle offline or market closed
      recLabel = 'PASS';
      recColor = 'var(--muted)';
      recTip   = 'Market not found in latest scan — Pinnacle data unavailable or Kalshi market closed';
    } else if (staleEntry) {
      recLabel = `⚠ STALE ${fairMoved > 0 ? '+' : '−'}${Math.abs(fairMoved).toFixed(0)}pp`;
      recColor = '#f85149';
      recTip   = `Fair value moved ${fairMoved > 0 ? '+' : ''}${fairMoved.toFixed(1)}pp since flag (${entryFairPct.toFixed(0)}% → ${curFairPct.toFixed(0)}%). The entry Pinnacle line was likely stale/soft — this edge is suspect. Do NOT trust the flagged edge.`;
    } else if (curEdgePct === null || curEdgePct <= 0 || aboveCutoff) {
      recLabel = 'PASS';
      recColor = '#f85149';
      recTip   = aboveCutoff && cutoffLabel
        ? `Kalshi price above cutoff for the 2% flag threshold (${cutoffLabel}). Current edge: ${curEdgePct != null ? curEdgePct.toFixed(1) : '—'}%. Line has moved — do not bet.`
        : `Edge gone — current edge ${curEdgePct != null ? curEdgePct.toFixed(1) : '—'}% (was +${b.edge_pct}% at flag). Kalshi corrected.`;
    } else if (curEdgePct < FLAG_EDGE * 100) {
      recLabel = `WEAK +${curEdgePct.toFixed(1)}%`;
      recColor = '#e3a53a';
      recTip   = `Edge compressed to +${curEdgePct.toFixed(1)}% — below the 2% flag threshold. Was +${b.edge_pct}% at flag. Not worth the fee risk.`;
    } else if (driftBad) {
      recLabel = cutoffLabel ? `BET if ${cutoffLabel}` : `BET +${curEdgePct.toFixed(1)}%`;
      recColor = '#e3a53a';
      recTip   = `Kalshi drifted ${Math.abs(drift).toFixed(1)}pp since flagged. Edge still +${curEdgePct.toFixed(1)}% but verify live price first.`;
    } else {
      recLabel = cutoffLabel ? `BET if ${cutoffLabel}` : `BET +${curEdgePct.toFixed(1)}%`;
      recColor = '#3fb950';
      recTip   = cutoffLabel
        ? `Current edge +${curEdgePct.toFixed(1)}%. Kalshi price is live (~1 min old); fair is from the last scan — edge holds while ${cutoffLabel}.`
        : `Current edge +${curEdgePct.toFixed(1)}%. Always verify live price on Kalshi before placing.`;
    }
    const recBadge = `<span style="font-weight:700;font-size:12px;color:${recColor};" title="${recTip}">${recLabel}</span>${fairUp ? ` <span style="font-size:10px;font-weight:700;color:#3fb950;display:block;" title="Fair value moved in this bet's favour since flag (${entryFairPct.toFixed(0)}% to ${curFairPct.toFixed(0)}%): the market repriced toward your entry.">FAIR +${fairMoved.toFixed(0)}pp in favour</span>` : ''}`;

    const driftTxt = live != null && live.drift_pct != null && live.drift_pct !== 0
      ? `<span class="badge-drift">(${live.drift_pct > 0 ? '+' : ''}${live.drift_pct}%)</span>` : '';

    // ── American odds at flag time ──────────────────────────────────────────
    const flagKalshiAmer = b.kalshi_price != null ? kalshiToAmerican(b.kalshi_price) : '—';
    const flagFairAmer   = b.fair != null ? probToAmerican(b.fair)
                          : (b.pin_prob_at_flag != null ? probToAmerican(b.pin_prob_at_flag / 100) : '—');
    const flagOddsTxt = `<span style="font-size:10px;color:var(--muted);display:block;margin-top:2px;">
      Kalshi <span style="color:var(--text);">${flagKalshiAmer}</span>
      &nbsp;·&nbsp; Fair <span style="color:var(--text);">${flagFairAmer}</span>
    </span>`;

    // ── Current American odds (from last scan — up to 2 min old) ─────────────
    // Use live (full edge obj) if available, else fall back to snapshot
    const curKalshiAmer = curKalshi != null ? kalshiToAmerican(curKalshi) : null;
    const curFairAmer   = curFair   != null ? probToAmerican(curFair)     : null;
    const fmtAge = s => s == null ? null : s < 90 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`;
    const fairAge = b.fair_age_s;
    const priceAgeTxt = b.live_kalshi != null ? `live ${fmtAge(b.live_kalshi_age_s)} ago`
                      : fairAge != null ? `scan ${fmtAge(fairAge)} ago` : 'scan age unknown';
    const fairAgeTxt  = fairAge != null ? ` · fair ${fmtAge(fairAge)} old` : '';
    const fairAgeCol  = fairAge != null && fairAge > 3 * 3600 ? '#e3a53a' : 'var(--muted)';
    const lastScanEdge = inSnapshot && curEdgePct != null
      ? `<span style="color:${edgeColor(curEdgePct)};font-weight:700;">${curEdgePct > 0 ? '+' : ''}${pct(curEdgePct)}</span>
         <span style="font-size:10px;color:var(--muted);display:block;margin-top:2px;">
           Kalshi <span style="color:var(--text);">${curKalshiAmer || '—'}</span>
           &nbsp;·&nbsp; Fair <span style="color:var(--text);">${curFairAmer || '—'}</span>
         </span>
         <span style="font-size:9px;color:${fairAgeCol};display:block;margin-top:1px;" title="Kalshi price: free poll of your open bets (~60s). Fair: from the sport's last paid Odds API sweep — NFL props refresh every 30min-2h and not overnight.">${priceAgeTxt}${fairAgeTxt}</span>`
      : `<span style="color:var(--muted);">—</span>`;

    // ── Kalshi direct link ──────────────────────────────────────────────────
    const seriesTicker = b.ticker.replace(/-\d+$/, '').toLowerCase();
    const marketTicker = b.ticker.toLowerCase();
    const kalshiUrl    = `https://kalshi.com/markets/${seriesTicker}/${marketTicker}`;
    const kalshiLink   = `<a href="${kalshiUrl}" target="_blank" rel="noopener"
      style="font-size:9px;color:#58a6ff;display:block;margin-top:3px;text-decoration:none;"
      title="Open live market on Kalshi to verify current price before placing">
      🔗 Verify on Kalshi ↗
    </a>`;

    // ── Game start time ────────────────────────────────────────────────────
    function parseTickerTime(ticker) {
      const MONTHS = {JAN:0,FEB:1,MAR:2,APR:3,MAY:4,JUN:5,JUL:6,AUG:7,SEP:8,OCT:9,NOV:10,DEC:11};
      const m = ticker.match(/-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})(\d{2})(\d{2})/i);
      if (!m) return null;
      const yr = 2000 + parseInt(m[1]), mo = MONTHS[m[2].toUpperCase()];
      const dy = parseInt(m[3]), hr = parseInt(m[4]), mn = parseInt(m[5]);
      return new Date(Date.UTC(yr, mo, dy, hr + 4, mn));
    }
    const gameStart = b.game_time ? new Date(b.game_time) : parseTickerTime(b.ticker);
    let gameTimeBadge = '';
    if (gameStart && !isNaN(gameStart)) {
      const now = Date.now();
      const diffMs = gameStart - now;
      if (diffMs < 0) {
        const innTxt = b.live_inning ? ` · ${b.live_inning}` : '';
        gameTimeBadge = `<span style="display:block;font-size:10px;color:#f85149;font-weight:700;margin-top:3px;">● In play${innTxt}</span>`;
      } else {
        const opts = {month:'short', day:'numeric', hour:'numeric', minute:'2-digit', timeZoneName:'short'};
        const label = gameStart.toLocaleString('en-US', opts);
        gameTimeBadge = `<span style="display:block;font-size:10px;color:var(--muted);margin-top:3px;" title="Game start time">🕐 ${label}</span>`;
      }
    }

    const flagTime = b.flagged_at ? fmtDate(b.flagged_at) : '—';
    const stake    = b.paper_stake != null ? `$${b.paper_stake.toFixed(0)}` : '—';
    const sideClass = b.side === 'YES' ? 'side-yes' : 'side-no';
    const tickerTxt = `<span style="display:block;font-size:8px;color:var(--muted);font-family:monospace;margin-top:2px;">${b.ticker}</span>`;

    // ── Live in-game counter (replaces the old Entry➔Live line column) ──────
    const liveCounter = b.live_stat
      ? `<span style="font-weight:700;font-size:13px;color:var(--text);white-space:nowrap;" title="Live in-game — box stat for props (MLB Stats / ESPN), scoreline for MLS game lines (ESPN). Updates ~every minute.">${b.live_stat}</span>`
      : `<span style="color:var(--muted);">—</span>`;

    return `<tr>
      <td style="font-size:11px;color:var(--muted);white-space:nowrap;">${flagTime}</td>
      <td>${matchupWithLogos(b)}${gameTimeBadge}</td>
      <td class="prop-col" style="font-size:12px;">${b.title}${kalshiLineBadge(b)}${driftTxt}${tickerTxt}${kalshiLink}</td>
      <td class="${sideClass}">${sideLabel(b)}</td>
      <td class="num" style="color:${edgeColor(b.edge_pct)};font-weight:700;">+${pct(b.edge_pct)}${flagOddsTxt}</td>
      <td class="num">${liveCounter}</td>
      <td class="num">${lastScanEdge}</td>
      <td class="num">${recBadge}</td>
      <td class="num">${stake}</td>
    </tr>`;
  }).join('');

  el.innerHTML = `<table>
    <thead><tr>
      <th>Flagged</th><th>Matchup</th><th>Bet</th><th>Side</th>
      <th class="num">Edge @ Flag</th>
      <th class="num">Live</th>
      <th class="num">Current <span style="font-size:9px;font-weight:400;color:var(--muted);">(price ~1 min · fair per scan)</span></th>
      <th class="num">Status</th>
      <th class="num">Stake</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
}

// ── Live Edges ≥5% (kept for internal use / referencing renderLiveEdges callers) ──
function renderLiveEdges() {
  // Show ≥5% only — clean, high-confidence display.
  // Edges from 3–5% are tracked silently in the paper portfolio for data.
  const qualified = lastEdges
    .filter(e => e.edge_pct >= 5)
    .sort((a, b) => {
      // Sharp-led edges bubble to the top within same edge tier
      if (b.sharp_led !== a.sharp_led) return b.sharp_led ? 1 : -1;
      return b.edge_pct - a.edge_pct;
    });
  const bankroll  = getBankroll();

  if (!qualified.length) {
    _setHTML('live-edges-body', '<div class="empty">No edges ≥5% right now. 3–5% edges are tracked silently in the paper portfolio. Scanning every 2 min.</div>');
    return;
  }

  function fmtAmer(n) { return n == null ? '—' : `${n}`; }   // cents strings already formatted; pass through

  const rows = qualified.map(e => {
    const consReason  = e.consensus_reason || '';
    const confBooks   = consReason.replace('Confirmed by ','').replace('Pinnacle','PIN').replace('DraftKings','DK').replace('FanDuel','FD');
    const sharpBadge  = e.sharp_led
      ? `<span class="badge-sharp" title="PIN moved vs DK/FD">⚡ SHARP</span>` : '';
    const ageMins     = e.age_min != null ? e.age_min : 0;
    const ageBadge    = ageMins < 5 && ageMins > 0
      ? `<span style="font-size:9px;color:#3fb950;margin-left:4px;font-weight:600;">●NEW</span>`
      : ageMins >= 10 ? `<span style="font-size:9px;color:#e3a53a;margin-left:4px;">⚠${Math.round(ageMins)}m</span>` : '';
    const fairAmer    = e.fair != null ? probToAmerican(e.fair) : '—';
    const kalshiAmer  = fmtAmer(kalshiToAmerican(e.kalshi));
    const bet         = kellyBet(e.fair, e.kalshi, bankroll, calibBucket(e));
    const kellyDollars = bet != null ? `$${bet.toFixed(0)}` : '—';
    const clvPenalty  = clvMultipliers[calibBucket(e)] === 0.5;
    const pclv        = e.projected_clv_pct;
    const pclvTxt     = pclv != null
      ? `<span class="${pclv>0?'clv-pos':'clv-neg'}">${pclv>=0?'+':''}${pclv.toFixed(1)}pp</span>`
      : '<span class="clv-neu">—</span>';
    const isEquivLive  = e.fair_source === 'equiv';
    const fairAmерCell = isEquivLive
      ? `<span style="color:#e3a53a;" title="⚠ Pinnacle does not offer this exact line. Fair value extrapolated from nearest Pinnacle line using equivalence rule — verify this threshold directly on Pinnacle before betting.">${fairAmer} <span style="font-size:9px;font-weight:700;">~LINE</span></span>`
      : `<span style="color:#58a6ff;" title="✓ Pinnacle has this exact line">${fairAmer}</span>`;

    return `<tr>
      <td>${matchupHtml(e.matchup)}</td>
      <td class="prop-col">${e.title}${sharpBadge}${ageBadge}</td>
      <td class="side-${e.side.toLowerCase()}">${e.side}</td>
      <td class="num" style="color:${edgeColor(e.edge_pct)};font-weight:700;">+${pct(e.edge_pct)}</td>
      <td class="num">${fairAmерCell}</td>
      <td class="num" style="color:#e3a53a;">${kalshiAmer}</td>
      <td class="num">${pclvTxt}</td>
      <td class="num kelly-val">${kellyDollars}${clvPenalty ? ' <span style="color:#e3a53a;font-size:9px;">½</span>' : ''}</td>
      <td style="font-size:10px;color:var(--muted);">${confBooks}</td>
    </tr>`;
  }).join('');

  _setHTML('live-edges-body', `
    <table>
      <thead><tr>
        <th>Matchup</th><th>Bet</th><th>Side</th>
        <th class="num">Adj. EV</th>
        <th class="num">Fair (PIN)</th>
        <th class="num">Kalshi</th>
        <th class="num">Proj. CLV</th>
        <th class="num">Kelly $</th>
        <th>Confirmed By</th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>`);
}

function renderTop10() {
  // All edges ≥3% — complete pick list. Sharp-led and fresh edges sort higher.
  function _edgeSortScore(e) {
    const freshMult = (e.age_min != null && e.age_min < 5) ? 1.2 : 1.0;
    const sharpMult = e.sharp_led ? 1.3 : 1.0;
    return sharpMult * freshMult * (e.confidence != null ? e.confidence : 0.5) * e.edge_pct;
  }
  const combined = [...lastEdges]
    .sort((a, b) => _edgeSortScore(b) - _edgeSortScore(a));

  if (!combined.length) {
    _setHTML('top10-body', '<div class="empty">No edges ≥2% right now. Scanning every 2 min.</div>');
    return;
  }
  const bankroll = getBankroll();
  let rows = combined.map((e, i) => {
    const isNew  = !prevEdgeKeys.has(edgeKey(e));
    const newBadge = isNew ? '<span class="badge-new">NEW</span>' : '';
    const bet  = kellyBet(e.fair, e.kalshi, bankroll, calibBucket(e));
    const clvPenalty = clvMultipliers[calibBucket(e)] === 0.5;
    const kellyCell = bet != null
      ? `$${bet.toFixed(0)}${clvPenalty ? ' <span style="font-size:9px;color:#e3a53a;" title="Calibration penalty active: 0.5× stake">½</span>' : ''}`
      : '—';
    const isProp = e.mkt_type === 'prop';
    const _sp = sportOf(e);
    const sportColors = { mlb: ['#1a2d1a','#3fb950'], nba: ['#1a1f3a','#58a6ff'], wnba: ['#3a1a2d','#e35b9c'] };
    const [sBg, sFg] = sportColors[_sp] || sportColors.mlb;
    const sportLabel = _sp.toUpperCase();
    const typeTag = isProp
      ? `<span style="font-size:9px;background:#2d1f4e;color:#a371f7;padding:1px 4px;border-radius:3px;margin-right:4px;">PROP</span>`
      : `<span style="font-size:9px;background:${sBg};color:${sFg};padding:1px 4px;border-radius:3px;margin-right:4px;">${sportLabel}</span>`;
    const unvalidatedBadge = '';
    const booksCell = (e.books_used && e.books_used.length)
      ? `<span style="font-size:9px;color:var(--muted);">${e.books_used.map(b=>b.replace('draftkings','DK').replace('fanduel','FD').replace('pinnacle','PIN')).join('+')}</span>`
      : '';
    // Age / freshness badge
    const ageMins = e.age_min != null ? e.age_min : 0;
    // 10–15 min: STALE RISK warning  |  < 5 min: FRESH highlight  |  5–10 min: age label only
    const ageBadge = ageMins >= 10
      ? `<span style="display:inline-block;font-size:9px;background:#2d1a00;color:#e3a53a;padding:1px 5px;border-radius:3px;margin-left:5px;vertical-align:middle;" title="Edge is ${Math.round(ageMins)}m old — market may have already corrected">⚠️ STALE RISK</span>`
      : ageMins >= 5
        ? `<span style="font-size:9px;color:var(--muted);margin-left:5px;" title="${ageMins.toFixed(0)}m since first seen">⏱ ${Math.round(ageMins)}m</span>`
        : ageMins > 0
          ? `<span style="font-size:9px;color:#3fb950;margin-left:5px;font-weight:600;" title="Fresh edge — first seen ${ageMins.toFixed(1)}m ago">● FRESH</span>`
          : '';
    // Per-book no-vig odds for top-10 table (same logic as exec table)
    const pbn10 = e.per_book_novig || {};
    const bOrder10 = ['pinnacle','draftkings','fanduel'];
    const bAbbr10  = {pinnacle:'PIN', draftkings:'DK', fanduel:'FD'};
    const bLines10 = bOrder10.filter(b => pbn10[b]).map(b => {
      const bd = pbn10[b];
      const yA = bd.yes_prob != null ? Math.round(bd.yes_prob*100)+'¢' : '—';
      const nA = bd.no_prob  != null ? Math.round(bd.no_prob *100)+'¢' : '—';
      return `${bAbbr10[b]}: YES ${yA}  NO ${nA}`;
    });
    const tip10 = bLines10.length
      ? `No-vig per book:\\n${bLines10.join('\\n')}\\nFair value: Pinnacle only`
      : 'Fair value: Pinnacle only (DK+FD confirm)';

    // Fair-value American odds for the exact Kalshi threshold
    const fairAmer10  = e.fair != null ? probToAmerican(e.fair) : '—';
    const isEquiv     = e.fair_source === 'equiv';
    const equivBadge  = isEquiv
      ? `<span style="font-size:9px;background:#2d1f00;color:#e3a53a;padding:1px 5px;border-radius:3px;margin-left:4px;border:1px solid #5a3d00;font-weight:700;" title="⚠ Pinnacle does not offer this exact line. Fair value is extrapolated from their nearest line using the equivalence rule — verify this threshold directly on Pinnacle before betting.">~LINE</span>`
      : '';
    const tip10full   = e.fair != null
      ? `Fair value for this exact Kalshi threshold: ${fairAmer10}${isEquiv ? '\\n\\n⚠ EQUIVALENCE RULE: Pinnacle does not have this exact line. Fair value extrapolated from nearest Pinnacle line. Verify on Pinnacle before betting.' : '\\n\\n✓ Pinnacle has this exact line.'}\\n\\n${tip10}`
      : tip10;
    const cAmerTxt = fairAmer10 !== '—'
      ? `<span style="font-weight:700;color:${isEquiv ? '#e3a53a' : '#58a6ff'};" title="${tip10full}">${fairAmer10}</span>${equivBadge}`
      : `<span style="color:var(--muted)" title="${tip10full}">—</span>`;

    // Kalshi in American odds — price is from last scan, not live
    const kAmer10 = kalshiToAmerican(e.kalshi);
    // Compute how many seconds ago the Kalshi price was captured
    const kPriceTs = e.kalshi_price_ts ? new Date(e.kalshi_price_ts) : null;
    const kAgeSec  = kPriceTs ? Math.round((Date.now() - kPriceTs.getTime()) / 1000) : null;
    const kAgeStr  = kAgeSec != null
      ? (kAgeSec < 60 ? `${kAgeSec}s ago` : `${Math.round(kAgeSec/60)}m ago`)
      : '';
    // Stale (>90s) = amber warning; fresh = normal text color
    const kPriceColor = (kAgeSec != null && kAgeSec > 90) ? '#e3a53a' : 'var(--text)';
    const kStaleBadge = (kAgeSec != null && kAgeSec > 90)
      ? `<span style="font-size:8px;color:#e3a53a;margin-left:3px;" title="Price captured ${kAgeStr} — click ✓ Check for live price">⏱ ${kAgeStr}</span>`
      : (kAgeSec != null ? `<span style="font-size:8px;color:var(--muted);margin-left:3px;">⏱ ${kAgeStr}</span>` : '');
    const kTip = `Kalshi ask: ${e.kalshi_pct}% (${kAgeStr || 'age unknown'})\n⚠ This price was captured at scan time.\nClick ✓ Check to see the live price.\nTicker: ${e.ticker}`;
    const kAmerTxt = kAmer10 !== '—'
      ? `<span style="color:${kPriceColor};" title="${kTip}">${kAmer10}</span>${kStaleBadge}`
      : '—';

    // Consensus badge for top-10 (same data source as exec table)
    const consReason10  = e.consensus_reason || '';
    const confBooksShort = consReason10.replace('Confirmed by ', '').replace('Pinnacle','PIN').replace('DraftKings','DK').replace('FanDuel','FD');
    const consBadge10 = consReason10
      ? `<span style="font-size:9px;background:#0d2119;color:#3fb950;padding:1px 4px;border-radius:3px;margin-left:3px;border:1px solid #1a4a2a;" title="${consReason10}">✓ ${confBooksShort}</span>`
      : '';

    const tickerBadge = `<span style="display:block;font-size:8px;color:var(--muted);margin-top:2px;font-family:monospace;" title="Kalshi ticker — search this on kalshi.com to find the exact market">${e.ticker}</span>`;
    return `<tr>
      <td><span class="rank-num">#${i+1}</span></td>
      <td>${matchupHtml(e.matchup)}</td>
      <td class="prop-col">${typeTag}${e.title}${kalshiLineBadge(e)}${newBadge}${unvalidatedBadge}${consBadge10}${ageBadge}${tickerBadge}</td>
      <td class="side-${e.side.toLowerCase()}">${e.side}</td>
      <td class="num" style="color:${edgeColor(e.edge_pct)};font-weight:700;">+${pct(e.edge_pct)}</td>
      <td class="num" title="${tip10}">${cAmerTxt} <span style="font-size:9px;color:var(--muted);">→</span> ${kAmerTxt}</td>
      <td class="num">${confStars(e.confidence, e.books_used)} ${booksCell}</td>
      <td class="num kelly-val">${kellyCell}</td>
      <td class="num"><button onclick="runValidate('${e.ticker}','${e.side}')" style="background:#0d2119;color:#3fb950;border:1px solid #1a4a2a;border-radius:4px;padding:3px 8px;cursor:pointer;font-size:11px;font-weight:600;">✓ Check</button></td>
    </tr>`;
  }).join('');
  _setHTML('top10-body', `<table>
    <thead><tr>
      <th>#</th><th>Matchup / Player</th><th>Prop</th><th>Side</th>
      <th class="num">Adj. EV</th>
      <th class="num" title="Model fair value for this exact Kalshi threshold → Kalshi ask price (both in cents). Hover for per-book breakdown.">Fair → Kalshi</th>
      <th class="num" title="How closely Pinnacle, DraftKings, and FanDuel agree on fair probability. ★★★ = tight agreement = higher confidence.">Confidence</th>
      <th class="num">Kelly Bet</th>
      <th class="num" title="Re-fetch Kalshi + Pinnacle right now and confirm the edge is still valid before betting">Pre-Bet Check</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`);
}

// ── Pre-Bet Validator ─────────────────────────────────────────────────────────
async function runValidate(ticker, side) {
  const modal = document.getElementById('validate-modal');
  const body  = document.getElementById('validate-body');
  modal.style.display = 'flex';
  body.innerHTML = '<div class="empty"><span class="spinner"></span> Re-fetching Kalshi + Pinnacle…</div>';

  try {
    const r = await fetch(`/api/validate/${encodeURIComponent(ticker)}?side=${side}`);
    const d = await r.json();

    if (d.error) {
      body.innerHTML = `<div style="color:var(--red);padding:16px;">Error: ${d.error}</div>`;
      return;
    }

    const validColor  = d.valid ? 'var(--green)' : 'var(--red)';
    const validIcon   = d.valid ? '✓' : '✗';
    const validLabel  = d.valid ? 'VALID' : 'DO NOT BET';

    const kMovedColor = d.kalshi_moved == null ? 'var(--muted)'
      : Math.abs(d.kalshi_moved) < 1 ? 'var(--green)'
      : d.kalshi_moved > 0 ? 'var(--red)' : 'var(--green)';
    const fMovedColor = d.fair_moved == null ? 'var(--muted)'
      : Math.abs(d.fair_moved) < 1 ? 'var(--green)'
      : d.fair_moved > 0 ? 'var(--green)' : 'var(--red)';

    const row = (label, val, color) =>
      `<tr><td style="color:var(--muted);padding:6px 12px;font-size:12px;">${label}</td>
           <td style="color:${color||'var(--text)'};padding:6px 12px;font-size:13px;font-weight:600;">${val}</td></tr>`;

    const sign = v => v == null ? '—' : (v >= 0 ? '+' : '') + v.toFixed(1);

    body.innerHTML = `
      <div style="padding:20px 24px 8px;">
        <div style="font-size:22px;font-weight:800;color:${validColor};margin-bottom:8px;">${validIcon} ${validLabel}</div>
        <div style="font-size:13px;color:var(--muted);margin-bottom:16px;line-height:1.5;">${d.reason}</div>
        <table style="width:100%;border-collapse:collapse;">
          ${row('Ticker', ticker + ' ' + side, '#58a6ff')}
          ${row('Age', d.age_seconds != null ? d.age_seconds + 's ago' : '—', d.staleness_ok ? 'var(--green)' : 'var(--red)')}
          ${row('Kalshi price', d.kalshi_was + '¢ → ' + (d.kalshi_now != null ? d.kalshi_now + '¢' : '—'), 'var(--text)')}
          ${row('Kalshi moved', sign(d.kalshi_moved) + 'pp', kMovedColor)}
          ${row('Fair value', d.fair_was + '¢ → ' + (d.fair_now != null ? d.fair_now + '¢' : '—'), 'var(--text)')}
          ${row('Fair moved', sign(d.fair_moved) + 'pp', fMovedColor)}
          ${row('Edge at flag', '+' + d.edge_was + '%', 'var(--muted)')}
          ${row('Edge now', d.edge_now != null ? (d.edge_now > 0 ? '+' : '') + d.edge_now + '%' : '—',
            d.edge_now == null ? 'var(--muted)' : d.edge_now >= 3 ? 'var(--green)' : 'var(--red)')}
        </table>
      </div>`;
  } catch(e) {
    body.innerHTML = `<div style="color:var(--red);padding:16px;">Request failed: ${e}</div>`;
  }
}

function closeValidateModal() {
  document.getElementById('validate-modal').style.display = 'none';
}

// ── Performance ───────────────────────────────────────────────────────────────
async function fetchPerformance() {
  try {
    const V2_START = '2026-06-08';
    const since = (document.getElementById('perf-since') || {}).value || V2_START;
    const url   = `/api/performance?since=${encodeURIComponent(since)}`;
    const r = await fetch(url);
    const d = await r.json();
    // update filter label
    const lbl = document.getElementById('perf-filter-label');
    if (lbl) {
      if (since) {
        const isDefault = since === V2_START;
        lbl.textContent = isDefault
          ? `V2.0 data only (from ${since}) — clear to see all bets`
          : `Showing bets from ${since} onward`;
        lbl.style.color = isDefault ? 'var(--muted)' : 'var(--yellow, #ffe082)';
      } else {
        lbl.textContent = 'Showing all bets including pre-fix data';
        lbl.style.color = 'var(--yellow, #ffe082)';
      }
    }
    // Store CLV multipliers globally so kellyBet() in the live table uses them
    if (d.clv_multipliers) clvMultipliers = d.clv_multipliers;
    renderPerformance(d);
  } catch(e) { console.error('perf fetch failed', e); }
}

function renderPerformance(d) {
  let perfBodyHtml = '';   // accumulate all perf-body sections; written once at the end

  // ── Live vs Shadowed hypothetical-ledger comparison ──────────────────────
  if (d.slice_stats && (d.slice_stats.shadowed || {}).n) {
    const ss = d.slice_stats, L = ss.live, S = ss.shadowed, C = ss.combined;
    const uClr = v => v == null ? '' : v > 0 ? 'pnl-pos' : v < 0 ? 'pnl-neg' : '';
    const ciTxt = (s, key='unit_ci95', unit='') => s && s[key] ? `[${s[key][0]}${unit}, ${s[key][1]}${unit}]` : '—';
    // Plain-language reading of the t-stat: Φ(t) = "% chance this is a real
    // (positive) edge, not luck", with a word so non-stats readers get it.
    // Generalized (2026-09-13) to take a field-name pair so the identical
    // reading works for CLV's own t-stat, not just unit P&L's.
    const confTxt = (s, confKey='unit_tstat_conf') => {
      if (!s || s[confKey] == null) return '—';
      const p = s[confKey];
      const word = p >= 97.5 ? 'very strong' : p >= 95 ? 'strong' : p >= 84 ? 'moderate' : p >= 70 ? 'weak' : 'noise';
      return `${p}% likely real · ${word}`;
    };
    const confClr = (s, confKey='unit_tstat_conf') => (!s || s[confKey] == null) ? '' :
      s[confKey] >= 95 ? 'pnl-pos' : s[confKey] < 70 ? 'pnl-neg' : '';
    // liveOnly rows (bank ROI) are blank for Shadowed AND Combined: shadow bets stake $0,
    // so a bank-% figure is only meaningful for real stakes (Combined mixes in the hypo).
    // One-line collapsed summary: CLV + units for each ledger.
    const _fmtS = (x, u, dp) => x == null ? '—' : (x > 0 ? '+' : '') + x + u;
    const lvsSummary = `Live ${_fmtS(L && L.avg_clv, 'c', 2)} CLV · ${_fmtS(L && L.total_units, 'u', 1)} | Shadowed ${_fmtS(S && S.avg_clv, 'c', 2)} CLV · ${_fmtS(S && S.total_units, 'u', 1)}`;
    const row = (label, get, cls, liveOnly=false) => `<tr>
      <td style="color:var(--muted);">${label}</td>
      <td class="num ${cls?cls(L):''}">${L&&L.n?get(L):'—'}</td>
      <td class="num ${!liveOnly&&cls?cls(S):''}" style="border-left:2px solid #58a6ff33;">${!liveOnly&&S&&S.n?get(S):'—'}</td>
      <td class="num ${!liveOnly&&cls?cls(C):''}">${!liveOnly&&C&&C.n?get(C):'—'}</td></tr>`;
    perfBodyHtml += `
      <details style="margin-bottom:12px;">
        <summary style="cursor:pointer;font-size:12px;color:var(--muted);user-select:none;font-weight:600;">
          Live vs Shadowed ledger <span style="font-weight:400;">— ${lvsSummary}</span>
        </summary>
        <table style="margin-top:6px;font-size:11px;width:100%;">
          <thead><tr><th></th><th class="num">Live</th>
            <th class="num" style="border-left:2px solid #58a6ff33;color:#58a6ff;">Shadowed (hypo)</th>
            <th class="num">Combined</th></tr></thead>
          <tbody>
            ${row('Bets (games)', s=>`${s.n} (${s.n_games})`)}
            ${row('Win rate', s=>`${s.win_rate}%`)}
            ${row('Avg CLV', s=>s.avg_clv!=null?`${s.avg_clv>0?'+':''}${s.avg_clv}c`:'—', s=>uClr(s.avg_clv))}
            ${row('Median CLV', s=>s.median_clv!=null?`${s.median_clv>0?'+':''}${s.median_clv}c`:'—', s=>uClr(s.median_clv))}
            ${row('CLV t-stat', s=>s.clv_tstat!=null?s.clv_tstat:'—')}
            ${row('↳ CLV chance real', s=>confTxt(s,'clv_tstat_conf'), s=>confClr(s,'clv_tstat_conf'))}
            ${row('CLV 95% CI', s=>ciTxt(s,'clv_ci95','c'))}
            ${row('Total units', s=>s.total_units!=null?`${s.total_units>0?'+':''}${s.total_units}u`:'—', s=>uClr(s.total_units))}
            ${row('Avg unit P&amp;L', s=>s.avg_units!=null?`${s.avg_units>0?'+':''}${s.avg_units}u`:'—', s=>uClr(s.avg_units))}
            ${row('ROI (of bank)', s=>s.roi_pct!=null?`${s.roi_pct>0?'+':''}${s.roi_pct}%`:'—', s=>uClr(s.roi_pct), true)}
            ${row('Unit t-stat', s=>s.unit_tstat!=null?s.unit_tstat:'—')}
            ${row('↳ chance real', confTxt, confClr)}
            ${row('Unit 95% CI', s=>ciTxt(s))}
          </tbody>
        </table>
        ${howTo(`Shadowed = parallel HYPOTHETICAL ledger: $0 real stake, excluded from every headline stat, but sized/tracked exactly like live (¼-Kelly, 3% per-bet + 15%/day caps). Unit t-stat &amp; 95% CI are game-clustered on flat-unit P&amp;L; CLV t-stat &amp; 95% CI run the identical test on Avg CLV instead (same-game bets share an outcome either way, so both cluster on it). "Chance it's real" = the t-stat translated to plain terms — the probability the true value is positive, not luck (95%+ = strong, under 70% = still basically noise); it rises only as the sample grows. Median CLV sits next to the average so one outsized line move (e.g. a late injury scratch) doesn't get mistaken for the typical bet's experience. Note: even a statistically real CLV is supporting evidence, not proof of a tradeable edge on its own — Total Bases had significant positive CLV and still lost money. If Shadowed's units/CLV beat Live, the band is costing edge; if worse, it's protecting you.`)}
      </details>`;
  }
  function pill(label, value, cls, sub) {
    const subHtml = sub ? `<div style="font-size:9px;color:var(--muted);margin-top:3px;line-height:1.25;font-weight:400;">${sub}</div>` : '';
    return `<div class="stat-pill"><div class="label">${label}</div><div class="value ${cls||''}">${value}</div>${subHtml}</div>`;
  }
  function na(v, fmt) { return v != null ? fmt(v) : '—'; }
  function uClass(v) { return v == null ? '' : v > 0 ? 'pnl-pos' : v < 0 ? 'pnl-neg' : 'pnl-neu'; }
  function sign(v)   { return v >= 0 ? '+' : ''; }
  function fmt$(v)   { return (v >= 0 ? '+$' : '-$') + Math.abs(v).toFixed(2); }

  const paperPnlClass = uClass(d.total_paper_pnl);

  // Win rate vs Kalshi-implied tells you if the model is beating the market
  let modelCallout = '—';
  if (d.win_rate != null && d.avg_kalshi_implied != null) {
    const diff = (d.win_rate - d.avg_kalshi_implied).toFixed(1);
    const cls  = diff >= 0 ? 'pnl-pos' : 'pnl-neg';
    modelCallout = `<span class="${cls}">${sign(diff)}${diff}%</span> vs market`;
  }

  const bankroll = d.kelly_bankroll || 1000;

  // Calibration penalty notice — list any buckets currently running at 0.5× stake
  const penalised = Object.entries(d.clv_multipliers || {})
    .filter(([, v]) => v < 1.0)
    .map(([k]) => k);
  const penaltyNote = penalised.length
    ? `<p style="font-size:11px;color:#e3a53a;padding:4px 0 8px;margin:0;">
        ⚠️ <strong>Calibration penalty active</strong> for: ${penalised.join(', ')}.
        Stake is 0.5× while realized win rate runs ≥5pp below the model's claimed rate (min ${""" + str(_CALIB_PENALTY_MIN_SAMPLE) + """} settled bets required).
       </p>`
    : '';

  // CLV source breakdown — shows how much of avg_clv is real vs proxy measurement
  const clvSrc = d.clv_by_source || {};
  const clvSrcRows = [
    { key: 'pin',       label: 'True Close (PIN)',  tip: 'Pre-close Pinnacle fetch fired — probability measured at the actual closing line. Most accurate.' },
    { key: 'pin_entry', label: 'Entry Snap (PIN)',  tip: 'Pinnacle probability captured at flag time, not close. CLV ≈ original detected edge — inflates the blended average.' },
    { key: 'kalshi',    label: 'Kalshi Drift',      tip: 'No Pinnacle reference — CLV measured from Kalshi bid/ask movement only. Noisier signal.' },
  ].filter(r => clvSrc[r.key]).map(r => {
    const s   = clvSrc[r.key];
    const cls = s.avg_clv > 0 ? 'pnl-pos' : s.avg_clv < 0 ? 'pnl-neg' : '';
    const isPinEntry = r.key === 'pin_entry';
    return `<tr>
      <td style="font-size:11px;padding:4px 10px;" title="${r.tip}">
        ${r.label}${isPinEntry ? ' <span style="color:#e3a53a;font-size:9px;">≈ entry edge, not CLV</span>' : ''}
      </td>
      <td class="num" style="font-size:11px;padding:4px 10px;color:var(--muted);">${s.count} bets</td>
      <td class="num" style="font-size:11px;padding:4px 10px;">
        <span class="${cls}">${s.avg_clv > 0 ? '+' : ''}${s.avg_clv}%</span>
      </td>
    </tr>`;
  }).join('');
  const clvBreakdown = clvSrcRows ? `
    <details style="margin:0 0 10px;border:1px solid var(--border);border-radius:6px;overflow:hidden;">
      <summary style="cursor:pointer;padding:6px 10px;background:#161b22;font-size:10px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;user-select:none;">
        Diagnostic: Value vs Pinnacle Close — cross-market, NOT true CLV (click to expand)
      </summary>
      <table style="width:100%;border-collapse:collapse;">
        <thead><tr>
          <th style="font-size:10px;color:var(--muted);text-transform:uppercase;padding:4px 10px;text-align:left;">Source</th>
          <th class="num" style="font-size:10px;color:var(--muted);text-transform:uppercase;padding:4px 10px;">Sample</th>
          <th class="num" style="font-size:10px;color:var(--muted);text-transform:uppercase;padding:4px 10px;" title="Closing Pinnacle prob − Kalshi entry price. How much better than Pinnacle's closing fair value you bought. Note: partly mechanical (you only bet when Kalshi < Pin). The true CLV metric is 'Avg CLV' (Kalshi's own line move).">Value vs Pin</th>
        </tr></thead>
        <tbody>${clvSrcRows}</tbody>
      </table>
    </details>` : '';

  // Edge health: color based on absolute value vs the 3% betting threshold,
  // not relative to all-time avg. Red = genuinely bad (below threshold or no data).
  const recentEdge    = d.recent_avg_edge;
  const allTimeEdge   = d.avg_edge;
  const edgeDrop      = (recentEdge != null && allTimeEdge != null) ? allTimeEdge - recentEdge : null;
  const recentEdgeCls = recentEdge == null ? 'pnl-neg'   // no data — bad
                      : recentEdge < 3.0   ? 'pnl-neg'   // below betting threshold — bad
                      : recentEdge < 4.5   ? 'pnl-neu'   // above threshold but soft — amber
                      :                      'pnl-pos';   // healthy — green
  const recentEdgeTip = recentEdge == null
    ? `No settled bets in last 14 days — edge may be gone`
    : `14d avg entry edge: +${recentEdge}% across ${d.recent_bet_count} settled bets. All-time: +${allTimeEdge}%. ${edgeDrop > 0 ? '▼ ' + edgeDrop.toFixed(1) + 'pp below avg' : '✓ on pace'}`;
  const recentEdgeVal = recentEdge != null
    ? `<span class="${recentEdgeCls}" title="${recentEdgeTip}">+${recentEdge}% <span style="font-size:9px;">(${d.recent_bet_count})</span></span>`
    : `<span class="pnl-neg" title="${recentEdgeTip}">—</span>`;

  // Days since last bet indicator
  const dsLast = d.days_since_last_bet;
  const lastBetCls = dsLast == null ? '' : dsLast >= 3 ? 'pnl-neg' : dsLast >= 1.5 ? 'pnl-neu' : 'pnl-pos';
  const lastBetVal = dsLast == null ? '—'
    : dsLast < 1    ? `<span class="${lastBetCls}">Today</span>`
    : dsLast < 2    ? `<span class="${lastBetCls}">${dsLast.toFixed(1)}d ago</span>`
    :                 `<span class="${lastBetCls}">${Math.round(dsLast)}d ago</span>`;

  document.getElementById('perf-stats').innerHTML = `
    <div class="stat-row">
      ${pill('Tracked', d.total_bets)}
      ${pill('Won', d.won, 'pnl-pos')}
      ${pill('Lost', d.lost, 'pnl-neg')}
      ${pill('Open', d.open, 'pnl-neu')}
      ${pill('Win Rate', na(d.win_rate, v => v + '%'), '', 'how often our bets won')}
      ${pill('True Alpha', d.avg_true_alpha != null ? `<span class="${d.avg_true_alpha >= 0 ? 'pnl-pos' : 'pnl-neg'}" title="Avg Kalshi close vs. entry price (side-aware), n=${d.true_alpha_n}. This is the confirmed alpha — did Kalshi's own line move toward us after we bet? Entry Discount (below) is only the predicted mispricing vs. Pinnacle at bet time, never confirmed.">${d.avg_true_alpha > 0 ? '+' : ''}${d.avg_true_alpha}pp</span>` : '—', '', 'realized Kalshi-only price move, entry to close — the confirmed alpha')}
      ${pill('Entry Discount', d.avg_entry_discount != null ? `<span class="${d.avg_entry_discount >= 0 ? 'pnl-pos' : 'pnl-neg'}" title="Avg (Pinnacle fair value − Kalshi entry) at time of bet. This is the PREDICTED mispricing vs. the sharp line — not confirmed by what happened after. See True Alpha for the realized number.">${d.avg_entry_discount > 0 ? '+' : ''}${d.avg_entry_discount}pp</span>` : '—', '', 'how underpriced our bets looked vs. the sharp line at entry (predicted, not confirmed)')}
      ${pill('Last Bet', lastBetVal)}
      ${pill('Paper P&amp;L', d.total_paper_pnl != null ? `<span class="${paperPnlClass}">${fmt$(d.total_paper_pnl)}</span>` : '—', '', d.paper_roi_pct != null ? `${sign(d.paper_roi_pct)}${d.paper_roi_pct.toFixed(2)}% of start bank` : '')}
    </div>
    ${clvBreakdown}
    ${penaltyNote}
    ${howTo(`Dollar P&amp;L is on the <strong>stakes actually placed</strong> (quarter-Kelly sizing, capped at 3% per bet) — the paper account's real result.
      CLV-penalised types run at 0.5× until their closing-line value stabilises.
      Sizing barely moves returns here (same bets staked flat earn about the same); judge the edge by Flat Units and CLV.`)}
    ${d.corrupted_excluded ? `<p style="font-size:11px;color:var(--muted);padding-bottom:10px;"><span style="color:#8b949e;">⚠ ${d.corrupted_excluded} bets excluded from all stats (wrong Pinnacle reference — UTC/ET date collision, fixed May 2026). Shown as <strong>BAD REF</strong> in the history table.</span></p>` : ''}`;

  // By-type breakdown table
  const PROP_LABELS = new Set(['Strikeouts (K)', 'Hits', 'Total Bases', 'RBIs', 'MLB Props', 'NBA Points', 'NBA Rebounds', 'NBA Assists', 'NBA Threes', 'NBA PRA', 'NBA Points (Off-Line)', 'NBA Rebounds (Off-Line)', 'NBA Assists (Off-Line)', 'NBA Threes (Off-Line)', 'NBA PRA (Off-Line)', 'NHL Saves', 'NHL Saves (Retail)', 'NFL Pass Yards', 'NFL Rush Yards', 'NFL Reception Yards', 'NFL Receptions', 'NFL Pass TDs', 'NFL Pass Yards (Retail)', 'NFL Rush Yards (Retail)', 'NFL Reception Yards (Retail)', 'NFL Receptions (Retail)', 'NFL Pass TDs (Retail)']);
  const TYPE_ORDER  = ['MLB Total', 'MLB Spread', 'Strikeouts (K)', 'Pitcher Outs (Whole-Inning)', 'Pitcher Outs (Other Lines)', 'Hits', 'Total Bases', 'RBIs', 'MLB Props', 'NBA Points', 'NBA Rebounds', 'NBA Assists', 'NBA Threes', 'NBA PRA', 'NBA Points (Off-Line)', 'NBA Rebounds (Off-Line)', 'NBA Assists (Off-Line)', 'NBA Threes (Off-Line)', 'NBA PRA (Off-Line)', 'NHL Saves', 'NHL Saves (Retail)', 'WNBA Total', 'WNBA Spread', 'NFL Moneyline', 'NFL Spread', 'NFL Total', 'NFL Pass Yards', 'NFL Rush Yards', 'NFL Reception Yards', 'NFL Receptions', 'NFL Pass TDs', 'NCAAF Moneyline', 'NCAAF Spread', 'NCAAF Total', 'La Liga Moneyline', 'La Liga Total', 'La Liga BTTS', 'La Liga Corners', 'EPL Moneyline', 'EPL Total', 'EPL BTTS', 'EPL Corners', 'MLS Moneyline', 'MLS Total', 'MLS BTTS', 'Argentina Moneyline', 'Argentina Total', 'Argentina BTTS', 'Brazil Moneyline', 'Brazil Total', 'Brazil BTTS', 'Liga MX Moneyline', 'Liga MX Total', 'Liga MX BTTS', 'Brazil B Moneyline', 'Brazil B Total', 'Brazil B BTTS', 'Sudamericana Moneyline', 'Sudamericana Total', 'Sudamericana BTTS', 'Chile Moneyline', 'Chile Total', 'Chile BTTS', 'ATP Moneyline', 'WTA Moneyline', 'NFL Pass Yards (Retail)', 'NFL Rush Yards (Retail)', 'NFL Reception Yards (Retail)', 'NFL Receptions (Retail)', 'NFL Pass TDs (Retail)'];
  // Markets no longer scanned — settled record frozen & still shown, but tagged
  // so it's clear no new bets are being placed. Total Bases terminated 2026-07-23.
  const TERMINATED_LABELS = new Set(['Total Bases']);
  if (d.by_type && d.by_type.length) {
    const sorted = [...d.by_type].sort((a, b) => {
      // NBA shadow rows ("NBA Points (shadow)") sort by their base label so they sit
      // with the other NBA/prop rows instead of falling to the bottom (-1 -> 99).
      const _ord = l => TYPE_ORDER.indexOf(/^NBA /.test(l) ? l.replace(' (shadow)', '') : l);
      const ai = _ord(a.label); const bi = _ord(b.label);
      return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
    });
    const rowHtml = t => {
      const insuf  = t.insufficient_data;
      const isProp = PROP_LABELS.has(t.label);
      const isShadowRow = t.shadow === true;
      const wrCls  = insuf || t.win_rate == null ? '' : 'pnl-pos';
      const wrCell = insuf
        ? `<span class="insufficient-data" title="Need 20+ settled bets for reliable stats">Insufficient data (${t.sample_size})</span>`
        : t.win_rate != null ? `<span class="${wrCls}">${t.win_rate}%</span>` : '—';
      // Expected win rate = avg model-implied win prob for this type
      const ewr    = t.expected_win_rate;
      const expCell = ewr != null
        ? `<span style="color:var(--muted);" title="Average Kalshi-implied win probability — the price paid, i.e. break-even.">${ewr}%</span>`
        : '—';
      // Significance sub-line under a value: game-clustered t-stat turned into plain words.
      // Under 20 bets nothing is called anything ("too early"), however good the number looks.
      const sigSub = (conf, tstat, n, ci, unit) => {
        if (conf == null || n == null) return '';
        const ciTxt = ci ? ' 95% CI [' + ci[0] + unit + ', ' + ci[1] + unit + '].' : '';
        if (n < 20) return `<div style="font-size:9px;color:var(--muted);" title="Only ${n} bets — too few to call signal or noise.${ciTxt}">too early (n=${n})</div>`;
        const word = conf >= 97.5 ? 'very likely real' : conf >= 95 ? 'likely real' : conf >= 84 ? 'leaning +' : conf <= 2.5 ? 'very likely negative' : conf <= 5 ? 'likely negative' : conf <= 16 ? 'leaning \u2212' : 'unproven';
        const clr = conf >= 95 ? 'var(--green, #3fb950)' : conf <= 5 ? 'var(--red, #f85149)' : 'var(--muted)';
        return `<div style="font-size:9px;color:${clr};white-space:nowrap;" title="Game-clustered t=${tstat}; ${conf}% chance the true value is above zero.${ciTxt}">${word}</div>`;
      };
      // Average true CLV per market (Kalshi quote-midpoint move, entry -> last tight quote
      // before game start, side-aware, cents). Computed server-side from _true_clv
      // (never the Pinnacle-mixed field).
      const clvV = t.avg_clv;
      const clvCell = clvV != null
        ? `<span class="${clvV > 0 ? 'pnl-pos' : clvV < 0 ? 'pnl-neg' : ''}" style="${insuf ? 'opacity:0.65;' : ''}" title="Average closing-line value over ${t.clv_n != null ? t.clv_n : t.sample_size} of ${t.sample_size} settled bets: how far the quote MIDPOINT moved from our entry to the last tight quote before game start, in cents (side-aware). Positive = the market moved toward our side after we bet. Old ask-vs-ask figure (inflated by closing-spread widening): ${t.avg_clv_incl_spread != null ? (t.avg_clv_incl_spread > 0 ? '+' : '') + t.avg_clv_incl_spread + 'c' : 'n/a'}.${insuf ? ' Small sample - treat as noise.' : ''}">${clvV > 0 ? '+' : ''}${clvV.toFixed(2)}&cent;</span>${sigSub(t.clv_conf, t.clv_tstat, t.clv_n, t.clv_ci95, 'c')}`
        : '—';
      // Calibration: realized win rate minus the win prob the model CLAIMED at entry.
      // Negative = overconfident (the Total Bases failure mode). Colored only once the
      // gap is itself statistically distinguishable from zero (|t| >= 2, n >= 20).
      const calG = t.calib_gap_pp, calN = t.calib_n || 0;
      const calSig = calG != null && calN >= 20 && t.calib_tstat != null && Math.abs(t.calib_tstat) >= 2;
      const calCell = calG != null
        ? `<span class="${calSig ? (calG > 0 ? 'pnl-pos' : 'pnl-neg') : ''}" style="${calN < 20 ? 'opacity:0.65;' : ''}" title="Realized win rate minus the win probability the model claimed at entry (avg claimed ${t.claimed_win_rate}%), over ${calN} bets. Negative = the model was overconfident. Game-clustered t=${t.calib_tstat != null ? t.calib_tstat : 'n/a'}; colored only when |t| is at least 2.">${calG > 0 ? '+' : ''}${calG.toFixed(1)}pp</span><div style="font-size:9px;color:var(--muted);">${calN < 20 ? 'too early (n=' + calN + ')' : 'claimed ' + t.claimed_win_rate + '%'}</div>`
        : '—';
      const shadowRowBadge = isShadowRow
        ? ` <span style="font-size:9px;font-weight:700;color:#58a6ff;background:rgba(88,166,255,0.10);border:1px solid rgba(88,166,255,0.3);border-radius:3px;padding:1px 4px;vertical-align:middle;" title="Hypothetical — $0 real stake, excluded from headline stats">SHADOW</span>`
        : '';
      const terminatedBadge = TERMINATED_LABELS.has(t.label)
        ? ` <span style="font-size:9px;font-weight:700;color:#f85149;background:rgba(248,81,73,0.10);border:1px solid rgba(248,81,73,0.35);border-radius:3px;padding:1px 4px;vertical-align:middle;" title="Terminated 2026-07-23 — no longer scanned or bet. Settled record frozen for reference.">⛔ TERMINATED</span>`
        : '';
      const mixNote = (t.n_live > 0 && t.n_shadow > 0)
        ? `<div style="font-size:9px;color:var(--muted);font-weight:400;" title="Record, CLV, calibration and units pool all ${t.n_live + t.n_shadow} settled bets. The ${t.n_shadow} earlier ones were shadow ($0 stake); only the ${t.n_live} live ones carry dollar P&amp;L.">${t.n_live} live &middot; ${t.n_shadow} shadow</div>`
        : '';
      const labelCell = `<div><span style="font-weight:600;${TERMINATED_LABELS.has(t.label) ? 'opacity:0.65;' : ''}">${t.label}</span>${shadowRowBadge}${terminatedBadge}</div>${mixNote}`;
      // Actual dollar P&L on the stakes really placed. Shadow rows stake $0, so they show
      // a dash (their hypothetical result is in Total Units).
      const hypPre = isShadowRow ? 'HYPOTHETICAL — ' : '';
      const pnlD = t.pnl_dollars;
      const isMixed = t.n_live > 0 && t.n_shadow > 0;   // merged off-line row: live bets + shadow history
      const kellyCell = isMixed && t.kelly_dollars != null
        ? `<span class="${t.kelly_dollars > 0 ? 'pnl-pos' : t.kelly_dollars < 0 ? 'pnl-neg' : ''}" title="AS IF EVERY BET HAD BEEN LIVE from day one: quarter-Kelly (3% cap) on a fixed $1,000 bankroll, summed over all ${t.n_live + t.n_shadow} settled bets (shadow history included). Hypothetical: nothing in the settled record or the real paper balance was changed.">${t.kelly_dollars >= 0 ? '+$' : '-$'}${Math.abs(t.kelly_dollars).toFixed(2)}</span><div style="font-size:9px;color:var(--muted);white-space:nowrap;" title="Dollar P&amp;L on the ${t.n_live} bet(s) actually staked since going live (paper account).">real ${pnlD != null ? (pnlD >= 0 ? '+$' : '-$') + Math.abs(pnlD).toFixed(2) : '—'} (${t.n_live})</div>`
        : isShadowRow
        ? '<span style="color:var(--muted);" title="Shadow market: $0 real stake, so no dollar P&amp;L. See Total Units for the hypothetical result.">—</span>'
        : pnlD != null
          ? `<span class="${pnlD > 0 ? 'pnl-pos' : pnlD < 0 ? 'pnl-neg' : ''}" title="Actual dollar P&amp;L on the stakes really placed (paper account).">${pnlD >= 0 ? '+$' : '-$'}${Math.abs(pnlD).toFixed(2)}</span>`
          : '—';
      const tu     = t.total_units != null ? t.total_units : null;
      const tuCls  = tu == null ? '' : tu > 0 ? 'pnl-pos' : tu < 0 ? 'pnl-neg' : '';
      const unitsCell = tu != null
        ? `<span class="${tuCls}" title="${hypPre}Total flat units — net profit if you'd staked $1 on every bet.">${sign(tu)}${tu.toFixed(2)}u</span>${sigSub(t.unit_conf, t.unit_tstat, t.sample_size, t.unit_ci95, 'u')}`
        : '—';
      return `<tr style="${isShadowRow ? 'opacity:0.8;' : ''}">
        <td>${labelCell}</td>
        <td class="num pnl-pos">${t.won}</td>
        <td class="num pnl-neg">${t.lost}</td>
        <td class="num">${wrCell}</td>
        <td class="num">${expCell}</td>
        <td class="num">${clvCell}</td>
        <td class="num">${calCell}</td>
        <td class="num">${kellyCell}</td>
        <td class="num">${unitsCell}</td>
      </tr>`;
    };
    // Shadow rows split into their own collapsed section — $0-stake hypothetical
    // types were piling up inline (one row per shadow market: NFL, NCAAF,
    // La Liga/EPL Corners, etc.) and crowding out the live breakdown that
    // actually matters. Collapsed by default; count shown in the summary so
    // it's still obvious how many are tucked away.
    // NBA is the main priority, so it gets its own section — every NBA row
    // (live AND shadow) together, never tucked into the collapsed shadow
    // block. Everything else (MLB, NFL, WNBA, soccer, ...) goes in "Other
    // Markets", with that section's shadow rows still collapsed.
    const isNbaType   = t => t.label.startsWith('NBA ');
    const nbaTypes    = sorted.filter(isNbaType);
    const otherTypes  = sorted.filter(t => !isNbaType(t));
    const liveTypes   = otherTypes.filter(t => t.shadow !== true);
    const shadowTypes = otherTypes.filter(t => t.shadow === true);
    const theadHtml = `<thead><tr>
          <th>Market Type</th><th class="num">Won</th><th class="num">Lost</th>
          <th class="num">Win Rate</th>
          <th class="num" title="Average Kalshi-implied win probability for this market type — the price you paid, i.e. the break-even win rate. Win Rate ABOVE this = beating the market price you paid (what drives flat units); below = losing to the price.">Expected</th>
          <th class="num" title="Average closing-line value for this market type: how far Kalshi's quote MIDPOINT moved from our entry to the last tight quote before game start, in cents (side-aware). Positive = the market moved toward us after we bet. Mid-to-mid so a widening closing spread doesn't count as movement (restated 2026-11-01; hover a value for the old ask-vs-ask figure). Kalshi vs Kalshi, not the Pinnacle comparison.">Avg CLV</th>
          <th class="num" title="Calibration: realized win rate minus the win probability the model claimed at entry. Negative = overconfident. Colored only when the gap is statistically distinguishable from zero (game-clustered |t| at least 2, 20+ bets). This is the check that exposed Total Bases, whose CLV looked fine.">Calib</th>
          <th class="num" title="Actual dollar P&amp;L per market on the stakes really placed (paper account). Shadow markets stake $0 and show a dash.">P&amp;L ($)</th>
          <th class="num" title="Total flat units — net profit per market type if you'd staked $1 on every bet. Bet-size-agnostic pick quality.">Total Units</th>
        </tr></thead>`;
    // Exact-line vs off-line NBA props. Off-line = priced by the count model off Pinnacle's
    // posted line (fair_band.rungs > 0). Differences are cluster-bootstrapped over games.
    const nbaCompareHtml = (nc) => {
      if (!nc || !nc.exact || !nc.offline || !nc.exact.n || !nc.offline.n) return '';
      const E = nc.exact, O = nc.offline;
      const sg = (v, dp = 2, u = '') => v == null ? '—' : (v > 0 ? '+' : '') + v.toFixed(dp) + u;
      const cls = v => v == null ? '' : v > 0 ? 'pnl-pos' : v < 0 ? 'pnl-neg' : '';
      const diffCell = (df, dp, u, scale = 1) => {
        if (!df) return '<span style="color:var(--muted);">—</span>';
        const lo = df.ci95[0] * scale, hi = df.ci95[1] * scale, v = df.diff * scale;
        const excl0 = (lo > 0 && hi > 0) || (lo < 0 && hi < 0);
        return `<span class="${excl0 ? cls(v) : ''}" title="Off-line minus exact. Cluster bootstrap over games: ${df.p_better}% of resamples had off-line ahead. Colored only when the 95% interval excludes zero.">${sg(v, dp, u)}</span><div style="font-size:9px;color:var(--muted);white-space:nowrap;">[${sg(lo, dp, u)}, ${sg(hi, dp, u)}] · ${df.p_better}% off-line ahead</div>`;
      };
      const sub = (conf, tstat, n) => {
        if (conf == null) return '';
        if (n < 20) return `<div style="font-size:9px;color:var(--muted);">too early (n=${n})</div>`;
        const w = conf >= 97.5 ? 'very likely real' : conf >= 95 ? 'likely real' : conf >= 84 ? 'leaning +' : conf <= 5 ? 'likely negative' : 'unproven';
        return `<div style="font-size:9px;color:${conf >= 95 ? 'var(--green)' : conf <= 5 ? 'var(--red)' : 'var(--muted)'};" title="Game-clustered t=${tstat}">${w}</div>`;
      };
      const tr = (label, e, o, d, tip) => `<tr><td style="color:var(--muted);" ${tip ? `title="${tip}"` : ''}>${label}</td><td class="num">${e}</td><td class="num">${o}</td><td class="num">${d}</td></tr>`;
      const calTxt = g => g.calib_gap_pp == null ? '—' : `<span class="${Math.abs(g.calib_tstat || 0) >= 2 && g.calib_n >= 20 ? cls(g.calib_gap_pp) : ''}">${sg(g.calib_gap_pp, 1, 'pp')}</span><div style="font-size:9px;color:var(--muted);">claimed ${g.claimed_win_rate}%</div>`;
      const ssRow = (lab, key) => {
        const e = nc.spread_split.exact[key], o = nc.spread_split.offline[key];
        const cell = g => !g || !g.n ? '<td class="num" colspan="3" style="color:var(--muted);">—</td>'
          : `<td class="num">${g.n}</td><td class="num"><span class="${cls(g.avg_clv)}">${sg(g.avg_clv, 2, 'c')}</span>${sub(g.clv_conf, g.clv_tstat, g.clv_n)}</td><td class="num"><span class="${cls(g.total_units)}">${sg(g.total_units, 1, 'u')}</span><div style="font-size:9px;color:var(--muted);">${sg(g.avg_units, 2)}/bet</div></td>`;
        return `<tr><td style="color:var(--muted);">${lab}</td>${cell(e)}<td style="border-left:2px solid #58a6ff33;"></td>${cell(o)}</tr>`;
      };
      const td = nc.tight_diff || {};
      return `
      <details open style="margin:0 0 14px;">
        <summary style="cursor:pointer;font-size:12px;color:var(--muted);user-select:none;font-weight:600;">
          Exact line vs Off-line <span style="font-weight:400;">— does pricing off Pinnacle's posted line add or cost edge? (game-clustered; all NBA props, shadow + live)</span>
        </summary>
        <table style="margin-top:6px;font-size:11px;width:100%;">
          <thead><tr><th></th><th class="num">Exact line</th><th class="num" style="border-left:2px solid #58a6ff33;color:#58a6ff;">Off-line</th><th class="num">Off-line − Exact</th></tr></thead>
          <tbody>
            ${tr('Bets (games)', `${E.n} (${E.n_games})`, `${O.n} (${O.n_games})`, '')}
            ${tr('Win rate', `${E.win_rate}%<div style="font-size:9px;color:var(--muted);">paid ${E.kalshi_implied}%</div>`, `${O.win_rate}%<div style="font-size:9px;color:var(--muted);">paid ${O.kalshi_implied}%</div>`, diffCell(nc.diff.win, 1, 'pp', 100), 'Realized win rate; the small line is the break-even rate implied by the prices paid.')}
            ${tr('Calibration gap', calTxt(E), calTxt(O), '', 'Realized win rate minus the win probability the model claimed at entry. Negative = overconfident.')}
            ${tr('Avg CLV', `<span class="${cls(E.avg_clv)}">${sg(E.avg_clv, 2, 'c')}</span>${sub(E.clv_conf, E.clv_tstat, E.clv_n)}`, `<span class="${cls(O.avg_clv)}">${sg(O.avg_clv, 2, 'c')}</span>${sub(O.clv_conf, O.clv_tstat, O.clv_n)}`, diffCell(nc.diff.clv, 2, 'c'), 'Mid-to-mid Kalshi quote move, entry to last tight quote before game start.')}
            ${tr('Total units', `<span class="${cls(E.total_units)}">${sg(E.total_units, 1, 'u')}</span>`, `<span class="${cls(O.total_units)}">${sg(O.total_units, 1, 'u')}</span>`, '')}
            ${tr('Avg unit P&amp;L', `<span class="${cls(E.avg_units)}">${sg(E.avg_units, 3)}</span>${sub(E.unit_conf, E.unit_tstat, E.n)}`, `<span class="${cls(O.avg_units)}">${sg(O.avg_units, 3)}</span>${sub(O.unit_conf, O.unit_tstat, O.n)}`, diffCell(nc.diff.units, 3, ''))}
            ${tr('Median entry spread', E.median_spread_c != null ? E.median_spread_c + 'c' : '—', O.median_spread_c != null ? O.median_spread_c + 'c' : '—', '', 'Cents between the price we paid and the side-adjusted quote midpoint at entry.')}
          </tbody>
        </table>
        <div style="margin:10px 0 2px;font-size:11px;color:var(--muted);font-weight:600;">Same comparison split by entry spread (${nc.spread_cut_c}c cut) — is the off-line CLV only showing up where we pay a wide spread?</div>
        <table style="font-size:11px;width:100%;">
          <thead><tr><th></th><th class="num" colspan="3">Exact line (n · CLV · units)</th><th style="border-left:2px solid #58a6ff33;"></th><th class="num" colspan="3" style="color:#58a6ff;">Off-line (n · CLV · units)</th></tr></thead>
          <tbody>
            ${ssRow('Tight (≤ ' + nc.spread_cut_c + 'c)', 'tight')}
            ${ssRow('Wide (> ' + nc.spread_cut_c + 'c)', 'wide')}
          </tbody>
        </table>
        ${td.clv ? `<div style="margin-top:8px;font-size:11px;display:flex;gap:28px;flex-wrap:wrap;align-items:flex-start;"><div style="color:var(--muted);font-weight:600;">Tight spreads only,<br>off-line minus exact</div><div>CLV<br>${diffCell(td.clv, 2, 'c')}</div><div>Units per bet<br>${diffCell(td.units, 3, '')}</div></div>` : ''}
        ${howTo(`Off-line = priced by the count model off Pinnacle's posted line. The exact/off-line split and the spread cut are post-hoc cuts of one small sample: trust the CLV rows before the units rows, and read nothing into a cell under ~20 bets. Units are noisy because off-line bets skew to lower probabilities.`)}
      </details>`;
    };
    const NBA_ICON = `<img src="https://a.espncdn.com/i/teamlogos/leagues/500/nba.png" alt="NBA" onerror="this.replaceWith(document.createTextNode('🏀'))" style="width:20px;height:20px;object-fit:contain;vertical-align:middle;">`;
    const sectionTitle = (inner) => `<div style="display:flex;align-items:center;gap:8px;font-size:13px;font-weight:700;color:var(--text);margin:6px 0 6px;">${inner}</div>`;
    if (nbaTypes.length) {
      perfBodyHtml += `
      ${sectionTitle(`${NBA_ICON}<span>NBA Markets</span>`)}
      ${(() => {
        const mx = nbaTypes.filter(t => t.n_live > 0 && t.n_shadow > 0);
        if (!mx.length) return '';
        const hyp = mx.reduce((a, t) => a + (t.kelly_dollars || 0), 0);
        const real = mx.reduce((a, t) => a + (t.pnl_dollars || 0), 0);
        const nl = mx.reduce((a, t) => a + t.n_live, 0), ns = mx.reduce((a, t) => a + t.n_shadow, 0);
        const f = v => (v >= 0 ? '+$' : '-$') + Math.abs(v).toFixed(2);
        return `<div style="font-size:11px;color:var(--muted);margin:-2px 0 6px;" title="Off-line rows only. 'As if live' = quarter-Kelly (3% cap) on a fixed $1,000 bankroll over every settled off-line bet, shadow history included; it is a what-if and changes nothing in the real record. 'Real' = dollars actually staked since off-line went live (2026-11-20).">Off-line, as if always live: <span class="${hyp >= 0 ? 'pnl-pos' : 'pnl-neg'}" style="font-weight:700;">${f(hyp)}</span> over ${nl + ns} bets &middot; real so far: <span class="${real >= 0 ? 'pnl-pos' : 'pnl-neg'}">${f(real)}</span> over ${nl} live (small sample)</div>`;
      })()}
      <table style="margin-bottom:14px;">
        ${theadHtml}
        <tbody>${nbaTypes.map(rowHtml).join('')}</tbody>
      </table>`;
      perfBodyHtml += nbaCompareHtml(d.nba_compare);
    }
    // Other Markets starts collapsed (NBA is the priority); the summary carries the
    // live-book totals so it's still readable without opening it.
    if (liveTypes.length || shadowTypes.length) {
      const _lb  = liveTypes.reduce((n, t) => n + t.won + t.lost, 0);
      const _lp  = liveTypes.reduce((n, t) => n + (t.pnl_dollars || 0), 0);
      const _lu  = liveTypes.reduce((n, t) => n + (t.total_units || 0), 0);
      const _pS  = (v, dp, pre, suf) => (v >= 0 ? '+' : '-') + pre + Math.abs(v).toFixed(dp) + suf;
      perfBodyHtml += `<details style="margin-bottom:12px;">
        <summary style="cursor:pointer;user-select:none;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font-size:13px;font-weight:700;color:var(--text);margin:6px 0;">
          <span>Other Markets</span>
          <span style="font-size:11px;font-weight:400;color:var(--muted);">${liveTypes.length} live · ${shadowTypes.length} shadow markets · ${_lb} settled live bets · <span class="${_lp >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_pS(_lp, 2, '$', '')}</span> · <span class="${_lu >= 0 ? 'pnl-pos' : 'pnl-neg'}">${_pS(_lu, 1, '', 'u')}</span></span>
        </summary>`;
    }
    if (liveTypes.length) {
      perfBodyHtml += `
      <table style="margin-bottom:8px;">
        ${theadHtml}
        <tbody>${liveTypes.map(rowHtml).join('')}</tbody>
      </table>`;
    }
    if (shadowTypes.length) {
      perfBodyHtml += `
      <details style="margin-bottom:12px;">
        <summary style="cursor:pointer;font-size:12px;font-weight:600;color:var(--muted);user-select:none;padding:4px 0;list-style:none;display:flex;align-items:center;gap:6px;">
          <span style="font-size:10px;">▶</span> Shadow markets (${shadowTypes.length})
          <span style="font-size:10px;font-weight:400;">— $0-stake, excluded from headline stats</span>
        </summary>
        <table style="margin-top:4px;">
          ${theadHtml}
          <tbody>${shadowTypes.map(rowHtml).join('')}</tbody>
        </table>
      </details>`;
    }
    if (liveTypes.length || shadowTypes.length) perfBodyHtml += `</details>`;
  }

  // ── Alpha section ────────────────────────────────────────────────────────
  if (d.avg_true_alpha != null || d.avg_entry_discount != null) {
    const trueAlpha = d.avg_true_alpha;
    const taSign    = trueAlpha != null && trueAlpha > 0 ? '+' : '';
    const taCls     = trueAlpha != null ? (trueAlpha >= 0 ? 'pnl-pos' : 'pnl-neg') : '';
    const entryDisc = d.avg_entry_discount;
    const edSign    = entryDisc != null && entryDisc > 0 ? '+' : '';
    const edCls     = entryDisc != null ? (entryDisc >= 0 ? 'pnl-pos' : 'pnl-neg') : '';
    perfBodyHtml += `
      <details style="margin-bottom:12px;" open>
        <summary style="cursor:pointer;font-size:13px;font-weight:600;color:var(--fg);user-select:none;padding:6px 0;list-style:none;display:flex;align-items:center;gap:8px;">
          <span style="font-size:10px;color:var(--muted);">▶</span> Model Alpha
          <span style="font-size:11px;font-weight:400;color:var(--muted);margin-left:4px;">
            True Alpha <span class="${taCls}">${trueAlpha != null ? taSign + trueAlpha + 'pp' : '—'}</span>
          </span>
        </summary>
        <div style="font-size:11px;color:var(--muted);margin:4px 0 8px;line-height:1.5;">
          <strong style="color:var(--fg);">True Alpha</strong> = Kalshi closing price − Kalshi entry price (side-aware), n=${d.true_alpha_n || 0}. Did Kalshi's own line move toward us after we bet? This is the confirmed, realized alpha.<br>
          <strong style="color:var(--fg);">Entry Discount</strong> = Pinnacle fair value − Kalshi entry price (<span class="${edCls}">${entryDisc != null ? edSign + entryDisc + 'pp' : '—'}</span>). This is only the predicted mispricing at bet time — it assumes Pinnacle was right and is never confirmed by what actually happened.
        </div>
      </details>`;
  }

  // ── Data-quality audit table ─────────────────────────────────────────────
  if (d.source_audit && d.source_audit.length) {
    const hasWarn = d.source_audit.some(r => r.warn);
    const auditRows = d.source_audit.map(r => {
      const cls  = r.warn ? 'pnl-neg' : 'pnl-pos';
      const flag = r.warn ? ' ⚠' : '';
      return `<tr>
        <td style="font-family:monospace;font-size:11px;">${r.key}${flag}</td>
        <td class="num">${r.wins}/${r.total}</td>
        <td class="num"><span class="${cls}">${r.win_pct}%</span></td>
      </tr>`;
    }).join('');
    const headerCls = hasWarn ? 'pnl-neg' : '';
    perfBodyHtml += `
      <details style="margin-bottom:12px;">
        <summary style="cursor:pointer;font-size:12px;color:var(--muted);user-select:none;">
          <span class="${headerCls}">Data-quality audit${hasWarn ? ' ⚠ — one or more buckets below 38% win rate' : ''}</span>
        </summary>
        <table style="margin-top:6px;font-size:11px;">
          <thead><tr>
            <th>Bucket (type/clv_source)</th>
            <th class="num">W/L</th>
            <th class="num">Win Rate</th>
          </tr></thead>
          <tbody>${auditRows}</tbody>
        </table>
        <p style="font-size:10px;color:var(--muted);margin:4px 0 0;">
          &lt;38% win rate with N≥10 suggests the reference price for that bucket was wrong (wrong game, stale odds, or line mismatch). Investigate before trusting CLV for that bucket.
        </p>
      </details>`;
  }

  if (!d.bets.length) {
    perfBodyHtml += '<div class="empty">No bets tracked yet — edges appear after the next scan.</div>';
    _setHTML('perf-body', perfBodyHtml);
    return;
  }

  const PERF_PREVIEW = 15;
  // Sort newest-first so most recent action is immediately visible
  const sortedBets   = [...d.bets].sort((a, b) => (b.flagged_at || '').localeCompare(a.flagged_at || ''));
  const allPerfBets  = sortedBets.filter(b => b.clv_source !== 'corrupted_utc');
  const corruptBets  = sortedBets.filter(b => b.clv_source === 'corrupted_utc');
  const showAllPerf  = window._perfShowAll || false;
  const visiblePerf  = showAllPerf ? allPerfBets : allPerfBets.slice(0, PERF_PREVIEW);

  const renderPerfRow = (b) => {
    const now = Date.now();
    const gameStartMs = b.game_time ? new Date(b.game_time).getTime() : null;
    const isLive = b.status === 'open' && gameStartMs != null && now >= gameStartMs;
    const rClass = b.status === 'won' ? 'result-won' : b.status === 'lost' ? 'result-lost' : 'result-open';
    const rLabel = b.status === 'won' ? '✓ WON' : b.status === 'lost' ? '✗ LOST'
      : b.status === 'void' ? '<span style="color:var(--muted);font-weight:600;" title="Kalshi voided this market (e.g. player scratch / no plate appearance) — settled at fair price, no P&amp;L">↩ VOID</span>'
      : isLive ? '<span style="color:#ff4444;font-weight:600;animation:pulse 1.5s infinite;">● LIVE</span>'
      : '…';
    // Kelly bet size as % of bankroll (dollar amount in tooltip)
    // Actual stake and dollar P&L (paper account). Shadow bets stake $0; their
    // hypothetical flat-unit result is shown muted so the outcome is still visible.
    const unitTxt = b.unit_pnl != null ? `${sign(b.unit_pnl)}${b.unit_pnl.toFixed(2)}u` : null;
    const kBet   = b.shadow
      ? `<span style="color:var(--muted);font-size:11px;" title="Shadow market — no real stake">$0</span>`
      : b.paper_stake != null && b.paper_stake > 0
        ? `<span class="kelly-val" title="Stake placed${b.clv_mult_applied < 1 ? ' — calibration penalty 0.5×' : ''}">$${b.paper_stake.toFixed(2)}</span>`
        : '<span class="kelly-na">—</span>';
    const kPnl   = b.shadow
      ? (unitTxt && b.status !== 'open'
          ? `<span style="color:var(--muted);font-size:11px;" title="HYPOTHETICAL flat-unit result (shadow market, $0 real stake)">${unitTxt}</span>`
          : '<span class="pnl-neu">—</span>')
      : b.paper_pnl != null
        ? `<span class="${uClass(b.paper_pnl)}" title="Actual dollar P&amp;L on the stake placed${unitTxt ? ' · ' + unitTxt + ' (flat units)' : ''}">${fmt$(b.paper_pnl)}</span>`
        : b.status === 'open' && b.paper_stake > 0
          ? `<span class="pnl-neu">open</span>`
          : '<span class="pnl-neu">—</span>';
    const ts = fmtDate(b.flagged_at);
    // Game time — parse ticker start time if stored, otherwise derive from ticker
    const gameTimeIso = b.game_time || null;
    const gameTimeCell = gameTimeIso
      ? (() => { const d = new Date(gameTimeIso); return `<span style="font-size:10px;color:var(--muted);" title="${d.toLocaleString()}">${d.toLocaleDateString('en-US',{month:'short',day:'numeric'})} ${d.toLocaleTimeString('en-US',{hour:'numeric',minute:'2-digit',timeZoneName:'short'})}</span>`; })()
      : '<span style="color:var(--muted);font-size:10px;">—</span>';
    // Raw vs adj edge (raw only present on post-refactor bets)
    const edgeCell = b.raw_edge_pct != null && b.raw_edge_pct !== b.edge_pct
      ? `<span title="raw ${b.raw_edge_pct}% → adj ${b.edge_pct}%">${b.edge_pct}%<span style="color:var(--muted);font-size:10px;"> (raw ${b.raw_edge_pct}%)</span></span>`
      : `${b.edge_pct}%`;
    // Line Move: shows entry discount (alpha captured) and pin drift (true CLV)
    const entryK      = b.kalshi_price    != null ? (b.kalshi_price * 100).toFixed(0) : null;
    const pinAtEntry  = b.pin_prob_at_flag != null ? b.pin_prob_at_flag.toFixed(1)    : null;
    const pinAtClose  = b.closing_pin_pct  != null && b.status !== 'open' ? b.closing_pin_pct.toFixed(1) : null;
    // Kalshi repricing is measured MID-TO-MID (restated 2026-11-01): the quote
    // midpoint at entry vs the last tight quote before game start, on the bet side
    // (NO = 100 − YES mid). The old ask-vs-ask line counted the closing spread
    // widening as movement. Null until the bet has been restated.
    const _bsMid = (m) => m == null ? null : (b.side === 'NO' ? 100 - m : m);
    const _c1 = (x) => x.toFixed(1).replace(/[.]0$/, '');
    const kEntryMid = b.status !== 'open' ? _bsMid(b.entry_mid_pct) : null;
    const kCloseMid = b.status !== 'open' ? _bsMid(b.close_mid_pct) : null;

    let lineMoveCell = '—';
    if (entryK != null) {
      // Row 1 — Entry Discount: how mispriced was Kalshi vs Pin at the moment we bet?
      let discountLine = '';
      if (b.entry_discount != null) {
        const dColor = b.entry_discount > 0 ? 'var(--green)' : 'var(--red)';
        const dSign  = b.entry_discount > 0 ? '+' : '';
        discountLine = `<div style="font-size:11px;" title="Entry Discount: Pinnacle fair value (${pinAtEntry}%) minus Kalshi entry (${entryK}¢). This is the alpha you captured — the actual market mispricing.">
          <span style="color:var(--muted);font-size:10px;">Discount </span><span style="color:${dColor};font-weight:700;">${dSign}${b.entry_discount}pp</span>
          <span style="color:var(--muted);font-size:10px;"> (Pin ${pinAtEntry}% vs K ${entryK}¢)</span>
        </div>`;
      } else if (pinAtEntry != null) {
        discountLine = `<div style="font-size:10px;color:var(--muted);">Pin at entry: ${pinAtEntry}%</div>`;
      }

      // Row 2 — Kalshi repricing: did the market rerate our contract?
      let kalshiLine = '';
      if (kEntryMid != null && kCloseMid != null) {
        const kDelta = kCloseMid - kEntryMid;
        const kColor = kDelta > 0.05 ? 'var(--green)' : kDelta < -0.05 ? 'var(--red)' : 'var(--fg)';
        const kSign  = kDelta > 0.05 ? '+' : '';
        kalshiLine = `<div style="font-size:10px;margin-top:2px;color:var(--muted);" title="Kalshi repricing, mid-to-mid: the quote midpoint moved from ${_c1(kEntryMid)}¢ at entry to ${_c1(kCloseMid)}¢ at the last tight quote before game start (bet side). Midpoints, so a widening closing spread is not counted as movement.">
          K mid: ${_c1(kEntryMid)}¢ <span style="color:${kColor};">→ ${_c1(kCloseMid)}¢ (${kSign}${_c1(kDelta)}¢)</span>
        </div>`;
      }

      lineMoveCell = `${discountLine}${kalshiLine}`;
    }
    const corrBadge = b.correlated
      ? `<span title="Correlated — same game/type/side already open. Logged for record; excluded from win rate &amp; Kelly stats." style="font-size:9px;font-weight:700;color:#e3a53a;background:rgba(227,165,58,0.12);border:1px solid rgba(227,165,58,0.3);border-radius:3px;padding:1px 4px;margin-left:5px;vertical-align:middle;">CORR</span>`
      : '';
    const corruptBadge = b.clv_source === 'corrupted_utc'
      ? `<span title="Excluded from all stats — Pinnacle reference was from the wrong game (UTC/ET date collision, now fixed)." style="font-size:9px;font-weight:700;color:#8b949e;background:rgba(139,148,158,0.12);border:1px solid rgba(139,148,158,0.3);border-radius:3px;padding:1px 4px;margin-left:5px;vertical-align:middle;">BAD REF</span>`
      : '';
    const isShadow   = b.shadow === true;
    const shadowBadge = isShadow
      ? `<span title="Shadow market — tracked for CLV data only. $0 stake, excluded from portfolio balance and summary stats." style="font-size:9px;font-weight:700;color:#58a6ff;background:rgba(88,166,255,0.10);border:1px solid rgba(88,166,255,0.3);border-radius:3px;padding:1px 4px;margin-left:5px;vertical-align:middle;">SHADOW</span>`
      : '';
    return `<tr style="${b.correlated || b.clv_source === 'corrupted_utc' ? 'opacity:0.55;' : isShadow ? 'opacity:0.75;border-left:2px solid #58a6ff22;' : ''}">
      <td>${ts}</td>
      <td>${gameTimeCell}</td>
      <td>${sportLogo(b.ticker)}${b.matchup}${corrBadge}${corruptBadge}${shadowBadge}</td>
      <td class="prop-col">${b.title}</td>
      <td class="side-${b.side.toLowerCase()}">${sideLabel(b)}</td>
      <td class="num">${edgeCell}</td>
      <td class="num">${lineMoveCell}</td>
      <td class="num ${rClass}">${rLabel}${b.actual_result ? (() => {
        const hit = b.status === 'won';
        const fg = hit ? 'var(--green)' : 'var(--red)';
        const bg = hit ? 'rgba(63,185,80,0.12)' : 'rgba(248,81,73,0.12)';
        const bd = hit ? 'rgba(63,185,80,0.4)' : 'rgba(248,81,73,0.4)';
        return `<div style="margin-top:4px;"><span title="Actual result for this player/game (official box score — MLB Stats API / ESPN for WNBA, NBA and NFL)" style="display:inline-block;font-size:11px;font-weight:700;color:${fg};background:${bg};border:1px solid ${bd};border-radius:4px;padding:1px 6px;letter-spacing:0.2px;">${b.actual_result}</span></div>`;
      })() : ''}</td>
      <td class="num">${kBet}</td>
      <td class="num">${kPnl}</td>
    </tr>`;
  };
  let rows = visiblePerf.map(renderPerfRow).join('');

  let perfTableHtml = `<table>
    <thead><tr>
      <th>Flagged</th><th>Game Time</th><th>Matchup</th><th>Prop</th><th>Side</th>
      <th class="num" title="Adjusted EV after 25% haircut (raw shown in tooltip)">Adj. EV</th>
      <th class="num" title="Kalshi entry → Pinnacle closing price. Green = Pinnacle moved in your favor. Sub-line = Pinnacle fair value at entry.">Line Move</th>
      <th class="num">Result</th>
      <th class="num" title="Dollar stake actually placed (quarter-Kelly sized, capped at 3% of bank).">Stake</th>
      <th class="num" title="Actual dollar P&amp;L on the stake placed. Shadow bets show their hypothetical flat units, muted.">P&amp;L</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
  if (!showAllPerf && allPerfBets.length > PERF_PREVIEW) {
    perfTableHtml += `<div style="text-align:center;padding:10px;">
      <button onclick="window._perfShowAll=true;fetchPerformance();" style="background:var(--bg2);color:var(--accent);border:1px solid var(--border);border-radius:6px;padding:6px 20px;cursor:pointer;font-size:12px;font-weight:600;">
        See all ${allPerfBets.length} plays
      </button>
    </div>`;
  } else if (showAllPerf && allPerfBets.length > PERF_PREVIEW) {
    perfTableHtml += `<div style="text-align:center;padding:10px;">
      <button onclick="window._perfShowAll=false;fetchPerformance();" style="background:var(--bg2);color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:6px 20px;cursor:pointer;font-size:12px;">
        Show recent only
      </button>
    </div>`;
  }

  // Corrupted bets section — always shown at bottom, excluded from all stats
  if (corruptBets.length) {
    const corruptRows = corruptBets.map(renderPerfRow).join('');
    perfTableHtml += `
      <details style="margin-top:14px;border-top:1px solid var(--border);padding-top:10px;">
        <summary style="cursor:pointer;font-size:11px;color:#8b949e;user-select:none;list-style:none;display:flex;align-items:center;gap:6px;">
          <span style="font-size:10px;">▶</span>
          ⚠ ${corruptBets.length} excluded bets (wrong Pinnacle reference — UTC/ET date collision, fixed May 2026) — click to expand
        </summary>
        <table style="opacity:0.55;margin-top:8px;">
          <thead><tr>
            <th>Flagged</th><th>Game Time</th><th>Matchup</th><th>Prop</th><th>Side</th>
            <th class="num">Adj. EV</th><th class="num">Line Move</th>
            <th class="num">Result</th><th class="num">Stake</th><th class="num">P&L</th>
          </tr></thead>
          <tbody>${corruptRows}</tbody>
        </table>
      </details>`;
  }

  perfBodyHtml += perfTableHtml;
  _setHTML('perf-body', perfBodyHtml);

}


// ── Paper Portfolio ───────────────────────────────────────────────────────────
async function fetchPaper() {
  try {
    const [paperResp, perfResp] = await Promise.all([
      fetch('/api/paper'),
      fetch('/api/performance?since=2026-06-08')
    ]);
    const d    = await paperResp.json();
    const perf = await perfResp.json();

    const settled  = d.won + d.lost;
    const pnlColor = d.total_pnl >= 0 ? 'var(--green)' : 'var(--red)';
    const pnlSign  = d.total_pnl >= 0 ? '+' : '';

    // Flat units from performance API (stake-agnostic pick quality)
    const flatUnits   = perf.total_units;
    const avgUnits    = perf.avg_units;
    const unitsColor  = flatUnits == null ? 'var(--muted)' : flatUnits >= 0 ? 'var(--green)' : 'var(--red)';
    const unitsTxt    = flatUnits == null ? '—'
      : `${flatUnits >= 0 ? '+' : ''}${flatUnits.toFixed(2)}u`;
    const unitsSubTxt = avgUnits == null ? '' : `${avgUnits >= 0 ? '+' : ''}${avgUnits.toFixed(3)}/bet`;

    // Win rate vs implied — ALL edge buckets aggregated, excluding terminated
    // Total Bases (server computes perf.win_rate_vs_implied over all_settled
    // minus KXMLBTB). The whole active book's actual win rate vs the avg price
    // paid, not just the 2-4% slice.
    const wri          = perf.win_rate_vs_implied || null;
    const winRate      = wri ? wri.win_rate : null;   // actual
    const impliedAvg   = wri ? wri.expected : null;   // market-implied
    const vsMarket     = wri ? wri.delta.toFixed(1) : null;
    const vsMarketTxt  = vsMarket == null ? '—'
      : `${vsMarket >= 0 ? '+' : ''}${vsMarket}%`;
    const vsMarketColor = vsMarket == null ? 'var(--muted)' : vsMarket >= 0 ? 'var(--green)' : 'var(--red)';
    const coreN        = wri ? wri.n : null;

    // Avg CLV — PIN source only for honest number
    const clvSrc    = perf.clv_by_source || {};
    const pinData   = clvSrc['pin'];
    const clvTxt    = pinData ? `${pinData.avg_clv >= 0 ? '+' : ''}${pinData.avg_clv}pp` : '—';
    const clvColor  = pinData ? (pinData.avg_clv >= 0 ? 'var(--green)' : 'var(--red)') : 'var(--muted)';
    const clvLabel  = pinData ? `Avg CLV — PIN (${pinData.count} bets)` : 'Avg CLV — PIN';

    // Paper account P&L: actual dollars on the stakes really placed (replaces the old
    // hypothetical "Kelly P&L %" diagnostic tile, 2026-10-26). Flat Units stays the primary metric.
    const paperPnl      = perf.total_paper_pnl;
    const paperPnlColor = paperPnl == null ? 'var(--muted)' : paperPnl >= 0 ? 'var(--green)' : 'var(--red)';
    const paperPnlTxt   = paperPnl == null ? '—' : `${paperPnl >= 0 ? '+$' : '-$'}${Math.abs(paperPnl).toFixed(2)}`;
    const paperRoiTxt   = perf.paper_roi_pct == null ? '' : `${perf.paper_roi_pct >= 0 ? '+' : ''}${perf.paper_roi_pct.toFixed(2)}% of start bank`;

    // ── Primary KPI bar ────────────────────────────────────────────────────
    let html = `
    <!-- HERO: Flat Units — the primary "is the edge real" metric. Largest sample,
         no Kelly sizing distortion. Promoted to hero 2026-07-14. -->
    <div style="padding:11px 16px 12px;background:var(--surface);border-bottom:1px solid var(--border);text-align:center;">
      <div style="font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:0.09em;font-weight:600;margin-bottom:2px;">Primary metric — is the edge real</div>
      <div style="font-size:30px;font-weight:800;color:${unitsColor};letter-spacing:-0.8px;line-height:1.05;">${unitsTxt}</div>
      <div style="font-size:12px;color:${unitsColor};opacity:0.75;margin-top:2px;">${unitsSubTxt}</div>
      <div style="font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:0.07em;margin-top:6px;" title="$1 flat stake on every bet — removes all Kelly sizing noise. Largest sample of our metrics and no sizing-model distortion: the primary read on whether the edge is real.">Flat Units (${settled} settled)</div>
      <div style="font-size:10px;color:var(--muted);opacity:0.75;margin-top:2px;">profit if every bet were $1</div>
    </div>
    <div style="padding:5px 12px;background:#0d1117;border-bottom:1px solid var(--border);font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:0.08em;font-weight:600;">Supporting edge signals</div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:1px;background:var(--border);border-bottom:1px solid var(--border);">
      <!-- 1. Avg CLV — the TRUE closing-line value: how far Kalshi's line moved
           toward us from entry to close (bet-side). The most reliable signal. -->
      ${(() => {
        if (d.avg_kalshi_move == null) return '';
        const mv = d.avg_kalshi_move;
        const mvColor = mv > 0.2 ? 'var(--green)' : mv < -0.2 ? 'var(--red)' : 'var(--muted)';
        const favTxt = d.kalshi_move_n > 0
          ? `${Math.round(d.kalshi_move_favor / d.kalshi_move_n * 100)}% moved our way`
          : '';
        return `<div style="background:var(--surface);padding:14px 16px;text-align:center;">
        <div style="font-size:24px;font-weight:800;color:${mvColor};letter-spacing:-0.5px;">${mv > 0 ? '+' : ''}${mv.toFixed(2)}¢</div>
        <div style="font-size:11px;color:var(--muted);margin-top:1px;">${favTxt}</div>
        <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;margin-top:3px;" title="True Closing Line Value: average bet-side movement of the MIDPOINT of KALSHI's own quote from your entry to the last tight quote before game start. Positive = the market you traded repriced toward you after you bet. Mid-to-mid, so closing-spread widening is not counted as movement (restated 2026-11-01).">Avg CLV</div>
        <div style="font-size:9px;color:var(--muted);opacity:0.75;margin-top:2px;line-height:1.2;">how far Kalshi's line moved toward us by close</div>
      </div>`;
      })()}
      <!-- 2b. Avg Price Difference (entry discount): how far below fair we bought -->
      ${(() => {
        const ed = perf.avg_entry_discount;
        if (ed == null) return '';
        const edColor = ed > 0 ? 'var(--green)' : ed < 0 ? 'var(--red)' : 'var(--muted)';
        return `<div style="background:var(--surface);padding:14px 16px;text-align:center;">
        <div style="font-size:24px;font-weight:800;color:${edColor};letter-spacing:-0.5px;">${ed > 0 ? '+' : ''}${ed.toFixed(1)}¢</div>
        <div style="font-size:11px;color:var(--muted);margin-top:1px;">below fair value</div>
        <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;margin-top:3px;" title="Average price difference at entry: Pinnacle's fair value minus the Kalshi price we paid, in cents. How much cheaper than the sharp fair value we bought, on average, at the moment we flagged each edge.">Avg Price Difference</div>
        <div style="font-size:9px;color:var(--muted);opacity:0.75;margin-top:2px;line-height:1.2;">how far below fair we bought</div>
      </div>`;
      })()}
      <!-- 3. Win Rate vs Implied (all edges, excl. Total Bases) -->
      <div style="background:var(--surface);padding:14px 16px;text-align:center;">
        <div style="font-size:24px;font-weight:800;color:${vsMarketColor};">${vsMarketTxt}</div>
        <div style="font-size:11px;color:var(--muted);margin-top:1px;">${winRate != null ? winRate + '%' : '—'} actual vs ${impliedAvg != null ? impliedAvg.toFixed(1) + '%' : '—'} implied</div>
        <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;margin-top:3px;" title="Actual win rate minus the average Kalshi-implied win probability (the price paid = break-even), across ALL edges except terminated Total Bases. Positive = beating the market price you paid. Its own won-loss record is shown below — it is NOT the full portfolio record (which includes Total Bases).">Win Rate vs Implied</div>
        <div style="font-size:9px;color:var(--muted);opacity:0.75;margin-top:2px;line-height:1.2;">${wri && wri.won != null ? wri.won + '–' + wri.lost + ' · ' : ''}all edges · excl. Total Bases${coreN != null ? ' (' + coreN + ' bets)' : ''}</div>
      </div>
      <!-- 5. Record -->
      <div style="background:var(--surface);padding:14px 16px;text-align:center;">
        <div style="font-size:22px;font-weight:700;color:var(--green);">${d.won}W <span style="color:var(--red);">${d.lost}L</span></div>
        <div style="font-size:11px;color:var(--muted);margin-top:1px;">${d.open} open · ${d.win_rate != null ? d.win_rate + '%' : '—'} win rate</div>
        <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;margin-top:2px;">Record</div>
      </div>
    </div>
    <div style="padding:5px 12px;background:#0d1117;border-bottom:1px solid var(--border);font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:0.08em;font-weight:600;">Paper account — stakes actually placed</div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:1px;background:var(--border);border-bottom:1px solid var(--border);opacity:0.82;">
      <!-- Kelly P&L (% bank) — SECONDARY sizing diagnostic (kept 2026-07-14).
           The old compounding-bankroll "ROI" tile (+4.81%) was removed. -->
      <div style="background:var(--surface);padding:14px 16px;text-align:center;">
        <div style="font-size:22px;font-weight:700;color:${paperPnlColor};">${paperPnlTxt}</div>
        <div style="font-size:11px;color:var(--muted);margin-top:1px;">${paperRoiTxt}</div>
        <div style="font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:0.06em;margin-top:3px;" title="Actual dollar P&amp;L on the stakes really placed — the paper account's result. Judge the edge by Flat Units and CLV above.">Paper P&amp;L</div>
        <div style="font-size:9px;color:var(--muted);opacity:0.75;margin-top:2px;line-height:1.2;">real stakes · quarter-Kelly sized</div>
      </div>
    </div>
    <div style="padding:6px 12px;border-bottom:1px solid var(--border);background:#0d1117;">
      <span style="font-size:11px;color:var(--muted);">📊 V2.0 reset Jun 8 2026 ·<strong style="color:var(--text);">edges ≥2%</strong> · Quarter-Kelly (½ on strikeouts) · 3% max stake · CLV captured every 2 min until game start</span>
    </div>`;

    // ── Bet table ──────────────────────────────────────────────────────────
    if (d.bets && d.bets.length) {
      const PAPER_PREVIEW = 15;
      const allBets     = d.bets.filter(b => b.clv_source !== 'corrupted_utc');
      const corruptBets = d.bets.filter(b => b.clv_source === 'corrupted_utc');
      const showAll = window._paperShowAll || false;
      const visibleBets = showAll ? allBets : allBets.slice(0, PAPER_PREVIEW);

      const renderPaperRow = (b) => {
        const stake = b.paper_stake != null ? '$' + b.paper_stake.toFixed(2) : '—';
        let pnlCell = '—';
        if (b.paper_pnl != null) {
          const c = b.paper_pnl >= 0 ? 'var(--green)' : 'var(--red)';
          const s = b.paper_pnl >= 0 ? '+' : '';
          pnlCell = `<span style="color:${c};font-weight:600;">${s}$${b.paper_pnl.toFixed(2)}</span>`;
        }
        const statusColor = b.status === 'won' ? 'var(--green)' : b.status === 'lost' ? 'var(--red)' : 'var(--muted)';
        const statusLabel = b.status === 'won' ? '✓ WON' : b.status === 'lost' ? '✗ LOST'
          : b.status === 'void' ? '<span title="Kalshi voided this market (e.g. the player did not play) — settled at a fair price, no win/loss and no P&amp;L booked" style="font-weight:600;">↩ VOID</span>'
          : '…';
        const flagDate = b.flagged_at ? fmtDate(b.flagged_at) : '';
        const capBadge = b.daily_capped
          ? ` <span title="Skipped by the daily exposure cap — logged at $0 stake, excluded from balance." style="font-size:9px;font-weight:700;color:#e3a53a;background:rgba(227,165,58,0.12);border:1px solid rgba(227,165,58,0.3);border-radius:3px;padding:1px 4px;vertical-align:middle;">CAP</span>`
          : '';
        // Edge badge: distinguish 3-5% "data" edges from 5%+ "signal" edges
        const edgePct = b.edge_pct != null ? b.edge_pct : 0;
        const edgeTag = edgePct >= 5
          ? `<span style="color:${edgeColor(edgePct)};font-weight:700;">+${edgePct}%</span>`
          : `<span style="color:#ff8c42;font-weight:600;">+${edgePct}%</span><span style="font-size:9px;color:var(--muted);margin-left:3px;">data</span>`;
        // Value @ Entry: Pinnacle prob at flag minus Kalshi entry price — always positive when edge was real
        let valCell = '<span style="color:var(--muted);">—</span>';
        if (b.pin_prob_at_flag != null && b.kalshi_price != null) {
          const val = b.pin_prob_at_flag - (b.kalshi_price * 100);
          valCell = `<span style="color:#3fb950;font-weight:700;" title="Value locked at entry: Pinnacle priced this side at ${b.pin_prob_at_flag.toFixed(1)}%, you paid ${(b.kalshi_price*100).toFixed(1)}¢ on Kalshi → +${val.toFixed(1)}pp value">+${val.toFixed(1)}pp</span>`;
        }

        return `<tr style="${b.clv_source === 'corrupted_utc' ? 'opacity:0.55;' : ''}">
          <td style="color:var(--muted);font-size:11px;">${flagDate}</td>
          <td class="matchup-inline">${matchupWithLogos(b)}</td>
          <td style="font-size:12px;max-width:200px;">${b.title}${capBadge}</td>
          <td class="side-${(b.side||'').toLowerCase()}">${sideLabel(b)}</td>
          <td class="num">${edgeTag}</td>
          <td class="num">${valCell}</td>
          <td class="num">${stake}</td>
          <td class="num">${pnlCell}</td>
          <td style="color:${statusColor};font-weight:700;text-align:center;">${statusLabel}</td>
        </tr>`;
      };

      const tableHead = `<table style="font-size:12px;">
        <thead><tr>
          <th>Date</th><th>Matchup</th><th>Bet</th><th>Side</th>
          <th class="num">Adj. EV</th>
          <th class="num" title="Value locked at entry = Pinnacle probability at flag − Kalshi price. Always positive when the edge was real. This is the value you captured when you placed the bet.">Value @ Entry</th>
          <th class="num">Stake</th><th class="num">P&amp;L</th><th>Result</th>
        </tr></thead>`;

      html += tableHead + `<tbody>${visibleBets.map(renderPaperRow).join('')}</tbody></table>`;

      if (!showAll && allBets.length > PAPER_PREVIEW) {
        html += `<div style="text-align:center;padding:10px;">
          <button onclick="window._paperShowAll=true;fetchPaper();" style="background:var(--bg2);color:var(--accent);border:1px solid var(--border);border-radius:6px;padding:6px 20px;cursor:pointer;font-size:12px;font-weight:600;">
            See all ${allBets.length} plays
          </button>
        </div>`;
      } else if (showAll && allBets.length > PAPER_PREVIEW) {
        html += `<div style="text-align:center;padding:10px;">
          <button onclick="window._paperShowAll=false;fetchPaper();" style="background:var(--bg2);color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:6px 20px;cursor:pointer;font-size:12px;">
            Show recent only
          </button>
        </div>`;
      }

      if (corruptBets.length) {
        html += `<details style="margin-top:14px;border-top:1px solid var(--border);padding-top:10px;">
          <summary style="cursor:pointer;font-size:11px;color:#8b949e;user-select:none;list-style:none;display:flex;align-items:center;gap:6px;">
            <span style="font-size:10px;">▶</span>
            ⚠ ${corruptBets.length} excluded bets (wrong Pinnacle reference — UTC/ET date collision, fixed May 2026) — click to expand
          </summary>` + tableHead + `<tbody>${corruptBets.map(renderPaperRow).join('')}</tbody></table></details>`;
      }
    } else {
      html += '<div class="empty" style="padding:16px;">No paper trades yet. Every edge ≥2% flagged from ' + d.start_date + ' is automatically sized and tracked here.</div>';
    }
    _setHTML('paper-body', html);
  } catch(e) { console.error('paper fetch failed', e); }
}

// ── Scanner History (Past 24 Hours) ──────────────────────────────────────────
async function fetchScannerHistory() {
  try {
    const r = await fetch('/api/scanner_history');
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    renderScannerHistory(data);
  } catch(e) { console.error('scanner_history fetch failed', e); }
}

function renderScannerHistory(bets) {
  const el = document.getElementById('scanner-history-table');
  if (!el) return;
  if (!bets || !bets.length) {
    el.innerHTML = '<div class="empty" style="color:#4d5461;">No edges flagged in the past 24 hours.</div>';
    return;
  }
  const rows = bets.map(b => {
    const flagTime = b.flagged_at ? fmtDate(b.flagged_at) : '—';
    const sideClass = b.side === 'YES' ? 'side-yes' : 'side-no';
    const edgePct   = b.edge_pct != null ? `+${pct(b.edge_pct)}` : '—';

    // Pinnacle fair prob at flag → American odds
    const pinAmer    = b.pin_prob_at_flag != null ? probToAmerican(b.pin_prob_at_flag / 100) : '—';
    // Kalshi price at flag (always stored as the side's decimal price)
    const kalshiAmer = b.kalshi_price != null ? kalshiToAmerican(b.kalshi_price) : '—';
    const oddsTxt = `<span style="font-size:10px;color:#4d5461;display:block;margin-top:2px;">
      Kalshi <span style="color:#6e7681;">${kalshiAmer}</span>
      &nbsp;·&nbsp; Fair <span style="color:#6e7681;">${pinAmer}</span>
    </span>`;

    // Status badge — never actionable
    const hs = b.hist_status || 'EXPIRED';
    const hsColor = hs === 'WON' ? '#3fb950' : hs === 'LOST' ? '#f85149' : '#4d5461';
    const hsBadge = `<span style="font-weight:700;font-size:11px;color:${hsColor};">${hs}</span>`;

    return `<tr style="opacity:0.75;">
      <td style="font-size:11px;color:#4d5461;white-space:nowrap;">${flagTime}</td>
      <td style="font-size:11px;color:#6e7681;">${hesc(b.matchup || '—')}</td>
      <td style="font-size:11px;color:#6e7681;">${hesc(b.title || b.ticker || '—')}</td>
      <td class="${sideClass}" style="opacity:0.7;">${sideLabel(b)}</td>
      <td class="num" style="color:#6e7681;font-weight:700;">${edgePct}${oddsTxt}</td>
      <td class="num">${hsBadge}</td>
    </tr>`;
  }).join('');

  el.innerHTML = `<table>
    <thead><tr style="opacity:0.6;">
      <th style="color:#4d5461;">Flag Time</th>
      <th style="color:#4d5461;">Matchup</th>
      <th style="color:#4d5461;">Bet Side</th>
      <th style="color:#4d5461;">Side</th>
      <th class="num" style="color:#4d5461;">Edge @ Flag &amp; Odds at Entry</th>
      <th class="num" style="color:#4d5461;">Status</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>`;
}

// Resume refresh when tab becomes visible again
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) { fetchData(); }
});

// Initial load — default performance filter to clean-data start date (2026-04-07)
// This excludes pre-fix ghost edges and sub-15¢ bets from stats by default.
// Clear the date field and click Refresh to see all historical bets.
(function() {
  const inp = document.getElementById('perf-since');
  if (inp && !inp.value) inp.value = '2026-06-08';  // V2.0 baseline — pre-throttle data excluded
})();
fetchData();
fetchHistory();
fetchPerformance();
fetchPaper();
fetchScannerHistory();
setInterval(updateCountdown, 1000);
setInterval(fetchPaper, 60 * 1000);   // refresh paper portfolio every 60s
setInterval(fetchScannerHistory, 5 * 60 * 1000);  // refresh history every 5 min
</script>

<!-- Pre-Bet Validator Modal -->
<div id="validate-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.7);z-index:1000;align-items:center;justify-content:center;">
  <div style="background:var(--surface);border:1px solid var(--border);border-radius:10px;width:420px;max-width:95vw;box-shadow:0 8px 32px rgba(0,0,0,0.5);">
    <div style="display:flex;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--border);">
      <span style="font-size:14px;font-weight:700;color:var(--text);">Pre-Bet Validation</span>
      <button onclick="closeValidateModal()" style="background:none;border:none;color:var(--muted);font-size:18px;cursor:pointer;line-height:1;">✕</button>
    </div>
    <div id="validate-body" style="min-height:80px;"></div>
    <div style="padding:12px 20px;border-top:1px solid var(--border);text-align:right;">
      <button onclick="closeValidateModal()" style="background:var(--bg2);color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:6px 16px;cursor:pointer;font-size:12px;">Close</button>
    </div>
  </div>
</div>
</body>
</html>
"""


# ── HTTP handler ──────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass  # suppress default access logs

    def _send(self, code: int, content_type: str, body: bytes, extra_headers: dict = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/health":
            # Lightweight Railway healthcheck — no locks, no state, instant 200
            self._send(200, "application/json", b'{"ok":true}')
            return

        if path == "/authcheck":
            # Human-readable Kalshi auth verifier — open in a browser, no terminal.
            # Signs a real /portfolio/balance request and reports the result.
            # Never prints the private key; the key ID is masked.
            import requests as _rq
            from kalshi_ev_scanner import KALSHI_BASE, _sign_headers, KALSHI_API_KEY

            kid = KALSHI_API_KEY or ""
            kid_masked = (kid[:8] + "…" + kid[-4:]) if len(kid) > 12 else (kid or "(unset)")
            if os.environ.get("KALSHI_PRIVATE_KEY"):
                key_src = "KALSHI_PRIVATE_KEY (raw PEM env var)"
            elif os.environ.get("KALSHI_PRIVKEY_B64"):
                key_src = "KALSHI_PRIVKEY_B64 (base64 env var)"
            else:
                key_src = "key file on disk (no env var set)"

            # Diagnostic: is KALSHI_API_KEY actually reaching the app, and under
            # what name? Show NAMES only (never values) of Kalshi-related vars.
            api_key_set = "KALSHI_API_KEY" in os.environ and bool(os.environ["KALSHI_API_KEY"].strip())
            kalshi_var_names = sorted(n for n in os.environ if "KALSHI" in n.upper())
            names_str = ", ".join(f"<code>{n}</code>" for n in kalshi_var_names) or "(none found)"

            ok, big, detail = False, "❌ NOT WORKING", ""
            try:
                r = _rq.get(KALSHI_BASE + "/portfolio/balance",
                            headers=_sign_headers("GET", "/portfolio/balance"), timeout=15)
                if r.status_code == 200:
                    bal = r.json().get("balance")
                    ok, big = True, "✅ WORKING"
                    detail = (f"Kalshi authenticated successfully. Account balance: "
                              f"<b>${bal/100:,.2f}</b>" if bal is not None
                              else "Authenticated (200) but no balance field returned.")
                elif r.status_code in (401, 403):
                    detail = (f"Kalshi rejected the signature (HTTP {r.status_code}). This almost "
                              "always means the API key ID and the private key are from "
                              "<b>different</b> Kalshi keys — they must be the matching pair created "
                              "together. Double-check that KALSHI_API_KEY is the new key's ID and "
                              "KALSHI_PRIVATE_KEY is that same key's downloaded PEM.")
                else:
                    detail = f"Unexpected HTTP {r.status_code} from Kalshi: {r.text[:300]}"
            except Exception as exc:
                detail = f"Could not complete the request: {type(exc).__name__}: {exc}"

            color = "#137333" if ok else "#c5221f"
            html = f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Kalshi auth check</title>
<div style="font-family:system-ui,sans-serif;max-width:640px;margin:8vh auto;padding:0 20px;line-height:1.5">
  <div style="font-size:44px;font-weight:700;color:{color};margin-bottom:12px">{big}</div>
  <p style="font-size:17px;color:#222">{detail}</p>
  <hr style="border:none;border-top:1px solid #ddd;margin:24px 0">
  <p style="font-size:14px;color:#555">
    API key ID in use: <code>{kid_masked}</code><br>
    Private key source: <code>{key_src}</code><br>
    <code>KALSHI_API_KEY</code> received by app: <b style="color:{'#137333' if api_key_set else '#c5221f'}">{'YES' if api_key_set else 'NO — app is using the built-in default'}</b><br>
    Kalshi-related variables the app can see: {names_str}
  </p>
  <p style="font-size:13px;color:#888">Reload this page after changing Railway variables and redeploying.</p>
</div>"""
            self._send(200, "text/html; charset=utf-8", html.encode(),
                       {"Cache-Control": "no-store"})
            return

        if path == "/":
            # Force-bust browser cache: redirect bare / to /?v=<timestamp>
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            if "v" not in qs:
                import time as _t
                self.send_response(302)
                self.send_header("Location", f"/?v={int(_t.time())}")
                self.end_headers()
                return
            self._send(200, "text/html; charset=utf-8", HTML.encode(),
                       {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                        "Pragma": "no-cache",
                        "Expires": "0"})

        elif path == "/static/chart.umd.min.js":
            try:
                with open(os.path.join(BASE_DIR, "chart.umd.min.js"), "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")  # browser caches for 1 day
                self.end_headers()
                self.wfile.write(data)
            except FileNotFoundError:
                self._send(404, "text/plain", b"Not found")

        elif path == "/api/scan":
            with _lock:
                state_copy = dict(_state)
            # Serve cached edges if the current scan produced none — prevents
            # status indicators from reading zero during off-peak/sleep windows.
            if not state_copy.get("edges") and state_copy.get("edges_cache"):
                state_copy["edges"]           = state_copy["edges_cache"]
                state_copy["edges_from_cache"] = True
            else:
                state_copy["edges_from_cache"] = False
            # Augment with watchdog / odds health info for observability
            with _odds_cache_lock:
                odds_age_sec         = int(time.time() - _last_odds_refresh) if _last_odds_refresh else None
                cache_success_age    = int(time.time() - _last_odds_cache_success) if _last_odds_cache_success else None
                game_count           = _odds_game_count
            state_copy["watchdog_last_tick"]     = int(_watchdog_last_tick) if _watchdog_last_tick else None
            state_copy["odds_age_sec"]           = odds_age_sec
            state_copy["odds_cache_success_age"] = cache_success_age   # age of last SUCCESSFUL index population
            state_copy["odds_game_count"]        = game_count           # matchups in cached Pinnacle index
            state_copy["kalshi_auth_failed"]     = _kalshi_auth_failed
            payload = json.dumps(state_copy).encode()
            self._send(200, "application/json", payload)

        elif path == "/api/history":
            payload = json.dumps(_history[-200:]).encode()
            self._send(200, "application/json", payload)

        elif path == "/api/roi":
            with _bets_lock:
                settled = [
                    b for b in _bets
                    if b["status"] in ("won", "lost")
                    and b.get("paper_pnl") is not None
                    and not b.get("correlated", False)
                    and not b.get("shadow", False)                                 # $0-stake bets don't belong on the ROI curve
                    and not b.get("ticker", "").upper().startswith("KXMLBHR")       # HR retired
                    and b.get("clv_source") != "corrupted_utc"
                    and b.get("flagged_at", "") >= PAPER_START_DATE
                ]
            settled.sort(key=lambda b: b.get("resolved_at") or b.get("flagged_at", ""))
            _clv_mults = _get_clv_multipliers()   # same source as the perf diagnostic
            balance = PAPER_START_BALANCE
            units_cum = 0.0     # cumulative FLAT units ($1 staked on every bet)
            n_flat    = 0
            kelly_cum_pct = 0.0  # cumulative Kelly ROI % — matches the sizing-model diagnostic (total_kelly_pct)
            points = [{"date": PAPER_START_DATE, "roi": 0.0, "balance": balance,
                       "units": 0.0, "units_roi": 0.0, "unit_pnl": None,
                       "kelly_cum": 0.0, "kelly_roi": 0.0,
                       "matchup": None, "result": None, "pnl": None}]
            for b in settled:
                balance = round(balance + b["paper_pnl"], 2)
                roi = round((balance - PAPER_START_BALANCE) / PAPER_START_BALANCE * 100, 2)
                # Kelly ROI %: recompute each bet's Kelly P&L at the STAMPED policy
                # (same _std_kelly_pnl the perf panel uses) and cumulate — so the
                # chart's final value equals the "sizing-model diagnostic" tile.
                _kp = _std_kelly_pnl(b, _clv_mults)
                kelly_cum_pct += (_kp * 100) if _kp is not None else 0.0
                # Flat-units P&L: $1 on every bet. Win pays profit (1-k)/k at the
                # entry price k; loss = -1 unit. This is the sizing-model-free
                # curve. Portfolio ROI is now units-based (2026-07-14) — it no
                # longer plots the compounding quarter-Kelly bankroll. units_roi =
                # flat-units P&L / (n settled × $1 flat stake).
                _k = b.get("kalshi_price") or 0
                unit_pnl = ((1 - _k) / _k) if (b["status"] == "won" and _k > 0) else -1.0
                units_cum += unit_pnl
                n_flat    += 1
                units_roi = round(units_cum / n_flat * 100, 2)
                points.append({
                    "date":      (b.get("resolved_at") or b.get("flagged_at", ""))[:10],
                    "roi":       roi,
                    "balance":   balance,
                    "units":     round(units_cum, 3),
                    "units_roi": units_roi,
                    "unit_pnl":  round(unit_pnl, 3),
                    "kelly_cum": round(balance - PAPER_START_BALANCE, 2),   # cumulative Kelly $ P&L (actual realized)
                    "kelly_roi": round(kelly_cum_pct, 2),                   # cumulative Kelly ROI % (matches diagnostic)
                    "kelly_pnl_pct": round((_kp or 0.0) * 100, 3),          # this bet's Kelly P&L, % of bank
                    "matchup":   b.get("matchup", ""),
                    "title":     b.get("title", ""),
                    "side":      b.get("side", ""),
                    "result":    b["status"],
                    "pnl":       round(b["paper_pnl"], 2),
                })
            self._send(200, "application/json", json.dumps(points).encode())

        elif path == "/api/today_edges":
            # Return all open bets (game not yet started), sorted newest-first.
            # Renamed from "today_edges" — shows active positions regardless of when flagged.
            now_iso = datetime.now(timezone.utc).isoformat()
            with _bets_lock:
                open_bets = [
                    b for b in _bets
                    if b.get("status") == "open"
                    and b.get("paper_stake") is not None
                ]
            open_bets.sort(key=lambda b: b.get("flagged_at", ""), reverse=True)
            # Attach live in-game stat (from the background cache) for IN PLAY bets
            with _live_stats_lock:
                _ls = dict(_live_stats)
            with _lock:
                _snap_now = _state.get("market_snapshot") or {}
            _now_ts = time.time()
            _feed = []
            for b in open_bets:
                cache = _ls.get(b["id"]) or {}
                # Soccer totals: a market decided by the live score is NOT an
                # opportunity — its true fair is 0 or 1, so its stored pregame
                # edge is a mathematical artifact. Drop it from the active feed
                # entirely (never show a fake edge on a settled market). For a
                # still-live total, override the stale pregame edge/fair with the
                # time-adjusted live values so the number shown is honest.
                ts = cache.get("market_status")
                if cache.get("game_final") or (ts and ts.get("resolved")):
                    continue
                # Soccer is a PREGAME-only feed: once kickoff passes the market
                # is no longer an opportunity (we stop scanning it entirely), so
                # drop it from the active board. The position itself stays in the
                # book and settles normally — this only hides it from the feed.
                if _is_soccer_bet(b):
                    _ttk_feed = minutes_to_kickoff(b.get("game_time"))
                    if _ttk_feed is not None and _ttk_feed <= 0:
                        continue
                row = {**b,
                       **_tracker_live_overlay(b, _snap_now.get(f"{b['ticker']}|{b.get('side', 'YES')}"), _now_ts),
                       "live_stat":   cache.get("stat"),
                       "live_inning": cache.get("inning"),
                       "home_logo":   cache.get("home_logo"),
                       "away_logo":   cache.get("away_logo")}
                if ts and not ts.get("resolved") and ts.get("live_fair") is not None:
                    row["fair"]        = ts["live_fair"]
                    row["fair_pct"]    = round(ts["live_fair"] * 100, 1)
                    row["edge_pct"]    = ts["live_edge_pct"]
                    row["live_repriced"] = True
                _feed.append(row)
            open_bets = _feed
            print(f"  /api/today_edges: found {len(open_bets)} open positions")
            try:
                payload = json.dumps(open_bets).encode()
            except Exception as _je:
                print(f"  /api/today_edges JSON error: {_je}")
                payload = b"[]"
            self._send(200, "application/json", payload)

        elif path == "/api/best_edge_log":
            # ?hours=48 (max 720) &component=nfl props  -> per-sweep best-edge records
            from urllib.parse import urlparse, parse_qs
            _q = parse_qs(urlparse(self.path).query)
            try:
                _hrs = max(1, min(int(_q.get("hours", ["48"])[0]), 24 * 30))
            except ValueError:
                _hrs = 48
            _comp = (_q.get("component", [""])[0] or "").lower()
            self._send(200, "application/json",
                       json.dumps(_read_best_edge_log(_hrs, _comp)).encode())

        elif path == "/api/scanner_history":
            # Return all bets flagged in the past 24 hours, newest first.
            # Includes bets regardless of current EV or TTL status — audit log only.
            cutoff_iso = (datetime.now(timezone.utc).replace(microsecond=0)
                          - __import__('datetime').timedelta(hours=24)).isoformat()
            with _bets_lock:
                hist_bets = [b for b in _bets if b.get("flagged_at", "") >= cutoff_iso]
            hist_bets.sort(key=lambda b: b.get("flagged_at", ""), reverse=True)
            now_ts = datetime.now(timezone.utc).timestamp()
            result = []
            for b in hist_bets:
                status = b.get("status", "open")
                # Compute hist_status: won/lost take precedence, else EXPIRED
                if status == "won":
                    hist_status = "WON"
                elif status == "lost":
                    hist_status = "LOST"
                else:
                    # Check if game has started
                    game_time = b.get("game_time")
                    game_started = False
                    if game_time:
                        try:
                            game_started = datetime.fromisoformat(game_time).timestamp() < now_ts
                        except Exception:
                            pass
                    hist_status = "HISTORICAL" if game_started else "EXPIRED"
                result.append({
                    "id":               b.get("id"),
                    "matchup":          b.get("matchup", ""),
                    "title":            b.get("title", b.get("ticker", "")),
                    "ticker":           b.get("ticker", ""),
                    "side":             b.get("side", ""),
                    "edge_pct":         b.get("edge_pct"),
                    "kalshi_price":     b.get("kalshi_price"),
                    "pin_prob_at_flag": b.get("pin_prob_at_flag"),
                    "flagged_at":       b.get("flagged_at"),
                    "game_time":        b.get("game_time"),
                    "hist_status":      hist_status,
                })
            self._send(200, "application/json", json.dumps(result).encode())

        elif path == "/api/performance":
            # optional ?since=YYYY-MM-DD  (ISO date, inclusive lower bound)
            # Defaults to PAPER_START_DATE so pre-V2.0 bets are excluded from
            # all CLV / line-move aggregations unless the caller overrides.
            from urllib.parse import urlparse, parse_qs
            qs    = parse_qs(urlparse(self.path).query)
            since = qs.get("since", [PAPER_START_DATE])[0]
            payload = json.dumps(_get_performance(since=since)).encode()
            self._send(200, "application/json", payload)

        elif path == "/api/paper":
            with _bets_lock:
                paper_bets = [b for b in _bets
                              if b.get("flagged_at", "") >= PAPER_START_DATE
                              and b.get("paper_stake") is not None
                              and not b.get("ticker", "").upper().startswith("KXMLBHR")]  # HR retired
            # shadow + daily-capped bets: still shown in the bet table but excluded
            # from won/lost/win_rate/avg_stake counts and balance — they were never
            # funded ($0 stake). (Capped bets still count in the pick-quality
            # Performance panel, which measures the edge regardless of funding.)
            live_paper  = [b for b in paper_bets
                           if (not _is_shadow(b.get("ticker", ""))
                               or (_nba_offline_live(b) and not b.get("shadow")))
                           and not b.get("daily_capped")
                           and not b.get("correlated", False)]   # excluded from stats & balance
            balance     = _compute_paper_balance()
            open_exp    = round(sum(b["paper_stake"] for b in live_paper if b["status"] == "open"), 2)
            settled     = [b for b in live_paper if b["status"] in ("won", "lost")
                           and b.get("clv_source") != "corrupted_utc"]
            won_bets    = [b for b in settled if b["status"] == "won"]
            total_pnl   = round(balance - PAPER_START_BALANCE, 2)
            roi_pct     = round(total_pnl / PAPER_START_BALANCE * 100, 2)
            win_rate    = round(len(won_bets) / len(settled) * 100, 1) if settled else None
            avg_stake   = round(sum(b["paper_stake"] for b in live_paper) / len(live_paper), 2) if live_paper else None
            # ── Avg Kalshi line movement (bet-side): did Kalshi reprice toward us
            # after entry? entry and close are both taken on the bet side (for NO
            # bets the close is 100 − closing_yes_pct). Positive = our contract got
            # more expensive = market moved our way = positive Kalshi-side CLV.
            # Since 2026-11-01 this is mid-to-mid (_true_clv), not ask-vs-ask.
            _kmoves = []
            for b in settled:
                _mv = _true_clv(b)
                if _mv is not None:
                    _kmoves.append(_mv)
            avg_kalshi_move    = round(sum(_kmoves) / len(_kmoves), 2) if _kmoves else None
            kalshi_move_n      = len(_kmoves)
            kalshi_move_favor  = len([m for m in _kmoves if m > 0.5])
            # Clean bets newest-first, corrupted bets appended at end
            _clean_p  = sorted([b for b in paper_bets if b.get("clv_source") != "corrupted_utc"],
                                key=lambda b: b.get("flagged_at",""), reverse=True)
            _corrupt_p = sorted([b for b in paper_bets if b.get("clv_source") == "corrupted_utc"],
                                 key=lambda b: b.get("flagged_at",""), reverse=True)
            recent = _clean_p + _corrupt_p

            # ── Daily exposure (aggregate gate) ──────────────────────────────
            with _bets_lock:
                _committed_today = _todays_committed_exposure()
            _today_pt = _pt_date(datetime.now(timezone.utc))
            daily_exposure_pct = round(_committed_today / PAPER_START_BALANCE * 100, 1)
            daily_capped_today = len([
                b for b in paper_bets
                if b.get("daily_capped") and _pt_date(b.get("flagged_at", "")) == _today_pt
            ])

            result = {
                "balance":        balance,
                "start_balance":  PAPER_START_BALANCE,
                "start_date":     PAPER_START_DATE,
                "total_pnl":      total_pnl,
                "roi_pct":        roi_pct,
                "open_exposure":  open_exp,
                "available":      round(balance - open_exp, 2),
                "total_bets":     len(settled) + len([b for b in live_paper if b["status"] == "open"]),
                "won":            len(won_bets),
                "lost":           len(settled) - len(won_bets),
                "open":           len([b for b in live_paper if b["status"] == "open"]),
                "win_rate":       win_rate,
                "avg_stake":      avg_stake,
                # Daily aggregate exposure gate (cap still enforced; kept for API)
                "daily_exposure":      round(_committed_today, 2),
                "daily_exposure_pct":  daily_exposure_pct,
                "daily_cap_pct":       round(DAILY_EXPOSURE_CAP * 100, 1),
                "daily_capped_today":  daily_capped_today,
                # Avg Kalshi line movement (bet-side)
                "avg_kalshi_move":     avg_kalshi_move,
                "kalshi_move_n":       kalshi_move_n,
                "kalshi_move_favor":   kalshi_move_favor,
                "bets":           recent,
            }
            self._send(200, "application/json", json.dumps(result).encode())

        elif path.startswith("/api/validate/"):
            # /api/validate/{ticker}?side=YES
            try:
                from urllib.parse import unquote
                raw_ticker = path.split("/api/validate/")[1].split("?")[0]
                ticker = unquote(raw_ticker)   # decode %40 → @, etc.
                side   = (self.path.split("side=")[1].split("&")[0] if "side=" in self.path else "YES")

                # ── Validate cache: 1 credit per call, so cache for 5 min ──
                cache_key = (ticker, side)
                cached_result, cache_exp = _validate_cache.get(cache_key, (None, 0))
                if cached_result is not None and time.time() < cache_exp:
                    self._send(200, "application/json", json.dumps(cached_result).encode())
                    return

                # Search live edges first, then bet history
                with _lock:
                    live_edges = list(_state.get("edges", []))
                edge = next((e for e in live_edges
                             if e.get("ticker") == ticker and e.get("side") == side), None)
                if edge is None:
                    with _bets_lock:
                        edge = next((b for b in _bets
                                     if b.get("ticker") == ticker and b.get("side") == side), None)
                if edge is None:
                    self._send(404, "application/json",
                               json.dumps({"error": f"edge not found for ticker={ticker} side={side}"}).encode())
                    return
                result = validate_bet(edge)
                _validate_cache[cache_key] = (result, time.time() + _VALIDATE_CACHE_TTL)
                self._send(200, "application/json", json.dumps(result).encode())
            except Exception as exc:
                import traceback
                print(f"  /api/validate/ error: {exc}\n{traceback.format_exc()}")
                self._send(500, "application/json",
                           json.dumps({"error": f"Server error: {exc}"}).encode())

        elif path == "/api/debug/storage":
            import os as _os
            result = {
                "DATA_DIR":           DATA_DIR,
                "BETS_FILE":          BETS_FILE,
                "data_dir_exists":    _os.path.isdir(DATA_DIR),
                "bets_file_exists":   _os.path.exists(BETS_FILE),
                "railway_env":        _os.environ.get("RAILWAY_ENVIRONMENT", "not set"),
                "slash_data_exists":  _os.path.isdir("/data"),
                "bets_in_memory":     len(_bets),
                "bets_file_size_kb":  round(_os.path.getsize(BETS_FILE) / 1024, 1) if _os.path.exists(BETS_FILE) else 0,
            }
            self._send(200, "application/json", json.dumps(result).encode())

        elif path == "/api/test-discord":
            ok = send_test_discord()
            result = {"ok": ok, "webhook_set": bool(_DISCORD_WEBHOOK)}
            self._send(200, "application/json", json.dumps(result).encode())

        elif path == "/api/discord-status":
            with _discord_log_lock:
                log_copy = list(_discord_log)
            result = {
                "configured": bool(_DISCORD_WEBHOOK),
                "min_edge":   _ALERT_MIN,
                "alerted":    len(_alerted_keys),
                "log":        log_copy,
            }
            self._send(200, "application/json", json.dumps(result).encode())

        else:
            self._send(404, "text/plain", b"Not found")

    def do_POST(self):
        self._send(404, "text/plain", b"Not found")

    def do_DELETE(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/admin/remove_bet/"):
            import urllib.parse
            bet_id = urllib.parse.unquote(path[len("/api/admin/remove_bet/"):])
            with _bets_lock:
                before = len(_bets)
                _bets[:] = [b for b in _bets if b["id"] != bet_id]
                if len(_bets) < before:
                    _save_bets(_bets)
            self._send(200, "application/json", json.dumps({"ok": True, "removed": before - len(_bets)}).encode())
        else:
            self._send(404, "text/plain", b"Not found")


# ── World Cup market watcher ──────────────────────────────────────────────────
_WC_CHECK_INTERVAL   = 6 * 60 * 60   # check every 6 hours
_WC_ALERTED_FILE     = os.path.join(DATA_DIR, "wc_alerted_series.json")
_WC_SERIES_PREFIXES  = ["KXWC", "KXFIFA", "KXSOCCER", "KXWC26"]
_WC_KEYWORDS         = ["world cup", "fifa", "soccer", "football", "wc26", "wc2026"]

def _load_wc_alerted() -> set:
    try:
        with open(_WC_ALERTED_FILE) as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()

def _save_wc_alerted(alerted: set):
    try:
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
        with __import__('os').fdopen(fd, "w") as f:
            json.dump(list(alerted), f)
        __import__('os').replace(tmp, _WC_ALERTED_FILE)
    except Exception as exc:
        print(f"  WC watcher: could not save alerted series: {exc}")

def _background_wc_watcher_loop():
    """
    Every 6 hours, scan Kalshi for any new World Cup / soccer markets.
    Fires a Discord alert the moment they appear so we can start building
    the soccer scanner extension before anyone else is scanning them.
    """
    time.sleep(60)   # let startup settle first
    alerted = _load_wc_alerted()

    while True:
        try:
            new_tickers = []

            # Check each known World Cup series prefix on Kalshi
            for series in _WC_SERIES_PREFIXES:
                try:
                    data = kalshi_get("/markets", {
                        "series_ticker": series,
                        "status": "open",
                        "limit": 10,
                    })
                    for mkt in data.get("markets", []):
                        ticker = mkt.get("ticker", "")
                        title  = mkt.get("title", "")
                        if ticker and ticker not in alerted:
                            new_tickers.append((ticker, title, series))
                except Exception:
                    pass

            # Also do a keyword search via events endpoint
            for kw in _WC_KEYWORDS:
                try:
                    data = kalshi_get("/events", {"limit": 20})
                    for ev in data.get("events", []):
                        eticker = ev.get("event_ticker", "")
                        title   = ev.get("title", "").lower()
                        if any(k in title for k in _WC_KEYWORDS) and eticker not in alerted:
                            new_tickers.append((eticker, ev.get("title", ""), "event"))
                    break   # one keyword search covers all — events aren't filtered by kw here
                except Exception:
                    break

            if new_tickers:
                # Deduplicate
                seen = set()
                unique = []
                for t in new_tickers:
                    if t[0] not in seen:
                        seen.add(t[0])
                        unique.append(t)

                # Fire Discord alert
                sample = unique[:5]
                fields = [
                    {"name": t[0], "value": t[1] or "—", "inline": False}
                    for t in sample
                ]
                if len(unique) > 5:
                    fields.append({"name": f"+{len(unique)-5} more", "value": "Check Kalshi", "inline": False})

                embed = {
                    "color": 0x00c853,
                    "author": {"name": "Kalshi EV Scanner  •  World Cup Watcher"},
                    "title": f"⚽ World Cup markets just listed on Kalshi ({len(unique)} new)",
                    "description": "Time to build the soccer scanner. Get on it.",
                    "fields": fields,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                content = f"⚽ **World Cup markets live on Kalshi** — {len(unique)} new markets detected. Time to build."
                send_discord(embed, content)
                print(f"  WC watcher: alerted on {len(unique)} new market(s)")

                for ticker, _, _ in unique:
                    alerted.add(ticker)
                _save_wc_alerted(alerted)
            else:
                print(f"  WC watcher: no new World Cup markets on Kalshi (checked {len(_WC_SERIES_PREFIXES)} series)")

        except Exception as exc:
            print(f"  WC watcher error: {exc}")

        time.sleep(_WC_CHECK_INTERVAL)


def _backfill_actual_results():
    """One-time background fill of actual_result for settled prop bets that
    resolved before the fetch was fixed. Rate-limited; saves in batches.
    Only touches bets missing the field, so it self-terminates after one pass."""
    import time as _t
    _t.sleep(15)   # let startup settle before hitting the MLB Stats API
    with _bets_lock:
        # Also re-check receiving-yards bets stored with the receptions label
        # ("2 Rec"): the NFL series-prefix bug (fixed 2026-10-23) wrote the wrong
        # stat. Display-only annotation -- stake/classification/P&L untouched.
        def _wrong_nfl_recyds(b):
            ar = b.get("actual_result") or ""
            return (b.get("ticker", "").upper().startswith("KXNFLRECYDS")
                    and ar != "" and not ar.endswith("Rec Yds"))
        todo = [b for b in _bets
                if b.get("status") in ("won", "lost")
                and _wants_actual_result(b)
                and (not b.get("actual_result") or _wrong_nfl_recyds(b))
                and not b.get("ticker", "").upper().startswith("KXMLBHR")]
    if not todo:
        return
    print(f"  [backfill] filling actual_result for {len(todo)} settled prop/WNBA-total bets…")
    filled = 0
    for i, b in enumerate(todo):
        try:
            res = _fetch_actual_stat(b)
        except Exception:
            res = None
        if res:
            with _bets_lock:
                for x in _bets:
                    if x["id"] == b["id"]:
                        x["actual_result"] = res
                        break
            filled += 1
        _t.sleep(0.4)   # rate-limit the MLB Stats API
        if (i + 1) % 20 == 0:
            with _bets_lock:
                _save_bets(_bets)
    with _bets_lock:
        _save_bets(_bets)
    print(f"  [backfill] done — filled {filled}/{len(todo)}")


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import webbrowser

    _bg_threads: list = []   # tracked by watchdog

    def _start_bg_threads():
        """Start (or restart) all background threads. Called on launch and by watchdog."""
        specs = [
            ("scan",        _background_loop),
            ("odds",        _background_odds_loop),
            ("wnba-odds",   _background_wnba_odds_loop),
            ("resolution",  _background_resolution_loop),
            ("clv-capture", _background_clv_capture_loop),
            ("clv-mid",     _background_clv_mid_loop),
            # wc-watcher REMOVED 2026-07-29: was spamming Discord (its keyword
            # search hit the generic /events feed and matched any "soccer"/
            # "football" title). Obsolete anyway — it existed to prompt building
            # the soccer scanner, which is built (and paused), and the next World
            # Cup is ~4 years out. Loop fn + state file left in place, just not started.
        ]
        _bg_threads.clear()
        for name, target in specs:
            th = threading.Thread(target=target, name=name, daemon=True)
            th.start()
            _bg_threads.append((name, target, th))
        return _bg_threads

    def _watchdog_loop():
        """
        Two-mode thread monitor — runs every 60 s:

        Mode 1 — Dead thread:  is_alive() == False  → restart immediately
        Mode 2 — Hung thread:  is_alive() == True but _state["last_scan"] is
                               > _SCAN_STALE_MINUTES old during game hours.
                               A hung thread blocks on a network call and never
                               increments the scan counter, so is_alive() lies.
                               We fire a Discord alert and force-restart anyway.
        """
        global _scan_stale_alerted, _watchdog_last_tick
        while True:
            time.sleep(60)
            try:
                _watchdog_last_tick = time.time()

                # ── Mode 1: restart dead threads ─────────────────────────────
                for i, (name, target, th) in enumerate(_bg_threads):
                    if not th.is_alive():
                        print(f"  ⚠️  Thread '{name}' died — restarting...")
                        new_th = threading.Thread(target=target, name=name, daemon=True)
                        new_th.start()
                        _bg_threads[i] = (name, target, new_th)

                # ── Mode 2: detect hung scan thread (alive but not scanning) ─
                in_game_hours = 10 <= _et_hour() <= 20   # 10 AM – 8 PM ET (pre-game window only)

                with _lock:
                    last_scan_iso = _state.get("last_scan")

                stale_min = None
                if last_scan_iso:
                    try:
                        last_dt   = datetime.fromisoformat(last_scan_iso)
                        # make naive UTC comparable
                        now_utc   = datetime.now(timezone.utc)
                        if last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        stale_min = (now_utc - last_dt).total_seconds() / 60
                    except Exception:
                        pass

                # ── Mode 3: cold-start failure — last_scan still None after 10 min ─
                # Happens when the odds thread fails its very first fetch on boot.
                # Scan thread keeps skipping ("cache cold") forever with no alert.
                global _cold_start_alerted
                uptime_min = (time.time() - _BOOT_TIME) / 60
                if last_scan_iso is None and in_game_hours and uptime_min > 10:
                    if not _cold_start_alerted:
                        _cold_start_alerted = True
                        print(f"  🚨 Cold-start failure — scanner has never completed a scan "
                              f"({uptime_min:.0f} min uptime). Odds cache likely failed on boot.")
                        _send_scan_stale_alert(uptime_min)
                elif last_scan_iso is not None:
                    _cold_start_alerted = False   # clear once first scan succeeds

                if stale_min is not None and in_game_hours:
                    if stale_min >= _SCAN_STALE_MINUTES:
                        if not _scan_stale_alerted:
                            _scan_stale_alerted = True
                            print(f"  🚨 Scan thread hung — {stale_min:.0f} min since last scan. "
                                  f"Force-restarting...")
                            _send_scan_stale_alert(stale_min)
                            # Force-start a fresh scan thread (old one may still be alive but
                            # effectively blocked; daemon threads can't be killed, but the new
                            # thread will take over and both produce scans — harmless duplicate)
                            for i, (name, target, th) in enumerate(_bg_threads):
                                if name == "scan":
                                    new_th = threading.Thread(
                                        target=target, name="scan-restart", daemon=True
                                    )
                                    new_th.start()
                                    _bg_threads[i] = (name, target, new_th)
                                    print(f"  Scan thread force-restarted (old thread left to drain)")
                                    break
                    else:
                        # Scan is fresh — clear stale flag
                        if _scan_stale_alerted:
                            _scan_stale_alerted = False
                            print(f"  ✓ Scan thread recovered — last scan {stale_min:.1f} min ago")

            except Exception as _wd_exc:
                # Never let the watchdog die — log and continue
                print(f"  ⚠️  Watchdog internal error (continuing): {_wd_exc}")

    _start_bg_threads()

    # Watchdog monitors all bg threads and revives any that die
    tw = threading.Thread(target=_watchdog_loop, name="watchdog", daemon=True)
    tw.start()

    # Daily on-volume backup of the bet record + logs (see _run_data_backup)
    threading.Thread(target=_backup_loop, name="data-backup", daemon=True).start()

    # One-time backfill of actual_result on pre-fix settled prop bets
    threading.Thread(target=_backfill_actual_results, name="backfill-results", daemon=True).start()

    # Live in-game stats for IN PLAY open prop bets
    threading.Thread(target=_live_stats_loop, name="live-stats", daemon=True).start()

    class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True   # don't block shutdown on open connections

    # On Railway/cloud bind to 0.0.0.0 so the health-check can reach us;
    # locally keep it on 127.0.0.1 for security.
    bind_host = "0.0.0.0" if os.environ.get("RAILWAY_ENVIRONMENT") else "127.0.0.1"
    server = ThreadedHTTPServer((bind_host, PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"  Kalshi EV Scanner UI running at {url}")
    print(f"  Kalshi scan : every {REFRESH_SECONDS}s  (0 credits — cached odds)")
    print(f"  Odds refresh: 4min peak / 8min overnight  (2 credits/call — spreads+totals)")
    print(f"  Props scan  : every 4h, 2 markets  (~2 credits/event)")
    print(f"  CLV capture : every {CLV_CAPTURE_SECONDS}s  (0 credits — Kalshi-only)")
    print(f"  Est. monthly: ~18,570 credits  (budget: 20,000)  |  Ctrl-C to stop\n")
    # Only open browser if running on a local desktop (not a headless VPS)
    if os.environ.get("DISPLAY") or sys.platform == "darwin":
        try:
            webbrowser.open(url)
        except Exception:
            pass   # headless — no browser available, that's fine

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")
