"""
Забрать прайс поставщика из почты в локальную папку и разобрать его.

Работает через himalaya CLI (он уже стоит, но должен быть настроен:
`~/.config/himalaya/config.toml`, IMAP + пароль приложения из Vault).
Никаких своих IMAP-клиентов: у himalaya уже есть поиск по письмам и
скачивание вложений, дублировать это незачем.

    python3 scripts/prices/fetch_mail.py --account trodat --list
    python3 scripts/prices/fetch_mail.py --account trodat
    python3 scripts/prices/fetch_mail.py --account trodat --parse

Что делает по шагам:
  1. ищет письма по запросу (по умолчанию `subject прайс` и `subject PRICE`),
  2. смотрит вложения и берёт xlsx, похожие на прайс Trodat,
  3. качает их в var/prices/ (в git не попадает),
  4. сверяет sha256 с уже разобранными снапшотами — повторно не разбирает,
  5. с --parse запускает scripts/prices/trodat.py на новом файле.

Коды возврата: 0 — есть что разбирать или всё уже разобрано, 1 — himalaya не
настроен / ошибка вызова, 2 — новых прайсов не нашлось.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "var/prices"
PRICES = ROOT / "content/prices"
DEFAULT_PATTERN = r"(?i)(price|прайс).*(trodat|тродат).*\.(xlsx|xls)$"
DEFAULT_QUERIES = ["subject прайс", "subject PRICE"]


def run(args: list[str]) -> str:
    proc = subprocess.run(["himalaya", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"himalaya {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def himalaya_ready() -> bool:
    try:
        run(["--version"])
    except (RuntimeError, FileNotFoundError):
        return False
    cfg = Path.home() / ".config/himalaya/config.toml"
    return cfg.exists()


def search(account: str, queries: list[str], mailbox: str) -> list[dict]:
    seen, out = set(), []
    for q in queries:
        try:
            raw = run(["envelope", "search", "--json", "-a", account, "-m", mailbox, "-s", "50", *q.split(" ", 1)])
        except RuntimeError as e:
            print(f"пропускаю запрос «{q}»: {e}", file=sys.stderr)
            continue
        data = json.loads(raw) if raw.strip().startswith(("{", "[")) else []
        items = data if isinstance(data, list) else data.get("envelopes", [])
        for env in items:
            eid = str(env.get("id"))
            if eid not in seen:
                seen.add(eid)
                out.append(env)
    return out


def attachments(account: str, mailbox: str, eid: str) -> list[dict]:
    raw = run(["attachment", "list", "--json", "-a", account, "-m", mailbox, eid])
    data = json.loads(raw) if raw.strip().startswith(("{", "[")) else []
    return data if isinstance(data, list) else data.get("attachments", [])


def known_hashes() -> set[str]:
    hashes = set()
    for p in PRICES.glob("*.json"):
        try:
            hashes.add(json.loads(p.read_text(encoding="utf-8"))["source"]["sha256"])
        except (KeyError, json.JSONDecodeError):
            continue
    return hashes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Прайс из почты: himalaya -> var/prices -> разбор")
    ap.add_argument("--account", default="default", help="аккаунт в конфиге himalaya")
    ap.add_argument("--mailbox", default="INBOX")
    ap.add_argument("--query", action="append", help="запрос himalaya; можно несколько раз")
    ap.add_argument("--pattern", default=DEFAULT_PATTERN, help="какие имена вложений считать прайсом")
    ap.add_argument("--list", action="store_true", help="только показать, ничего не качать")
    ap.add_argument("--parse", action="store_true", help="сразу разобрать новый файл в content/prices")
    ap.add_argument("--limit", type=int, default=10, help="сколько писем просматривать")
    args = ap.parse_args(argv)

    if not himalaya_ready():
        print("himalaya не настроен: нет ~/.config/himalaya/config.toml.\n"
              "Нужен ящик, на который приходят прайсы, и пароль приложения (хранить в Vault).\n"
              "Настройка: himalaya (мастер) или docs/обновление-цен.md § «Почта».", file=sys.stderr)
        return 1

    rx = re.compile(args.pattern)
    envelopes = search(args.account, args.query or DEFAULT_QUERIES, args.mailbox)[: args.limit]
    if not envelopes:
        print("письма с прайсом не найдены — проверьте запрос (--query) и папку (--mailbox)")
        return 2

    RAW.mkdir(parents=True, exist_ok=True)
    have = known_hashes()
    fresh: list[Path] = []
    for env in envelopes:
        eid, subj = str(env.get("id")), env.get("subject", "")
        for att in attachments(args.account, args.mailbox, eid):
            name = att.get("filename") or att.get("name") or ""
            if not rx.search(name):
                continue
            print(f"письмо {eid} «{subj}»: вложение {name}")
            if args.list:
                continue
            run(["attachment", "download", "-a", args.account, "-m", args.mailbox,
                 "-d", str(RAW), eid, str(att.get("id"))])
            path = RAW / name
            if not path.exists():
                print(f"  не нашёл скачанный файл {path}", file=sys.stderr)
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in have:
                print("  уже разобран (sha256 совпал), пропускаю")
                continue
            fresh.append(path)

    if not fresh:
        print("новых прайсов нет")
        return 0 if args.list else 2

    print("новые файлы:", *(str(p) for p in fresh), sep="\n  ")
    if args.parse:
        for p in fresh:
            subprocess.run([sys.executable, str(ROOT / "scripts/prices/trodat.py"), str(p)], check=True)
            print("дальше: python3 scripts/prices/prices.py map && python3 scripts/prices/prices.py check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
