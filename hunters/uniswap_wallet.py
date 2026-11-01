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

"""Create one Ethereum wallet for Uniswap and store it in SQLite only.

Uses the Hummingbot keystore (eth_account via ETHKeyFileSecretManger), the
same encrypt path as a connector secret. Gateway no longer generates a key
on the server. This script creates the key in the official Hummingbot image,
checks that the keystore opens to the same address, and writes the ciphertext
to conf/matrix.db. It does not write a json wallet file, does not call
Gateway, and does not print the key.

A second run returns the address already stored. No funds move.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

IMAGE = "hummingbot/hummingbot:latest"
PY = "/opt/conda/envs/hummingbot/bin/python"
WALLET_ID = "uniswap-ethereum"
HUNTERS = (
    "hummingbot-dman-maker",
    "hummingbot-helliot",
    "hummingbot-hl",
)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def db_path() -> Path:
    return repo_root() / "conf" / "matrix.db"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def fail(msg: str, code: int = 1) -> None:
    emit({"ok": False, "error": msg})
    raise SystemExit(code)


def ensure_table(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS venue_wallet (
            id TEXT PRIMARY KEY,
            venue TEXT NOT NULL,
            chain TEXT NOT NULL,
            network TEXT NOT NULL,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            keystore TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def public_row(con: sqlite3.Connection) -> dict | None:
    got = con.execute(
        """
        SELECT id, name, address, chain, network
        FROM venue_wallet
        WHERE venue=?
        ORDER BY created_at
        LIMIT 1
        """,
        ("uniswap",),
    ).fetchone()
    if not got:
        return None
    return {
        "ok": True,
        "created": False,
        "id": got[0],
        "name": got[1],
        "address": got[2],
        "chain": got[3],
        "network": got[4],
        "venue": "uniswap",
    }


def existing() -> dict | None:
    path = db_path()
    if not path.exists():
        return None
    con = sqlite3.connect(str(path), timeout=8)
    try:
        names = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "venue_wallet" not in names:
            return None
        return public_row(con)
    except sqlite3.Error:
        return None
    finally:
        con.close()


def relax_db(path: Path) -> None:
    for extra in ("", "-wal", "-shm"):
        target = Path(str(path) + extra)
        if target.exists():
            os.chmod(target, 0o666)


def create_inner() -> None:
    password = os.environ.get("CONFIG_PASSWORD") or ""
    if not password:
        fail("hummingbot password is missing")
    try:
        from eth_account import Account
        from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger
    except Exception:
        fail("hummingbot keystore tool is not available")

    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=8)
    try:
        ensure_table(con)
        con.execute("BEGIN IMMEDIATE")
        already = public_row(con)
        if already:
            con.rollback()
            emit(already)
            return
        acct = Account.create()
        address = acct.address
        secret = acct.key.hex()
        try:
            mgr = ETHKeyFileSecretManger(password)
            enc = mgr.encrypt_secret_value("uniswap", secret)
            opened = mgr.decrypt_secret_value("uniswap", enc)
            check = Account.from_key(opened)
            if check.address.lower() != address.lower() or not enc:
                fail("keystore check failed")
        except SystemExit:
            con.rollback()
            raise
        except Exception:
            con.rollback()
            fail("keystore check failed")
        finally:
            secret = ""
            opened = ""
            del acct
        con.execute(
            """
            INSERT INTO venue_wallet
                (id, venue, chain, network, name, address, keystore, created_at)
            VALUES (?, 'uniswap', 'ethereum', 'mainnet', 'Uniswap', ?, ?, ?)
            """,
            (WALLET_ID, address, enc, now_utc()),
        )
        con.commit()
        enc = ""
    except SystemExit:
        raise
    except sqlite3.Error:
        fail("sqlite write failed")
    finally:
        con.close()
        relax_db(path)
    emit({
        "ok": True,
        "created": True,
        "id": WALLET_ID,
        "name": "Uniswap",
        "address": address,
        "chain": "ethereum",
        "network": "mainnet",
        "venue": "uniswap",
    })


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
            if line.startswith("CONFIG_PASSWORD="):
                pw = line.split("=", 1)[1]
                if pw:
                    return pw
    fail("hummingbot password is not on a running hunter")
    return ""


def safe_child(text: str) -> dict:
    line = ""
    for row in text.splitlines():
        row = row.strip()
        if row.startswith("{") and row.endswith("}"):
            line = row
    if not line:
        fail("wallet tool returned no result")
    lowered = line.lower()
    for bad in ("keystore", "ciphertext", "config_password", "privatekey", "private_key"):
        if bad in lowered:
            fail("wallet tool returned a secret and it was dropped")
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        fail("wallet tool returned no result")
    if not isinstance(data, dict):
        fail("wallet tool returned no result")
    allow = {"ok", "created", "id", "name", "address", "chain", "network", "venue", "error"}
    if set(data) - allow:
        fail("wallet tool returned an unexpected field")
    return data


def create_outer() -> None:
    found = existing()
    if found:
        emit(found)
        return
    pw = password_from_hunter()
    fd, envf = tempfile.mkstemp(prefix="uni-wallet-env-", dir="/tmp")
    try:
        os.write(fd, f"CONFIG_PASSWORD={pw}\nUNISWAP_WALLET_INNER=1\n".encode())
    finally:
        os.close(fd)
    os.chmod(envf, 0o600)
    pw = ""
    root = str(repo_root())
    cmd = [
        "docker", "run", "--rm", "--user", "0",
        "--entrypoint", PY,
        "--env-file", envf,
        "-e", "PYTHONPATH=/home/hummingbot",
        "-v", f"{root}:/w", "-w", "/w",
        IMAGE, "/w/scripts/uniswap_wallet.py",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True)
    finally:
        try:
            os.unlink(envf)
        except OSError:
            pass
    data = safe_child(proc.stdout.decode("utf-8", "replace"))
    if proc.returncode != 0 or not data.get("ok"):
        fail(str(data.get("error") or "wallet create failed"))
    emit(data)


def main() -> None:
    if os.environ.get("UNISWAP_WALLET_INNER") == "1":
        create_inner()
        return
    create_outer()


if __name__ == "__main__":
    main()
