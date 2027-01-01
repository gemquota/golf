#!/usr/bin/env python3
"""Create a filtered version of the full golf bonus CSV.

Filters (Dayne, 2027-01-01), applied in order:
  1. Remove rows with amount < 0.4.
  2. ratio = minimum withdrawal / amount. If 1 < ratio < 5 and the
     name contains neither 'commission' nor 'downline' (case-insensitive),
     remove the row.
  3. If ratio > 30, remove the row.

Minimum withdrawal source, in order: effective_minwithdraw, minwithdraw,
site_minwithdraw (whichever column exists and parses first). Rows whose
amount or minimum withdrawal cannot be parsed are kept (except a parsed
amount < 0.4, rule 1) and counted as uncomputable, never silently dropped.

Usage:
  python3 filter_bonuses.py [input.csv] [output.csv]
Defaults: Dayne_Bonuses.csv -> Dayne_Bonuses_Filtered.csv
"""
from __future__ import annotations

import csv
import math
import sys
from pathlib import Path

MIN_AMOUNT = 0.4
RATIO_LOW, RATIO_HIGH = 1.0, 5.0
RATIO_MAX = 30.0
KEEP_WORDS = ("commission", "downline")
MINWITHDRAW_COLUMNS = ("effective_minwithdraw", "minwithdraw", "site_minwithdraw")


def num(value):
    try:
        x = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def min_withdrawal(row):
    for col in MINWITHDRAW_COLUMNS:
        value = num(row.get(col))
        if value is not None:
            return value
    return None


def keep_row(row):
    """Return (keep: bool, reason: str)."""
    amount = num(row.get("amount"))
    if amount is not None and amount < MIN_AMOUNT:
        return False, "amount_under_0.4"
    minimum = min_withdrawal(row)
    if amount is None or amount == 0 or minimum is None:
        return True, "uncomputable_kept"
    ratio = minimum / amount
    if ratio > RATIO_MAX:
        return False, "ratio_over_30"
    if RATIO_LOW < ratio < RATIO_HIGH:
        name = str(row.get("name") or "").lower()
        if not any(word in name for word in KEEP_WORDS):
            return False, "ratio_1_to_5_no_commission_downline"
    return True, "kept"


def filter_csv(in_path, out_path):
    in_path, out_path = Path(in_path), Path(out_path)
    counts = {"total": 0, "kept": 0, "amount_under_0.4": 0,
              "ratio_1_to_5_no_commission_downline": 0, "ratio_over_30": 0,
              "uncomputable_kept": 0}
    with in_path.open(newline="", encoding="utf-8") as src:
        reader = csv.DictReader(src)
        rows = list(reader)
        fields = reader.fieldnames or []
    kept = []
    for row in rows:
        counts["total"] += 1
        keep, reason = keep_row(row)
        if keep:
            kept.append(row)
            counts["kept"] += 1
            if reason == "uncomputable_kept":
                counts["uncomputable_kept"] += 1
        else:
            counts[reason] += 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as dst:
        writer = csv.DictWriter(dst, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(kept)
    return counts


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "Dayne_Bonuses.csv"
    dst = sys.argv[2] if len(sys.argv) > 2 else "Dayne_Bonuses_Filtered.csv"
    result = filter_csv(src, dst)
    print(f"{src} -> {dst}: {result['kept']}/{result['total']} kept "
          f"(removed: amount<0.4={result['amount_under_0.4']}, "
          f"ratio1-5={result['ratio_1_to_5_no_commission_downline']}, "
          f"ratio>30={result['ratio_over_30']}; "
          f"uncomputable kept={result['uncomputable_kept']})")
