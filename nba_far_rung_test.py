#!/usr/bin/env python3
"""Read-only report for the 2-rung off-line NBA threes SHADOW test (started 2026-12-14).

Cohort = bets tagged `far_rung_test` by the scanner (new 2-rung off-line KXNBA3PT bets
flagged after the test shipped; all $0 shadow). Pre-registered promotion rule (see
NBA_FAR_TEST_PROMOTE_N in kalshi_ev_ui.py): at >= 30 settled bets, flat units > 0 AND
wins beat the price-implied expectation with z >= 1. Otherwise the 1-rung rule stands.
Promotion is a separate, deliberate change -- this script never changes anything.

Usage:  python3 nba_far_rung_test.py [path/to/ev_bets.json]
Runs against the Railway volume copy with:
  railway ssh --service evscanner "python3 /app/nba_far_rung_test.py /app/ev_bets.json"
(on Railway the live file is the one the app loads -- pass its path explicitly).
"""
import json
import math
import sys

PROMOTE_N = 30


def main(path):
    bets = json.load(open(path))
    bets = bets if isinstance(bets, list) else bets.get("bets", bets)
    cohort = [b for b in bets if b.get("far_rung_test") and not b.get("correlated")]
    settled = [b for b in cohort if b.get("status") in ("won", "lost")]
    openb = [b for b in cohort if b.get("status") not in ("won", "lost")]
    print(f"2-rung threes test cohort: {len(cohort)} bets ({len(settled)} settled, {len(openb)} open)")
    if not settled:
        print("No settled bets yet.")
        return
    n = len(settled)
    wins = sum(1 for b in settled if b["status"] == "won")
    price = [b["kalshi_price"] for b in settled]
    exp = sum(price)
    var = sum(p * (1 - p) for p in price)
    z = (wins - exp) / math.sqrt(var) if var else 0.0
    units = [b["unit_pnl"] for b in settled if b.get("unit_pnl") is not None]
    print(f"  wins {wins}/{n} ({100*wins/n:.1f}%)  expected at price {exp:.1f} ({100*exp/n:.1f}%)  z={z:.2f}")
    print(f"  flat units {sum(units):+.2f}  ({sum(units)/len(units):+.3f}/bet)")
    if n < PROMOTE_N:
        print(f"  Verdict: keep collecting ({n}/{PROMOTE_N} settled). Rule stands.")
    elif sum(units) > 0 and z >= 1.0:
        print("  Verdict: meets the pre-registered bar -> candidate for a per-stat max-rungs=2 change (needs approval).")
    else:
        print("  Verdict: does NOT meet the bar -> 1-rung rule stands for threes.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "ev_bets.json")
