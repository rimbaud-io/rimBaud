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

"""Uniswap ladder on Robinhood Chain.

No arguments rewrites the status file with the live wallet and the next clip.
It does not send a ladder clip. --book does the same read. If the token price
has fallen by the armed stop from its high, that read sells the whole token
balance for MSTR. The first valid price only arms the high and does not sell.
--step sends the next buy or sell. On an UP buy, if MSTR does not cover the
remaining clips, --step first swaps Robinhood ETH into as much of that MSTR
as the wallet can pay, then sends the clip. On a DOWN sell, a rung of 0 still
sells when the wallet holds the token: the clips that fit in that balance are
the ones that sell. If the token does not cover the clips already bought,
--step first swaps MSTR into that token. A quote that comes back a bit short
is raised until its minimum covers the clip, or the gas reserve stops it.
--continue waits one interval, then keeps sending until the ladder finishes
or the pid file is removed.

The key stays in SQLite. A swap is signed inside the Hummingbot image and
only the transaction hash comes back. --sell-token 20 or 50 sells that
share of the BITCOIN token for MSTR and leaves the rung where it is.
The stop percent is a drop in the token price. It sells the whole balance
for MSTR once and does not buy the token back.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import matrix_store  # noqa: E402

BOT = "hummingbot-uniswap-ladder"
STATUS_NAME = "uniswap_ladder_status.json"
PID_NAME = "uniswap_ladder.pid"
LOCK_NAME = "uniswap_ladder.lock"
RPC = "https://rpc.mainnet.chain.robinhood.com"
CHAIN_ID = 4663
WETH = ""
NATIVE = "0x0000000000000000000000000000000000000000"
NATIVE_MARK = ""
# Robinhood gas is a fraction of a cent. A 0.003 ETH hold blocked the next
# clip: 0.0059 ETH left only 0.0029 spendable, and that quote could not buy
# the $8.33 of MSTR. 0.0005 ETH still covers a gas spike.
GAS_RESERVE_ETH = 0.0005
# One clip's gas is about 0.000006 ETH. This floor covers a few clips.
GAS_TX_ETH = 0.00002
# $5/$5/$20 is about $50. Cap the ETH swap so that ladder fits and gas remains.
MAX_FUND_ETH = 0.024
FUND_BUFFER = 1.15
# Spare ETH on the cover line is haircut so 5% slippage does not look funded.
COVER_HAIRCUT = 0.92
QUOTES = {
    "MSTR": "",
}
IMAGE = "hummingbot/hummingbot:latest"
PY = "/opt/conda/envs/hummingbot/bin/python"
HUNTERS = (
    "hummingbot-dman-maker",
    "hummingbot-helliot",
    "hummingbot-hl",
)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def fail(msg: str) -> None:
    emit({"ok": False, "sent": False, "continue": False, "error": msg, "note": msg})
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


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def read_rung_state(path: Path) -> tuple[int, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0, False
    if not isinstance(data, dict):
        return 0, False
    try:
        rung = int(data.get("rung") or 0)
    except (TypeError, ValueError):
        rung = 0
    if rung < 0:
        rung = 0
    return rung, bool(data.get("rung_lock"))


def read_rung(path: Path) -> int:
    rung, _locked = read_rung_state(path)
    return rung


def sl_pct_of(row: dict) -> float:
    return clamp(row.get("sl_roe_pct"), 1, 90, 20)


def read_sl_mark(path: Path) -> float:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return 0.0
    if not isinstance(data, dict):
        return 0.0
    try:
        mark = float(data.get("sl_mark") or 0)
    except (TypeError, ValueError):
        return 0.0
    if mark <= 0 or mark > 1:
        return 0.0
    return mark


def token_price_ok(book: dict) -> bool:
    try:
        token_px = float(book.get("token_px") or 0)
        mstr_px = float(book.get("mstr_px") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < token_px <= 1 and 20 <= mstr_px <= 5000


def clips_covered(first: float, step: float, top: float, usd: float) -> int:
    """How many clips, from the small end, this token balance can sell."""
    total = 0.0
    n = 0
    for clip in clips(first, step, top):
        if total + clip > usd + 0.009:
            break
        total += clip
        n += 1
    return n


def rpc(method: str, params: list) -> str:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        RPC, data=body, headers={"Content-Type": "application/json", "User-Agent": "rimbaud-ladder"}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    if data.get("error"):
        raise RuntimeError("rpc failed")
    return data["result"]


def pad_addr(addr: str) -> str:
    return addr.lower().replace("0x", "").rjust(64, "0")


def pad_word(n: int) -> str:
    return format(int(n), "x").rjust(64, "0")


def erc20_balance(token: str, holder: str) -> int:
    data = "0x70a08231" + pad_addr(holder)
    return int(rpc("eth_call", [{"to": token, "data": data}, "latest"]), 16)


def erc20_allowance(token: str, holder: str, spender: str) -> int:
    data = "0xdd62ed3e" + pad_addr(holder) + pad_addr(spender)
    return int(rpc("eth_call", [{"to": token, "data": data}, "latest"]), 16)


def approve_data(spender: str, amount: int) -> str:
    return "0x095ea7b3" + pad_addr(spender) + pad_word(amount)


def same_token(got: str, want: str) -> bool:
    g = (got or "").lower()
    w = (want or "").lower()
    if g == w:
        return True
    native = {NATIVE, NATIVE_MARK}
    return g in native and w in native


def parse_int(value, default: int = 0) -> int:
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if not text:
        return default
    try:
        if text.startswith("0x") or text.startswith("-0x"):
            return int(text, 16)
        return int(text)
    except (TypeError, ValueError):
        return default


def ladder_rung(plan: dict) -> tuple[list[float], int]:
    ladder = clips(plan["first_usd"], plan["step_usd"], plan["top_usd"])
    rung = plan["rung"] if isinstance(plan.get("rung"), int) else 0
    if rung < 0:
        rung = 0
    if rung > len(ladder):
        rung = len(ladder)
    return ladder, rung


def remaining_buy_usd(plan: dict) -> float:
    ladder, rung = ladder_rung(plan)
    return float(sum(ladder[rung:]))


def remaining_sell_usd(plan: dict) -> float:
    """Clips already bought. DOWN can sell these. Later clips are not sold yet."""
    ladder, rung = ladder_rung(plan)
    return float(sum(ladder[:rung]))


def price_usd(addr: str) -> float:
    url = "https://api.dexscreener.com/latest/dex/tokens/" + addr
    req = urllib.request.Request(url, headers={"User-Agent": "rimbaud-ladder", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    best = 0.0
    liq = -1.0
    for pair in data.get("pairs") or []:
        if str(pair.get("chainId") or "") != "robinhood":
            continue
        try:
            px = float(pair.get("priceUsd") or 0)
            depth = float((pair.get("liquidity") or {}).get("usd") or 0)
        except (TypeError, ValueError):
            continue
        if px > 0 and depth >= liq:
            best = px
            liq = depth
    return best


def wallet_row() -> tuple[str, str]:
    import sqlite3

    con = sqlite3.connect(f"file:{repo_root() / 'conf' / 'matrix.db'}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT address, keystore FROM venue_wallet WHERE id=?",
            ("uniswap-ethereum",),
        ).fetchone()
    finally:
        con.close()
    if not row or not isinstance(row[0], str) or not row[0].startswith("0x"):
        fail("uniswap wallet is not in sqlite")
    return row[0], row[1]


def plan_from_row(row: dict, rung: int) -> dict:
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
    if rung > len(ladder):
        rung = len(ladder)
    symbol = str(row.get("symbol") or "").strip() or "token"
    quote = str(row.get("quote") or "").strip() or "quote"
    chain = str(row.get("chain") or "").strip() or "robinhood"
    token = row.get("token") if isinstance(row.get("token"), str) else ""
    action = "hold"
    nxt = 0.0
    if not ladder:
        note = "no clips. set First $, Step $, and Top $."
    elif direction == "UP" and rung >= len(ladder):
        action = "top"
        note = "UP is at the top. Coins stay."
    elif direction == "UP":
        action = "buy"
        nxt = ladder[rung]
        note = f"UP next buy ${nxt:.2f}. Coins stay."
    elif rung <= 0:
        action = "empty"
        note = "DOWN has nothing to sell yet."
    else:
        action = "sell"
        nxt = ladder[rung - 1]
        note = f"DOWN next sell ${nxt:.2f}."
    have_token = token.startswith("0x") and len(token) == 42
    if not have_token:
        note = "No token saved. " + note
    return {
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
        "token": token if have_token else "",
        "note": note,
        "have_token": have_token,
    }


def read_book(address: str, token: str, quote_addr: str) -> dict:
    eth = int(rpc("eth_getBalance", [address, "latest"]), 16) / 1e18
    mstr = erc20_balance(quote_addr, address) / 1e18 if quote_addr else 0.0
    held = erc20_balance(token, address) / 1e18 if token else 0.0
    eth_px = price_usd(WETH)
    mstr_px = price_usd(quote_addr) if quote_addr else 0.0
    tok_px = price_usd(token) if token else 0.0
    eth_usd = eth * eth_px
    mstr_usd = mstr * mstr_px
    tok_usd = held * tok_px
    return {
        "eth": eth,
        "eth_usd": eth_usd,
        "mstr": mstr,
        "mstr_usd": mstr_usd,
        "token_amt": held,
        "token_usd": tok_usd,
        "eth_px": eth_px,
        "mstr_px": mstr_px,
        "token_px": tok_px,
        "equity_usd": eth_usd + mstr_usd + tok_usd,
        "free_usd": eth_usd + mstr_usd,
    }


def hold_reason(note: str) -> str:
    """A refused start must stay on the card. The book refresh used to wipe it."""
    marks = ("No swap", "too little", "not quoted", "not confirmed", "rejected", "balance read failed")
    found = ""
    chunk = ""
    text_in = note or ""
    for i, ch in enumerate(text_in):
        boundary = ch == "." and (i + 1 == len(text_in) or text_in[i + 1] == " ")
        if not boundary:
            chunk += ch
            continue
        text = " ".join(chunk.split())
        if text and any(m in text for m in marks):
            found = text + "."
            break
        chunk = ""
    if not found:
        text = " ".join(chunk.split())
        if text and any(m in text for m in marks):
            found = text + "."
    return found


def fmt_amt(n: float) -> str:
    a = abs(n)
    if a >= 1000:
        return f"{n:,.2f}"
    if a >= 1:
        return f"{n:.4f}"
    return f"{n:.6f}"


def funds_note(book: dict, quote: str, symbol: str) -> str:
    return (
        f"Robinhood {fmt_amt(book['eth'])} ETH (${book['eth_usd']:.2f})  "
        f"{fmt_amt(book['mstr'])} {quote} (${book['mstr_usd']:.2f})  "
        f"{fmt_amt(book['token_amt'])} {symbol} (${book['token_usd']:.2f})"
    )


def cover_state(plan: dict, book: dict) -> dict:
    """What the wallet can trade, without sending. Buys use MSTR plus spare ETH."""
    ladder, rung = ladder_rung(plan)
    buy_need = float(sum(ladder[rung:]))
    sell_need = float(sum(ladder[:rung]))
    full_sell = float(sum(ladder))
    eth_px = float(book.get("eth_px") or 0)
    mstr_usd = float(book.get("mstr_usd") or 0)
    token_usd = float(book.get("token_usd") or 0)
    eth = float(book.get("eth") or 0)
    eth_usd = float(book.get("eth_usd") or 0)
    spendable = max(0.0, eth - GAS_RESERVE_ETH)
    cap = spendable if spendable < MAX_FUND_ETH else MAX_FUND_ETH
    eth_buy = cap * eth_px * COVER_HAIRCUT if eth_px > 0 else 0.0
    buy_have = mstr_usd + eth_buy
    action = plan.get("next_action")
    nxt = float(plan.get("next_clip_usd") or 0)
    gas_ok = eth + 1e-12 >= GAS_TX_ETH
    if action == "buy":
        next_ok = gas_ok and buy_have + 0.009 >= nxt
    elif action == "sell":
        next_ok = gas_ok and token_usd + 0.009 >= nxt
    else:
        next_ok = gas_ok
    buys_ok = gas_ok and buy_have + 0.009 >= buy_need
    sells_ok = gas_ok and token_usd + 0.009 >= sell_need
    symbol = str(plan.get("symbol") or "token")
    if full_sell > 0 and token_usd + 0.009 >= full_sell:
        sell_txt = f"{symbol} ${token_usd:.2f} covers every sell"
    else:
        sell_txt = f"{symbol} ${token_usd:.2f}/${sell_need:.2f} sells"
    gas_txt = f"ETH ${eth_usd:.2f} gas {'ok' if gas_ok else 'short'}"
    mstr_txt = f"MSTR ${mstr_usd:.2f} on hand, ${buy_have:.2f} buy power/${buy_need:.2f} buys"
    line = f"{gas_txt}. {mstr_txt}. {sell_txt}"
    if not gas_ok:
        line += ". Next trade needs ETH for gas."
        short = f"ETH gas short, MSTR ${mstr_usd:.2f}"
    elif buys_ok and sells_ok:
        line += ". Trades ok."
        short = f"ETH gas ok, MSTR ${mstr_usd:.2f} ok"
    elif next_ok:
        line += ". Next trade ok."
        short = f"ETH gas ok, MSTR ${mstr_usd:.2f}, next ok"
    else:
        line += ". Next trade needs more."
        short = f"ETH gas ok, MSTR ${mstr_usd:.2f} short"
    return {
        "buy_have_usd": round(buy_have, 2),
        "buy_need_usd": round(buy_need, 2),
        "sell_have_usd": round(token_usd, 2),
        "sell_need_usd": round(sell_need, 2),
        "sell_ladder_usd": round(full_sell, 2),
        "mstr_usd": round(mstr_usd, 2),
        "eth_usd": round(eth_usd, 2),
        "gas_ok": gas_ok,
        "buys_ok": buys_ok,
        "sells_ok": sells_ok,
        "next_ok": next_ok,
        "line": line,
        "short": short,
    }


def write_status(plan: dict, address: str, book: dict | None, extra: str = "") -> dict:
    path = repo_root() / "conf" / STATUS_NAME
    note = plan["note"]
    if book:
        note = funds_note(book, plan["quote"], plan["symbol"]) + ". " + note
    if extra:
        note = extra + " " + note
    status = {
        "ts": now_utc(),
        "ready": bool(book) and plan["have_token"],
        "wallet_ok": bool(book),
        "sending": False,
        "equity_usd": round(book["equity_usd"], 4) if book else 0,
        "free_usd": round(book["free_usd"], 4) if book else 0,
        "wallet": address,
        "positions": {},
        "balances": {
            "eth": book["eth"] if book else 0,
            "eth_usd": book["eth_usd"] if book else 0,
            "quote": book["mstr"] if book else 0,
            "quote_usd": book["mstr_usd"] if book else 0,
            "token": book["token_amt"] if book else 0,
            "token_usd": book["token_usd"] if book else 0,
        },
        "direction": plan["direction"],
        "interval_sec": plan["interval_sec"],
        "first_usd": plan["first_usd"],
        "step_usd": plan["step_usd"],
        "top_usd": plan["top_usd"],
        "n_clips": plan["n_clips"],
        "rung": plan["rung"],
        "next_action": plan["next_action"],
        "next_clip_usd": plan["next_clip_usd"],
        "symbol": plan["symbol"],
        "quote": plan["quote"],
        "chain": "robinhood",
        "note": note,
    }
    if plan.get("rung_lock"):
        status["rung_lock"] = True
    try:
        mark = float(plan.get("sl_mark") or 0)
    except (TypeError, ValueError):
        mark = 0.0
    if 0 < mark <= 1:
        slp = clamp(plan.get("sl_pct"), 1, 90, 20)
        status["sl_mark"] = mark
        status["sl_pct"] = slp
        if "Sold all" not in note:
            note = note + f" Stop {slp:.0f}% under the high."
            status["note"] = note
    if book:
        status["cover"] = cover_state(plan, book)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return status


def down_from_holding(row: dict, plan: dict, book: dict | None, locked: bool) -> dict:
    """DOWN with a cleared rung sells the clips the token balance covers.

    Reset keeps the lock, so a book refresh does not put the rung back.
    START calls this with the lock off and counts the coins again.
    """
    if locked and plan["rung"] <= 0:
        held = dict(plan)
        held["rung_lock"] = True
        return held
    if plan["direction"] != "DOWN" or plan["rung"] > 0 or not book:
        return plan
    covered = clips_covered(
        plan["first_usd"], plan["step_usd"], plan["top_usd"], float(book.get("token_usd") or 0)
    )
    if covered <= 0:
        return plan
    fresh = plan_from_row(row, covered)
    fresh["rung_lock"] = False
    return fresh


def load_plan(count_holding: bool = False, honor_lock: bool = True) -> tuple[dict, str, dict | None, str]:
    matrix_store.init(str(repo_root() / "conf" / "matrix.db"))
    row = matrix_store.kv_map(BOT)
    if not isinstance(row, dict):
        row = {}
    path = repo_root() / "conf" / STATUS_NAME
    rung, locked = read_rung_state(path)
    plan = plan_from_row(row, rung)
    address, _keystore = wallet_row()
    quote_addr = QUOTES.get(plan["quote"].upper(), "")
    book = None
    err = ""
    try:
        book = read_book(address, plan["token"], quote_addr)
    except Exception:
        err = "Robinhood balance read failed."
    if locked and plan["rung"] <= 0:
        plan["rung_lock"] = True
    if count_holding and book and not err:
        plan = down_from_holding(row, plan, book, bool(plan.get("rung_lock")) and honor_lock)
    plan["sl_pct"] = sl_pct_of(row)
    plan["sl_mark"] = read_sl_mark(path)
    return plan, address, book, err


def with_lock(wait: bool):
    import fcntl

    path = repo_root() / "conf" / LOCK_NAME
    fh = open(path, "a", encoding="utf-8")
    flags = fcntl.LOCK_EX
    if not wait:
        flags |= fcntl.LOCK_NB
    try:
        fcntl.flock(fh.fileno(), flags)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def consider_stop(plan: dict, book: dict | None) -> str:
    """Arm the high token price. Sell only after a later drop of the stop percent."""
    if not book or not token_price_ok(book):
        return ""
    try:
        token_usd = float(book.get("token_usd") or 0)
        px = float(book.get("token_px") or 0)
    except (TypeError, ValueError):
        return ""
    if token_usd < 1 or px <= 0:
        return ""
    try:
        mark = float(plan.get("sl_mark") or 0)
    except (TypeError, ValueError):
        mark = 0.0
    sl = clamp(plan.get("sl_pct"), 1, 90, 20)
    plan["sl_pct"] = sl
    if mark <= 0 or mark > 1:
        plan["sl_mark"] = px
        return ""
    if px > mark:
        plan["sl_mark"] = px
        return ""
    if px <= mark * (1.0 - sl / 100.0):
        return "sell"
    return ""


def liquidate_token(address: str, plan: dict, book: dict) -> dict:
    """Sell the whole token balance for MSTR. Caller holds the lock. Does not buy back."""
    quote_name = str(plan.get("quote") or "")
    quote_addr = QUOTES.get(quote_name.upper(), "")
    symbol = str(plan.get("symbol") or "token")
    sl = clamp(plan.get("sl_pct"), 1, 90, 20)
    stopped = {"ok": False, "sent": False, "note": ""}
    if quote_name.upper() != "MSTR" or not quote_addr:
        stopped["note"] = "quote is not MSTR. No swap."
        return stopped
    if not plan.get("have_token"):
        stopped["note"] = "No token saved. No swap."
        return stopped
    if not token_price_ok(book):
        stopped["note"] = "token price looks wrong. No swap."
        return stopped
    if float(book.get("eth") or 0) + 1e-12 < GAS_TX_ETH:
        stopped["note"] = "too little ETH for gas. No swap."
        return stopped
    token = plan["token"]
    token_px = float(book.get("token_px") or 0)
    mstr_px = float(book.get("mstr_px") or 0)
    try:
        balance = erc20_balance(token, address)
    except Exception:
        stopped["note"] = "balance read failed. No swap."
        return stopped
    amount = balance
    if amount < 10**14:
        stopped["note"] = "token amount is too small. No swap."
        return stopped
    try:
        quoted = quote_swap(address, token, quote_addr, amount)
    except SystemExit:
        raise
    except Exception:
        stopped["note"] = "token to MSTR was not quoted. No swap."
        return stopped
    if quoted.get("native") or parse_int((quoted.get("tx") or {}).get("value")) != 0:
        stopped["note"] = "quote tried to spend ETH. No swap."
        return stopped
    min_out = int(quoted.get("to_amount_min") or 0)
    spent_usd = (amount / 1e18) * token_px
    got_usd = (min_out / 1e18) * mstr_px
    if min_out <= 0 or got_usd + 0.01 < spent_usd * 0.5:
        stopped["note"] = f"No swap: {symbol} to MSTR quote returned less than half."
        return stopped
    txs, why = prepare_swap(address, token, quoted, amount)
    if not txs:
        stopped["note"] = why or "No swap."
        return stopped
    hashes = sign_and_send(txs)
    stopped["ok"] = True
    stopped["sent"] = True
    stopped["tx"] = hashes[-1]
    stopped["note"] = f"{symbol} price fell {sl:.0f}%. Sold all {symbol} for MSTR. {hashes[-1]}"
    return stopped


def refresh(wait_lock: bool) -> dict:
    fh = with_lock(wait_lock)
    if fh is None:
        return {"ok": True, "sent": False, "skipped": True, "note": "ladder busy"}
    try:
        plan, address, book, err = load_plan(True)
        held = ""
        if not err:
            try:
                prev = json.loads((repo_root() / "conf" / STATUS_NAME).read_text(encoding="utf-8"))
                held = hold_reason(str(prev.get("note") or ""))
            except (OSError, json.JSONDecodeError, TypeError):
                held = ""
            # This read worked. A stale "balance read failed" sentence is no longer true.
            if "balance read failed" in held:
                held = ""
        sent_stop = False
        stop_note = ""
        if book and not err and consider_stop(plan, book) == "sell":
            sold = liquidate_token(address, plan, book)
            stop_note = str(sold.get("note") or "")
            sent_stop = bool(sold.get("sent"))
            if sent_stop:
                plan["sl_mark"] = 0.0
                quote_addr = QUOTES.get(str(plan.get("quote") or "").upper(), "")
                try:
                    book = read_book(address, plan["token"], quote_addr)
                except Exception:
                    pass
        status = write_status(plan, address, book, err or stop_note or held)
        return {
            "ok": bool(book),
            "sent": sent_stop,
            "continue": False,
            "note": status["note"],
            "equity_usd": status["equity_usd"],
            "free_usd": status["free_usd"],
            "next_action": plan["next_action"],
            "next_clip_usd": plan["next_clip_usd"],
        }
    finally:
        fh.close()


def quote_swap(address: str, from_token: str, to_token: str, amount: int) -> dict:
    query = urllib.parse.urlencode({
        "fromChain": CHAIN_ID,
        "toChain": CHAIN_ID,
        "fromToken": from_token,
        "toToken": to_token,
        "fromAmount": str(amount),
        "fromAddress": address,
        "slippage": "0.05",
    })
    req = urllib.request.Request(
        "https://li.quest/v1/quote?" + query,
        headers={"User-Agent": "rimbaud-ladder", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode())
    action = data.get("action") or {}
    src = (action.get("fromToken") or {}).get("address") or ""
    dst = (action.get("toToken") or {}).get("address") or ""
    if not same_token(src, from_token) or not same_token(dst, to_token):
        fail("quote was for a different token")
    tx = data.get("transactionRequest") or {}
    if str(tx.get("chainId")) not in ("4663", str(CHAIN_ID)):
        fail("quote was for a different chain")
    if (tx.get("from") or "").lower() != address.lower():
        fail("quote was for a different wallet")
    if not tx.get("to") or not tx.get("data"):
        fail("quote had no transaction")
    native = same_token(from_token, NATIVE)
    value = parse_int(tx.get("value"))
    if native and value != amount:
        fail("quote value did not match")
    if not native and value != 0:
        fail("quote tried to spend ETH")
    est = data.get("estimate") or {}
    spender = est.get("approvalAddress") or tx.get("to")
    return {
        "tx": tx,
        "spender": spender,
        "native": native,
        "to_amount_min": parse_int(est.get("toAmountMin")),
        "to_amount": parse_int(est.get("toAmount")),
    }


def password_from_hunter() -> str:
    for name in HUNTERS:
        try:
            out = subprocess.check_output(
                ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", name],
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.CalledProcessError, FileNotFoundError, OSError):
            continue
        for line in out.splitlines():
            if line.startswith("CONFIG_PASSWORD=") and line.split("=", 1)[1]:
                return line.split("=", 1)[1]
    fail("hummingbot password is not on a running hunter")
    return ""


def sign_and_send(txs: list[dict]) -> list[str]:
    job = repo_root() / "conf" / ".ladder_job.json"
    job.write_text(json.dumps({"txs": txs}), encoding="utf-8")
    os.chmod(job, 0o600)
    pw = password_from_hunter()
    fd, envf = tempfile.mkstemp(prefix="ladder-", dir="/tmp")
    os.write(fd, f"CONFIG_PASSWORD={pw}\n".encode())
    os.close(fd)
    os.chmod(envf, 0o600)
    pw = ""
    inner = r'''
import json, os, sqlite3, binascii, time, urllib.request
from eth_account import Account
pw = os.environ["CONFIG_PASSWORD"]
con = sqlite3.connect("/w/conf/matrix.db")
row = con.execute("SELECT address, keystore FROM venue_wallet WHERE id=?", ("uniswap-ethereum",)).fetchone()
con.close()
secret = Account.decrypt(binascii.unhexlify(row[1]).decode(), pw).decode()
acct = Account.from_key(secret)
if acct.address.lower() != row[0].lower():
    raise SystemExit("address check failed")
job = json.load(open("/w/conf/.ladder_job.json"))
rpc = "https://rpc.mainnet.chain.robinhood.com"

def call(method, params):
    body = json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type":"application/json", "User-Agent":"rimbaud-ladder"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode())
    if data.get("error"):
        raise SystemExit("rpc failed")
    return data["result"]

def hexs(n):
    return hex(int(n))

hashes = []
nonce = int(call("eth_getTransactionCount", [acct.address, "pending"]), 16)
for raw in job["txs"]:
    gas_price = int(call("eth_gasPrice", []), 16)
    quoted = int(str(raw.get("gasPrice") or "0"), 0) if str(raw.get("gasPrice") or "0").startswith("0x") else int(float(raw.get("gasPrice") or 0))
    if quoted > gas_price:
        gas_price = quoted
    gas_price = int(gas_price * 1.2) + 1
    gas = int(str(raw.get("gas") or "0"), 0) if str(raw.get("gas") or "0").startswith("0x") else int(raw.get("gas") or 0)
    if gas < 21000:
        gas = 250000
    tx = {
        "nonce": nonce,
        "gasPrice": gas_price,
        "gas": gas,
        "to": raw["to"],
        "value": int(str(raw.get("value") or "0"), 0),
        "data": raw["data"],
        "chainId": 4663,
    }
    signed = Account.sign_transaction(tx, secret)
    raw_tx = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
    blob = raw_tx.hex()
    if not blob.startswith("0x"):
        blob = "0x" + blob
    txh = call("eth_sendRawTransaction", [blob])
    hashes.append(txh)
    nonce += 1
    ok = False
    for _ in range(80):
        rec = call("eth_getTransactionReceipt", [txh])
        if rec:
            ok = rec.get("status") == "0x1"
            break
        time.sleep(0.5)
    if not ok:
        raise SystemExit("transaction failed " + txh)
secret = ""
print(json.dumps({"ok": True, "txs": hashes}))
'''
    try:
        proc = subprocess.run(
            ["docker", "run", "--rm", "--user", "0",
             "--entrypoint", PY,
             "--env-file", envf,
             "-e", "PYTHONPATH=/home/hummingbot",
             "-v", f"{repo_root()}:/w", "-w", "/w",
             IMAGE, "-c", inner],
            text=True, capture_output=True, timeout=90,
        )
    finally:
        os.unlink(envf)
        try:
            job.unlink()
        except OSError:
            pass
    line = ""
    for row in (proc.stdout or "").splitlines():
        row = row.strip()
        if row.startswith("{") and row.endswith("}"):
            line = row
    if proc.returncode != 0 or not line:
        try:
            safe = []
            for row in (proc.stderr or "").splitlines()[-30:]:
                if "CONFIG_PASSWORD" in row or "keystore" in row.lower():
                    continue
                safe.append(row[:300])
            Path("/tmp/uniswap-ladder-sign.log").write_text(
                "\n".join(safe) + f"\nrc={proc.returncode}\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        fail("swap was not confirmed")
    data = json.loads(line)
    if not data.get("ok"):
        fail("swap was not confirmed")
    return list(data.get("txs") or [])


def raised_input(amount: int, min_out: int, need_out: int, max_in: int) -> int:
    """Next input wei when min_out is short of need_out. Same wei means stop."""
    if need_out <= 0 or min_out >= need_out or min_out <= 0 or amount <= 0:
        return amount
    grown = int(amount * (need_out / min_out) * 1.04) + 1
    if grown <= amount:
        grown = amount + max(amount // 20, 1)
    if grown > max_in:
        grown = max_in
    if grown <= amount:
        return amount
    return grown


def quote_until(address: str, from_token: str, to_token: str, need_out: int, max_in: int, first_in: int) -> dict | None:
    """Raise the input until toAmountMin covers need_out, or max_in is reached. Does not send."""
    if max_in < 10**14:
        return None
    amount = first_in if first_in > 0 else max_in
    if amount < 10**14:
        amount = 10**14
    if amount > max_in:
        amount = max_in
    best = None
    for _ in range(4):
        quoted = quote_swap(address, from_token, to_token, amount)
        quoted = dict(quoted)
        quoted["amount_in"] = amount
        best = quoted
        min_out = int(quoted.get("to_amount_min") or 0)
        grown = raised_input(amount, min_out, need_out, max_in)
        if grown == amount:
            break
        amount = grown
    return best


def router_note(router: str, address: str) -> str:
    got = (router or "").lower()
    if got.startswith("0x") and len(got) == 42 and got not in (address.lower(), NATIVE, NATIVE_MARK):
        return ""
    return "quote router was rejected. No swap."


def prepare_swap(address: str, from_token: str, quoted: dict, amount: int) -> tuple[list | None, str]:
    tx = quoted["tx"]
    why = router_note(tx.get("to") or "", address)
    if why:
        return None, why
    txs = []
    if not quoted.get("native"):
        spender = (quoted.get("spender") or "").lower()
        if not spender.startswith("0x") or len(spender) != 42 or spender in (NATIVE, NATIVE_MARK, address.lower()):
            return None, "quote approval was rejected. No swap."
        if erc20_allowance(from_token, address, spender) < amount:
            txs.append({
                "to": from_token,
                "data": approve_data(spender, amount),
                "value": 0,
                "gas": 120000,
                "gasPrice": "0x0",
            })
    txs.append({
        "to": tx["to"],
        "data": tx["data"],
        "value": parse_int(tx.get("value")),
        "gas": parse_int(tx.get("gasLimit") or tx.get("gas")),
        "gasPrice": str(tx.get("gasPrice") or "0x0"),
    })
    return txs, ""


def await_book(address: str, plan: dict, quote_addr: str, book: dict, key: str) -> dict:
    fresh = book
    for _ in range(8):
        try:
            fresh = read_book(address, plan["token"], quote_addr)
        except Exception:
            time.sleep(0.4)
            continue
        if float(fresh.get(key) or 0) > float(book.get(key) or 0) + 1e-12:
            break
        time.sleep(0.4)
    return fresh


def fund_mstr(address: str, plan: dict, book: dict, quote_addr: str) -> dict:
    """Swap Robinhood ETH to MSTR for the remaining UP clips. The rung stays put.

    The input is raised until the quote minimum covers every remaining buy the
    wallet can pay. The swap is sent when that minimum covers the next clip.
    """
    stopped = {"ok": False, "sent": False, "book": book, "note": ""}
    mstr_px = float(book.get("mstr_px") or 0)
    eth_px = float(book.get("eth_px") or 0)
    if mstr_px < 20 or mstr_px > 5000:
        stopped["note"] = f"MSTR price ${mstr_px:.2f} looks wrong. No swap."
        return stopped
    if eth_px < 200 or eth_px > 20000:
        stopped["note"] = f"ETH price ${eth_px:.2f} looks wrong. No swap."
        return stopped
    remain = remaining_buy_usd(plan)
    if remain <= 0:
        stopped["note"] = "no clips left to fund."
        return stopped
    held_mstr = float(book["mstr"])
    held_usd = held_mstr * mstr_px
    short_usd = remain * FUND_BUFFER - held_usd
    if short_usd <= 0:
        return {"ok": True, "sent": False, "book": book, "note": ""}
    clip_short = float(plan["next_clip_usd"]) / mstr_px - held_mstr
    clip_wei = int(clip_short * 1e18) if clip_short > 0 else 0
    target_wei = int((short_usd / mstr_px) * 1e18)
    try:
        eth_wei = int(rpc("eth_getBalance", [address, "latest"]), 16)
    except Exception:
        stopped["note"] = "Robinhood balance read failed."
        return stopped
    reserve_wei = int(GAS_RESERVE_ETH * 1e18)
    room_wei = eth_wei - reserve_wei
    max_in = room_wei if room_wei < int(MAX_FUND_ETH * 1e18) else int(MAX_FUND_ETH * 1e18)
    if max_in < 10**14:
        stopped["note"] = (
            f"No swap: next buy is ${float(plan['next_clip_usd']):.2f}, "
            f"MSTR on hand is ${held_usd:.2f}, and keeping {GAS_RESERVE_ETH:.4f} ETH for gas leaves too little."
        )
        return stopped
    first_in = int((short_usd / eth_px) * 1.08 * 1e18)
    if first_in > max_in:
        first_in = max_in
    try:
        quoted = quote_until(address, NATIVE, quote_addr, target_wei, max_in, first_in)
    except SystemExit:
        raise
    except Exception:
        stopped["note"] = "ETH to MSTR route was not quoted."
        return stopped
    if not quoted or not quoted.get("native"):
        stopped["note"] = "quote was not a native ETH swap. No swap."
        return stopped
    min_out = int(quoted.get("to_amount_min") or 0)
    amount = int(quoted.get("amount_in") or 0)
    if clip_wei > 0 and min_out < clip_wei and amount < max_in:
        try:
            bigger = quote_until(address, NATIVE, quote_addr, clip_wei, max_in, max_in)
        except SystemExit:
            raise
        except Exception:
            bigger = None
        if bigger and int(bigger.get("to_amount_min") or 0) > min_out:
            quoted = bigger
            min_out = int(quoted.get("to_amount_min") or 0)
            amount = int(quoted.get("amount_in") or 0)
    bought_usd = (min_out / 1e18) * mstr_px
    spent_usd = (amount / 1e18) * eth_px if amount > 0 else 0.0
    if min_out <= 0 or bought_usd + 0.01 < spent_usd * 0.5:
        stopped["note"] = "No swap: ETH to MSTR quote returned less than half the ETH."
        return stopped
    if clip_wei > 0 and min_out < clip_wei:
        bought = (min_out / 1e18) * mstr_px
        need_usd = clip_short * mstr_px
        stopped["note"] = (
            f"No swap: next buy is ${float(plan['next_clip_usd']):.2f}, "
            f"spare ETH buys ${bought:.2f} of MSTR, and this clip still needs ${need_usd:.2f}."
        )
        return stopped
    tx = quoted["tx"]
    value = parse_int(tx.get("value"))
    if value != amount or value <= 0 or value + reserve_wei > eth_wei:
        stopped["note"] = "quote would spend a different ETH amount. No swap."
        return stopped
    txs, why = prepare_swap(address, NATIVE, quoted, amount)
    if not txs:
        stopped["note"] = why or "quote router was rejected. No swap."
        return stopped
    hashes = sign_and_send(txs)
    fresh = await_book(address, plan, quote_addr, book, "mstr")
    covered = held_usd + (min_out / 1e18) * mstr_px
    return {
        "ok": True,
        "sent": True,
        "book": fresh,
        "note": (
            f"swapped {value / 1e18:.4f} ETH to MSTR, "
            f"${covered:.2f} of ${remain:.2f} buys  {hashes[-1]}"
        ),
    }


def fund_token(address: str, plan: dict, book: dict, quote_addr: str) -> dict:
    """Swap MSTR to the token so the clips already bought can be sold. The rung stays put."""
    stopped = {"ok": False, "sent": False, "book": book, "note": ""}
    mstr_px = float(book.get("mstr_px") or 0)
    token_px = float(book.get("token_px") or 0)
    if mstr_px < 20 or mstr_px > 5000:
        stopped["note"] = f"MSTR price ${mstr_px:.2f} looks wrong. No swap."
        return stopped
    if token_px <= 0 or token_px > 1:
        stopped["note"] = f"{plan['symbol']} price looks wrong. No swap."
        return stopped
    sell_usd = remaining_sell_usd(plan)
    clip = float(plan["next_clip_usd"])
    need_usd = sell_usd if sell_usd > clip else clip
    held_usd = float(book["token_usd"])
    stack_short = need_usd - held_usd
    clip_short = clip - held_usd
    if stack_short <= 0:
        return {"ok": True, "sent": False, "book": book, "note": ""}
    if clip_short < 0:
        clip_short = 0.0
    target_wei = int((stack_short / token_px) * 1e18)
    clip_wei = int((clip_short / token_px) * 1e18) if clip_short > 0 else 0
    if target_wei < 1:
        return {"ok": True, "sent": False, "book": book, "note": ""}
    try:
        mstr_wei = erc20_balance(quote_addr, address)
    except Exception:
        stopped["note"] = "Robinhood balance read failed."
        return stopped
    guess = int((stack_short * 1.08 / mstr_px) * 1e18)
    if guess < 10**14:
        guess = 10**14
    ceiling = int(guess * 1.5) + 1
    max_in = mstr_wei if mstr_wei < ceiling else ceiling
    if max_in < 10**14:
        stopped["note"] = (
            f"No swap: next sell is ${clip:.2f}, "
            f"and the wallet has too little MSTR to cover {plan['symbol']}."
        )
        return stopped
    try:
        quoted = quote_until(address, quote_addr, plan["token"], target_wei, max_in, min(guess, max_in))
    except SystemExit:
        raise
    except Exception:
        stopped["note"] = "MSTR to token route was not quoted."
        return stopped
    if not quoted or quoted.get("native"):
        stopped["note"] = "quote tried to spend ETH. No swap."
        return stopped
    min_out = int(quoted.get("to_amount_min") or 0)
    amount = int(quoted.get("amount_in") or 0)
    bought = (min_out / 1e18) * token_px
    spent_usd = (amount / 1e18) * mstr_px
    if min_out <= 0 or bought + 0.01 < spent_usd * 0.5:
        stopped["note"] = f"No swap: MSTR to {plan['symbol']} quote was too small."
        return stopped
    if clip_wei > 0 and min_out < clip_wei:
        stopped["note"] = (
            f"No swap: next sell is ${clip:.2f}, "
            f"MSTR buys ${bought:.2f} of {plan['symbol']}, and this clip still needs ${clip_short:.2f}."
        )
        return stopped
    if parse_int(quoted["tx"].get("value")) != 0:
        stopped["note"] = "quote tried to spend ETH. No swap."
        return stopped
    txs, why = prepare_swap(address, quote_addr, quoted, amount)
    if not txs:
        stopped["note"] = why or "quote router was rejected. No swap."
        return stopped
    hashes = sign_and_send(txs)
    fresh = await_book(address, plan, quote_addr, book, "token_amt")
    covered = held_usd + (min_out / 1e18) * token_px
    return {
        "ok": True,
        "sent": True,
        "book": fresh,
        "note": (
            f"swapped {amount / 1e18:.4f} MSTR to {plan['symbol']}, "
            f"${covered:.2f} of ${need_usd:.2f} sells  {hashes[-1]}"
        ),
    }


def one_step() -> dict:
    fh = with_lock(True)
    if fh is None:
        fail("ladder lock failed")
    try:
        plan, address, book, err = load_plan(True, False)
        if err or not book:
            status = write_status(plan, address, book, err or "no balance")
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        if consider_stop(plan, book) == "sell":
            sold = liquidate_token(address, plan, book)
            note = str(sold.get("note") or "stop did not sell")
            if sold.get("sent"):
                plan["sl_mark"] = 0.0
                quote_addr = QUOTES.get(str(plan.get("quote") or "").upper(), "")
                try:
                    book = read_book(address, plan["token"], quote_addr)
                except Exception:
                    pass
            status = write_status(plan, address, book, note)
            return {
                "ok": bool(sold.get("sent")),
                "sent": bool(sold.get("sent")),
                "continue": False,
                "note": status["note"],
                "equity_usd": status["equity_usd"],
                "free_usd": status["free_usd"],
            }
        action = plan["next_action"]
        if action not in ("buy", "sell"):
            status = write_status(plan, address, book)
            return {"ok": True, "sent": False, "continue": False, "note": status["note"]}
        quote_addr = QUOTES.get(plan["quote"].upper(), "")
        if not quote_addr:
            status = write_status(plan, address, book, f"quote {plan['quote']} is not wired.")
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        if not plan["have_token"]:
            status = write_status(plan, address, book)
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        clip = float(plan["next_clip_usd"])
        if action == "buy":
            px = book["mstr_px"]
            have = book["mstr"]
            from_token, to_token = quote_addr, plan["token"]
            unit = plan["quote"]
        else:
            px = book["token_px"]
            have = book["token_amt"]
            from_token, to_token = plan["token"], quote_addr
            unit = plan["symbol"]
        if px <= 0:
            status = write_status(plan, address, book, f"no {unit} price.")
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        need = clip / px
        fund_note = ""
        funded_sent = False
        if action == "buy":
            remain_usd = remaining_buy_usd(plan)
            spare_eth = float(book["eth"]) - GAS_RESERVE_ETH
            wants_fund = spare_eth > 0.00005 and have * px + 0.01 < remain_usd * FUND_BUFFER
        else:
            sell_usd = remaining_sell_usd(plan)
            wants_fund = have * px + 0.01 < max(sell_usd, clip) and float(book["mstr_usd"]) > 0.05
        if have + 1e-12 < need or wants_fund:
            if action == "buy":
                funded = fund_mstr(address, plan, book, quote_addr)
            else:
                funded = fund_token(address, plan, book, quote_addr)
            book = funded["book"]
            funded_sent = bool(funded["sent"])
            have = book["mstr"] if action == "buy" else book["token_amt"]
            px = book["mstr_px"] if action == "buy" else book["token_px"]
            fund_note = funded["note"]
            if px <= 0:
                status = write_status(plan, address, book, (fund_note + f" no {unit} price.").strip())
                return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
            need = clip / px
            if not funded["ok"] and have + 1e-12 < need:
                status = write_status(plan, address, book, funded["note"])
                return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
            if have + 1e-12 < need:
                status = write_status(
                    plan, address, book,
                    f"{fund_note} No swap: still short {need:.6f} {unit} for ${clip:.2f}.".strip(),
                )
                return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
            if not funded["ok"]:
                # Later clips could not be covered. This clip can still trade.
                fund_note = ""
            elif fund_note:
                write_status(plan, address, book, fund_note)
        if have + 1e-12 < need:
            status = write_status(
                plan, address, book,
                f"No swap: need {need:.6f} {unit} for ${clip:.2f}, wallet has {have:.6f}.",
            )
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        if float(book.get("eth") or 0) + 1e-12 < GAS_TX_ETH:
            status = write_status(
                plan, address, book,
                f"No swap: {float(book.get('eth') or 0):.6f} ETH is under the {GAS_TX_ETH:.5f} ETH gas floor.",
            )
            return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
        amount = int(need * 1e18)
        if amount < 1:
            status = write_status(plan, address, book, "clip is too small to send.")
            return {"ok": False, "sent": False, "continue": False, "note": status["note"]}
        try:
            quoted = quote_swap(address, from_token, to_token, amount)
        except SystemExit:
            raise
        except Exception:
            status = write_status(
                plan, address, book,
                (fund_note + " clip route was not quoted.").strip(),
            )
            return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
        if int(quoted.get("to_amount_min") or 0) <= 0:
            status = write_status(
                plan, address, book,
                (fund_note + " No swap: clip route had no minimum out.").strip(),
            )
            return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
        spender = quoted["spender"]
        clip_to = (quoted["tx"].get("to") or "").lower()
        if not clip_to.startswith("0x") or len(clip_to) != 42 or clip_to in (address.lower(), NATIVE):
            status = write_status(plan, address, book, (fund_note + " clip router was rejected.").strip())
            return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
        txs = []
        if not quoted.get("native"):
            spender_l = (spender or "").lower()
            if not spender_l.startswith("0x") or len(spender_l) != 42 or spender_l in (NATIVE, address.lower()):
                status = write_status(plan, address, book, (fund_note + " clip approval was rejected.").strip())
                return {"ok": False, "sent": funded_sent, "continue": False, "note": status["note"]}
            allowance = erc20_allowance(from_token, address, spender)
            if allowance < amount:
                txs.append({
                    "to": from_token,
                    "data": approve_data(spender, amount),
                    "value": 0,
                    "gas": 120000,
                    "gasPrice": "0x0",
                })
        tx = quoted["tx"]
        txs.append({
            "to": tx["to"],
            "data": tx["data"],
            "value": int(str(tx.get("value") or "0"), 0),
            "gas": int(str(tx.get("gasLimit") or tx.get("gas") or "0"), 0),
            "gasPrice": str(tx.get("gasPrice") or "0x0"),
        })
        hashes = sign_and_send(txs)
        plan["rung"] = plan["rung"] + 1 if action == "buy" else plan["rung"] - 1
        if plan["rung"] < 0:
            plan["rung"] = 0
        fresh = plan_from_row(
            {
                "direction": plan["direction"],
                "interval_sec": plan["interval_sec"],
                "first_usd": plan["first_usd"],
                "step_usd": plan["step_usd"],
                "top_usd": plan["top_usd"],
                "symbol": plan["symbol"],
                "quote": plan["quote"],
                "chain": plan["chain"],
                "token": plan["token"],
            },
            plan["rung"],
        )
        fresh["sl_pct"] = plan.get("sl_pct", 20)
        fresh["sl_mark"] = plan.get("sl_mark", 0)
        try:
            book = read_book(address, plan["token"], quote_addr)
        except Exception:
            book = book
        verb = "bought" if action == "buy" else "sold"
        extra = f"{verb} ${clip:.2f} {plan['symbol']}  {hashes[-1]}"
        if fund_note:
            extra = fund_note + "  " + extra
        status = write_status(fresh, address, book, extra)
        keep = False
        if fresh["next_action"] in ("buy", "sell"):
            keep = True
        return {
            "ok": True,
            "sent": True,
            "continue": keep,
            "tx": hashes[-1],
            "note": status["note"],
            "equity_usd": status["equity_usd"],
            "free_usd": status["free_usd"],
            "rung": fresh["rung"],
        }
    finally:
        fh.close()


def reset_rung() -> dict:
    """Put the ladder back on the first clip. Does not send, and coins stay."""
    fh = with_lock(True)
    if fh is None:
        fail("ladder lock failed")
    try:
        plan, address, book, _err = load_plan()
        fresh = plan_from_row(
            {
                "direction": plan["direction"],
                "interval_sec": plan["interval_sec"],
                "first_usd": plan["first_usd"],
                "step_usd": plan["step_usd"],
                "top_usd": plan["top_usd"],
                "symbol": plan["symbol"],
                "quote": plan["quote"],
                "chain": plan["chain"],
                "token": plan["token"],
            },
            0,
        )
        fresh["rung_lock"] = True
        fresh["sl_pct"] = plan.get("sl_pct", 20)
        fresh["sl_mark"] = plan.get("sl_mark", 0)
        status = write_status(fresh, address, book, "rung reset to 0. Coins stay.")
        return {
            "ok": True,
            "sent": False,
            "continue": False,
            "rung": 0,
            "note": status["note"],
        }
    finally:
        fh.close()


def ladder_running() -> bool:
    try:
        pid = int(pid_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def sell_token_for_mstr(pct: int) -> dict:
    """Sell 20% or 50% of the token for MSTR. Does not move the rung or the knobs."""
    if pct not in (20, 50):
        fail("sell percent must be 20 or 50")
    if ladder_running():
        fail("Stop the ladder first. No swap.")
    fh = with_lock(True)
    if fh is None:
        fail("ladder lock failed")
    try:
        plan, address, book, err = load_plan()
        if err or not book:
            fail(err or "Robinhood balance read failed.")
        if not plan.get("have_token"):
            fail("No token saved. No swap.")
        quote_name = str(plan.get("quote") or "")
        quote_addr = QUOTES.get(quote_name.upper(), "")
        if quote_name.upper() != "MSTR" or not quote_addr:
            fail("quote is not MSTR. No swap.")
        token = plan["token"]
        symbol = str(plan.get("symbol") or "token")
        token_px = float(book.get("token_px") or 0)
        mstr_px = float(book.get("mstr_px") or 0)
        if token_px <= 0 or token_px > 1:
            fail(f"token price ${token_px:.6f} looks wrong. No swap.")
        if mstr_px < 20 or mstr_px > 5000:
            fail(f"MSTR price ${mstr_px:.2f} looks wrong. No swap.")
        if float(book.get("eth") or 0) < 0.00002:
            fail("too little ETH for gas. No swap.")
        balance = erc20_balance(token, address)
        amount = balance * pct // 100
        if amount < 10**14:
            fail("token amount is too small. No swap.")
        try:
            quoted = quote_swap(address, token, quote_addr, amount)
        except SystemExit:
            raise
        except Exception:
            fail("token to MSTR was not quoted. No swap.")
        if quoted.get("native") or parse_int((quoted.get("tx") or {}).get("value")) != 0:
            fail("quote tried to spend ETH. No swap.")
        min_out = int(quoted.get("to_amount_min") or 0)
        spent_usd = (amount / 1e18) * token_px
        got_usd = (min_out / 1e18) * mstr_px
        if min_out <= 0 or got_usd + 0.01 < spent_usd * 0.5:
            fail(f"No swap: {symbol} to MSTR quote returned less than half.")
        txs, why = prepare_swap(address, token, quoted, amount)
        if not txs:
            fail(why or "No swap.")
        hashes = sign_and_send(txs)
        try:
            book = read_book(address, token, quote_addr)
        except Exception:
            book = book
        extra = f"sold {pct}% {symbol} for {quote_name}  {hashes[-1]}"
        status = write_status(plan, address, book, extra)
        return {
            "ok": True,
            "sent": True,
            "continue": False,
            "tx": hashes[-1],
            "note": status["note"],
            "rung": plan["rung"],
            "equity_usd": status["equity_usd"],
            "free_usd": status["free_usd"],
        }
    finally:
        fh.close()


def pid_path() -> Path:
    return repo_root() / "conf" / PID_NAME


def write_pid() -> None:
    pid_path().write_text(str(os.getpid()) + "\n", encoding="utf-8")


def clear_pid() -> None:
    path = pid_path()
    try:
        if path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def still_leader() -> bool:
    try:
        return pid_path().read_text(encoding="utf-8").strip() == str(os.getpid())
    except OSError:
        return False


def sleep_interval(seconds: int) -> bool:
    for _ in range(max(1, seconds)):
        if not still_leader():
            return False
        time.sleep(1)
    return still_leader()


def loop(wait_first: bool) -> None:
    write_pid()
    try:
        first = True
        while still_leader():
            if wait_first or not first:
                plan, _address, _book, _err = load_plan()
                if not sleep_interval(int(plan["interval_sec"])):
                    break
            first = False
            result = one_step()
            emit(result)
            if not result.get("continue"):
                break
    finally:
        clear_pid()


def main() -> None:
    args = sys.argv[1:]
    if not args:
        emit(refresh(True))
        return
    if args == ["--book"]:
        emit(refresh(False))
        return
    if args == ["--step"]:
        emit(one_step())
        return
    if args == ["--reset"]:
        emit(reset_rung())
        return
    if len(args) == 2 and args[0] == "--sell-token" and args[1] in ("20", "50"):
        emit(sell_token_for_mstr(int(args[1])))
        return
    if args == ["--continue"]:
        loop(True)
        return
    if args == ["--run"]:
        loop(False)
        return
    fail("unknown ladder command")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        fail("ladder failed")
