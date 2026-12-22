"""Import legacy CodeV connection references without changing their original files."""

import argparse
import json
import os
import shutil
import time
from pathlib import Path

from storage import Store

BUILTINS = (
    ("Mac-CodeX", "mac-codex"),
    ("Mac-gpt-oss-20b", "local"),
    ("Mac-Claude", "mac-claude"),
    ("Mac-ChatGPT", "mac-chatgpt"),
    ("Mac-GitHub Copilot", "github-copilot"),
    ("Mac-Antigravity", "agy"),
)


def inventory():
    records = [
        ("builtin-" + provider, name, "agent", provider, {}, 1, None)
        for name, provider in BUILTINS
    ]
    records.append(
        (
            "builtin-ollama",
            "ollama/gpt-oss-20b",
            "model",
            "openai-compatible",
            {
                "model": "gpt-oss:20b",
                "base_url": "http://127.0.0.1:11434/v1",
                "capabilities": ["streaming"],
            },
            1,
            None,
        )
    )
    return [
        (cid, name, kind, provider, json.dumps(config), active, ref)
        for cid, name, kind, provider, config, active, ref in records
    ]


def migrate(root, source, mode):
    records = inventory()
    if mode == "dry-run" and not (root / "router.sqlite3").exists():
        return {"create": [r[1] for r in records], "existing": []}
    store = Store(root)
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if mode == "rollback":
            file = root / "migration.json"
            current = json.loads(file.read_text())
            conflicts = []
            removed = []
            for previous in current["inserted"]:
                row = db.execute(
                    "SELECT * FROM connections WHERE id=?", (previous[0],)
                ).fetchone()
                if not row:
                    continue
                if list(row) != previous:
                    conflicts.append(row["name"])
                    continue
                db.execute("DELETE FROM connections WHERE id=?", (row["id"],))
                removed.append(row["name"])
            return {"removed": removed, "modified": conflicts}
        existing = {r[0] for r in db.execute("SELECT id FROM connections")}
        create = [r for r in records if r[0] not in existing]
        result = {
            "create": [r[1] for r in create],
            "existing": [r[1] for r in records if r[0] in existing],
        }
        if mode == "dry-run" or not create:
            return result
        for r in create:
            if db.execute("SELECT 1 FROM connections WHERE name=?", (r[1],)).fetchone():
                raise ValueError("Connection name already used: " + r[1])
        backup = root / "MigrationBackups" / str(time.time_ns())
        backup.mkdir(parents=True, mode=0o700)
        if source.exists():
            shutil.copytree(
                source,
                backup / "profiles",
                ignore=shutil.ignore_patterns("*.sock"),
                symlinks=True,
            )
        import sqlite3

        with (
            sqlite3.connect(root / "router.sqlite3") as src,
            sqlite3.connect(backup / "router.sqlite3") as dst,
        ):
            src.backup(dst)
        db.executemany("INSERT INTO connections VALUES(?,?,?,?,?,?,?)", create)
        report = {"backup": str(backup), "inserted": create}
        (backup / "migration.json").write_text(json.dumps(report))
        pending = root / "migration.tmp"
        pending.write_text(json.dumps(report))
        os.replace(pending, root / "migration.json")
        return {**result, "backup": str(backup)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data",
        type=Path,
        default=Path.home() / "Library/Application Support/CodeVRouter",
    )
    parser.add_argument(
        "--source", type=Path, default=Path.home() / ".codetube/connections"
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            migrate(
                args.data,
                args.source,
                "dry-run" if args.dry_run else "rollback" if args.rollback else "apply",
            ),
            ensure_ascii=False,
        )
    )
