#!/usr/bin/env python3
# Copyright 2026 Freiquell e.V., Fichtestraße 1-4, 08451 Crimmitschau, GERMANY www.rimbaud.io
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plan the next Uniswap ladder step. This does not send a swap.

UP buys the next larger clip and keeps the coins.
DOWN sells that same clip back. interval_sec is the pause between steps.

The market and the clip sizes are the controller row in SQLite.
A run rewrites the status file with the next planned clip and then exits.
It does not call Gateway, import a key, or start a container.
A fill is what would move the rung. This process does not fill.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import matrix_store  # noqa: E402

BOT = "hummingbot-uniswap-ladder"
STATUS_NAME = "uniswap_ladder_status.json"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def fail(msg: str) -> None:
    emit({"ok": False, "sent": False, "error": msg})
    raise SystemExit(1)


def clamp(value, lo, hi, default):
    try:
        n = float(value)
    except (TypeError, ValueError):
        n = float(default)
    if n < lo:
        n = lo
    if n > hi:
        n = hi
    return n


def clips(first: float, step: float, top: float) -> list[float]:
    out = []
    x = round(first, 2)
    guard = 0
    while x <= top + 1e-9 and guard < 400:
        out.append(x)
        x = round(x + step, 2)
        guard += 1
    return out


def read_rung(path: Path) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        rung = int(data.get("rung") or 0)
    except (TypeError, ValueError):
        return 0
    return rung if rung > 0 else 0


def main() -> None:
    if len(sys.argv) > 1:
        fail("no arguments. this planner does not send")
    matrix_store.init(str(repo_root() / "conf" / "matrix.db"))
    row = matrix_store.kv_map(BOT)
    if not isinstance(row, dict):
        row = {}
    direction = str(row.get("direction") or "UP").upper()
    if direction not in ("UP", "DOWN"):
        direction = "UP"
    interval = int(clamp(row.get("interval_sec"), 3, 120, 10))
    first = round(clamp(row.get("first_usd"), 0.01, 5, 0.05), 2)
    step = round(clamp(row.get("step_usd"), 0.01, 5, 0.05), 2)
    top = round(clamp(row.get("top_usd"), 0.05, 25, 1.0), 2)
    if top < first:
        top = first
    ladder = clips(first, step, top)
    symbol = str(row.get("symbol") or "").strip() or "token"
    quote = str(row.get("quote") or "").strip() or "quote"
    chain = str(row.get("chain") or "").strip() or "chain"
    token = row.get("token")
    have_token = isinstance(token, str) and token.startswith("0x") and len(token) == 42

    path = repo_root() / "conf" / STATUS_NAME
    rung = read_rung(path)
    if rung > len(ladder):
        rung = len(ladder)

    action = "hold"
    nxt = 0.0
    if not ladder:
        note = "no clips. set First $, Step $, and Top $."
    elif direction == "UP" and rung >= len(ladder):
        action = "top"
        note = "UP is at the top. Coins stay. No order."
    elif direction == "UP":
        action = "buy"
        nxt = ladder[rung]
        note = (
            f"UP next buy ${nxt:.2f} of {symbol} after {interval}s. "
            "Coins stay. Not sent."
        )
    elif rung <= 0:
        action = "empty"
        note = "DOWN has nothing to sell yet. No order."
    else:
        action = "sell"
        nxt = ladder[rung - 1]
        note = (
            f"DOWN next sell ${nxt:.2f} of {symbol} after {interval}s. "
            "Not sent."
        )
    if not have_token:
        note = "No token saved. " + note

    status = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "ready": False,
        "wallet_ok": False,
        "sending": False,
        "equity_usd": 0,
        "free_usd": 0,
        "positions": {},
        "direction": direction,
        "interval_sec": interval,
        "first_usd": first,
        "step_usd": step,
        "top_usd": top,
        "n_clips": len(ladder),
        "rung": rung,
        "next_action": action,
        "next_clip_usd": nxt,
        "symbol": symbol,
        "quote": quote,
        "chain": chain,
        "note": note,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    emit({
        "ok": True,
        "sent": False,
        "direction": direction,
        "interval_sec": interval,
        "next_action": action,
        "next_clip_usd": nxt,
        "n_clips": len(ladder),
        "rung": rung,
        "symbol": symbol,
        "quote": quote,
        "chain": chain,
        "note": note,
    })


if __name__ == "__main__":
    main()
