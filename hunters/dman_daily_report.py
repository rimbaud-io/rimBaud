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

"""DMan Maker daily equity report → the Telegram bot wired from dman-daily-report.

06:00 Europe/Berlin. One message. DMan Maker, DMan Maker BCH, and DMan Maker ALGO.
Equity is Hyperliquid account value. uPnL is the sum of open unrealized PnL.
Does not trade, flatten, or restart a hunter.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

CONF_DIR = os.environ.get("CONF_DIR", "/conf")
STATE_FILE = os.path.join(CONF_DIR, "dman_daily_report_state.json")
SETUP_FILE = os.path.join(CONF_DIR, "condor_setup.json")
GRAPH_FILE = os.path.join(CONF_DIR, "wire_graph.json")
REPORT_ID = "dman-daily-report"
HL = "https://api.hyperliquid.xyz/info"
TZ = ZoneInfo("Europe/Berlin")
SEND_HOUR = 6

# Status file holds the vault this hunter already trades. The report does not print it.
HUNTERS: Tuple[Tuple[str, str, str], ...] = (
    ("hummingbot-dman-maker", "dman_maker_status.json", "DMan Maker"),
    ("hummingbot-dman-maker-bch", "dman_maker_bch_status.json", "DMan Maker BCH"),
    ("hummingbot-dman-maker-algo", "dman_maker_algo_status.json", "DMan Maker ALGO"),
    ("hummingbot-dman-maker-sonic", "dman_maker_sonic_status.json", "DMan Maker S"),
)


def _now() -> datetime:
    return datetime.now(TZ)


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _esc(s: Any) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _addr_ok(addr: str) -> bool:
    a = str(addr or "").strip()
    if len(a) != 42 or not a.startswith("0x"):
        return False
    try:
        int(a[2:], 16)
    except ValueError:
        return False
    return True


def _hl(payload: dict) -> Any:
    req = urllib.request.Request(
        HL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def hunter_book(status_name: str) -> Tuple[Optional[float], Optional[float], str]:
    """Live account value and unrealized PnL. Empty note when the read worked."""
    st = _read_json(os.path.join(CONF_DIR, status_name))
    addr = str(st.get("subaccount") or st.get("wallet") or "").strip()
    if not _addr_ok(addr):
        return None, None, "no vault"
    try:
        data = _hl({"type": "clearinghouseState", "user": addr})
    except Exception:
        return None, None, "exchange unread"
    if not isinstance(data, dict):
        return None, None, "exchange unread"
    summary = data.get("crossMarginSummary")
    if not isinstance(summary, dict):
        summary = data.get("marginSummary") if isinstance(data.get("marginSummary"), dict) else {}
    equity = _num(summary.get("accountValue"))
    upnl = 0.0
    saw = False
    for wrap in data.get("assetPositions") or []:
        if not isinstance(wrap, dict):
            continue
        pos = wrap.get("position") if isinstance(wrap.get("position"), dict) else {}
        pnl = _num(pos.get("unrealizedPnl"))
        if pnl is None:
            continue
        upnl += pnl
        saw = True
    if equity is None:
        return None, None, "exchange unread"
    return equity, (upnl if saw else 0.0), ""


def fmt_usd(v: Optional[float], signed: bool) -> str:
    if v is None:
        return "n/a"
    if signed:
        return f"{v:+,.2f}"
    return f"{v:,.2f}"


def build_text(rows: List[dict], when: datetime) -> str:
    lines = [
        f"<b>DMan 06:00</b>  {_esc(when.strftime('%d.%m.%Y %H:%M'))} {_esc(when.tzname() or 'CET')}",
        "",
    ]
    for row in rows:
        lines.append(f"<b>{_esc(row['name'])}</b>")
        note = str(row.get("note") or "")
        if note:
            lines.append(f"equity n/a   uPnL n/a   {_esc(note)}")
        else:
            lines.append(
                f"equity {_esc(fmt_usd(row.get('equity'), False))}   "
                f"uPnL {_esc(fmt_usd(row.get('upnl'), True))}"
            )
        lines.append("")
    if lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _parse_chats(v) -> List[str]:
    if isinstance(v, list):
        parts = v
    else:
        parts = str(v or "").replace(";", ",").split(",")
    return [str(p).strip() for p in parts if str(p).strip()]


def wired_bots() -> List[dict]:
    """Telegram bots on the out port of the DMan 06:00 node. Unwired means no send."""
    graph = _read_json(GRAPH_FILE)
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    edges = [e for e in (graph.get("edges") or []) if isinstance(e, dict)]
    by_id = {str(n.get("id")): n for n in nodes if n.get("id")}
    if REPORT_ID not in by_id:
        return []
    targets = []
    for e in edges:
        if str(e.get("source") or "") != REPORT_ID:
            continue
        if str(e.get("sourceHandle") or "out") not in ("out", ""):
            continue
        tgt = by_id.get(str(e.get("target") or ""))
        if not tgt or str(tgt.get("type") or "") != "agent":
            continue
        td = tgt.get("data") if isinstance(tgt.get("data"), dict) else {}
        if str(td.get("kind") or "telegram") == "pilot":
            continue
        targets.append(str(tgt.get("id")))
    setup = _read_json(SETUP_FILE)
    bots = setup.get("bots") if isinstance(setup.get("bots"), dict) else {}
    fallback: List[str] = []
    for row in bots.values():
        if isinstance(row, dict):
            fallback.extend(_parse_chats(row.get("chat_ids")))
    fallback = list(dict.fromkeys(fallback))
    out = []
    seen = set()
    for nid in targets:
        if nid in seen:
            continue
        row = bots.get(nid) if isinstance(bots.get(nid), dict) else {}
        token = str(row.get("token") or "").strip()
        chats = _parse_chats(row.get("chat_ids")) or list(fallback)
        if not token or not chats:
            continue
        seen.add(nid)
        out.append({
            "id": nid,
            "name": str(row.get("name") or nid),
            "token": token,
            "chats": chats,
        })
    return out


def tg_send(bot: dict, text: str) -> bool:
    token = str(bot.get("token") or "").strip()
    ok_any = False
    for cid in bot.get("chats") or []:
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps({
                    "chat_id": cid,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                body = json.loads(r.read().decode() or "{}")
            if body.get("ok"):
                ok_any = True
        except Exception as e:
            sys.stderr.write(f"tg send {bot.get('id')} failed: {e}\n")
    return ok_any


def already_sent(slot: str) -> bool:
    st = _read_json(STATE_FILE)
    return str(st.get("last_slot") or "") == slot


def mark_sent(slot: str, ok: bool) -> None:
    _write_json(STATE_FILE, {
        "last_slot": slot,
        "ok": ok,
        "sent_at": _utc(),
    })


def collect() -> List[dict]:
    rows = []
    for _hid, status_name, label in HUNTERS:
        equity, upnl, note = hunter_book(status_name)
        rows.append({
            "name": label,
            "equity": equity,
            "upnl": upnl,
            "note": note,
        })
    return rows


def main() -> int:
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    now = _now()
    slot = now.strftime("%Y-%m-%d")
    if not dry and not force and now.hour != SEND_HOUR:
        print("skip not 06:00", now.strftime("%H:%M"))
        return 0
    if not dry and not force and already_sent(slot):
        print("skip already sent", slot)
        return 0
    rows = collect()
    text = build_text(rows, now)
    bots = wired_bots()
    if dry:
        print(text.replace("<b>", "").replace("</b>", ""))
        print("--- wired", len(bots), "bot(s)")
        return 0
    if not bots:
        sys.stderr.write("DMan 06:00 is not wired to a Telegram bot\n")
        return 3
    ok = False
    for b in bots:
        if tg_send(b, text):
            ok = True
    mark_sent(slot, ok)
    print("sent" if ok else "send failed", slot, "bots", len(bots))
    return 0 if ok else 4


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
