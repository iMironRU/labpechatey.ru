"""
Задачи в GitHub как канал общения с заказчиком: сводка и оповещения.

Две команды:

    python3 scripts/issues.py digest            # сводка по открытым задачам (markdown)
    python3 scripts/issues.py watch --send      # что нового с прошлого запуска,
                                                # при --send — в Telegram владельцу

Почему отдельный скрипт, а не «я посмотрю, когда попросят»: заказчик пишет в
задачи тогда, когда ему удобно. Смотреть надо по времени последнего
просмотра, а не по всему списку — иначе каждый запуск заново пересказывает
сотню комментариев. Состояние лежит в var/issues-state.json.

Секреты не печатаются: токен бота читается из ~/.hermes/.env и уходит только
в заголовок запроса к api.telegram.org.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = "iMironRU/labpechatey.ru"
OWNER = "iMironRU"
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "var/issues-state.json"

# Порядок разделов в сводке — от «горит» к «когда-нибудь».
GROUPS = [
    ("блокер", "Блокеры"),
    ("вопрос заказчику", "Ждут ответа заказчика"),
    ("бэкенд", "Бэкенд"),
    ("фронтенд", "Фронтенд"),
    ("цены", "Цены"),
    ("дизайн", "Дизайн"),
    ("инфраструктура", "Инфраструктура"),
    ("идея", "Идеи"),
]


def gh(args: list[str]) -> str:
    out = subprocess.run(["gh", *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout


def gh_json(path: str, params: dict | None = None):
    # Параметры — строкой запроса: `gh api -f k=v` переключает метод на POST,
    # а нам нужен GET. С GET-параметрами gh не путает метод.
    if params:
        path += "?" + urllib.parse.urlencode(params)
    return json.loads(gh(["api", path]))


# ——— digest ———

def digest() -> str:
    raw = gh(["issue", "list", "-R", REPO, "--state", "open", "--limit", "200",
              "--json", "number,title,labels,updatedAt,comments"])
    issues = json.loads(raw)
    by_group: dict[str, list[dict]] = {key: [] for key, _ in GROUPS}
    rest = []
    for it in issues:
        names = [l["name"] for l in it["labels"]]
        placed = False
        for key, _ in GROUPS:
            if key in names:
                by_group[key].append(it)
                placed = True
                break
        if not placed:
            rest.append(it)

    now = datetime.now(timezone.utc)
    lines = [f"# Задачи проекта, {now:%d.%m.%Y}", ""]
    total = len(issues)
    lines.append(f"Открыто задач: **{total}**. "
                 f"Ждут ответа заказчика: **{len(by_group['вопрос заказчику'])}**, "
                 f"блокеров: **{len(by_group['блокер'])}**.")
    lines.append("")
    for key, title in GROUPS:
        items = by_group[key]
        if not items:
            continue
        lines.append(f"## {title} ({len(items)})")
        for it in sorted(items, key=lambda x: x["number"]):
            n_comments = it.get("comments") if isinstance(it.get("comments"), int) else None
            meta = f" · {n_comments} комм." if n_comments else ""
            lines.append(f"- [#{it['number']}](https://github.com/{REPO}/issues/{it['number']}) "
                         f"{it['title']}{meta}")
        lines.append("")
    if rest:
        lines.append(f"## Прочее ({len(rest)})")
        for it in sorted(rest, key=lambda x: x["number"]):
            lines.append(f"- [#{it['number']}](https://github.com/{REPO}/issues/{it['number']}) {it['title']}")
    return "\n".join(lines) + "\n"


# ——— watch ———

def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"since": "1970-01-01T00:00:00Z", "seen": []}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def issue_title(number: int, cache: dict) -> str:
    if number not in cache:
        data = gh_json(f"repos/{REPO}/issues/{number}")
        cache[number] = data.get("title", "")
    return cache[number]


def watch() -> list[str]:
    state = load_state()
    since = state["since"]
    seen = set(state.get("seen") or [])
    titles: dict[int, str] = {}
    messages: list[str] = []

    comments = gh_json(f"repos/{REPO}/issues/comments", {"since": since, "per_page": "100"})
    for c in comments:
        if c.get("user", {}).get("login") == OWNER:
            continue
        if "/pull/" in (c.get("html_url") or ""):
            continue
        key = f"c{c['id']}"
        if key in seen or c["created_at"] <= since:
            continue
        seen.add(key)
        number = int(c["issue_url"].rsplit("/", 1)[-1])
        author = c["user"]["login"]
        body = " ".join((c.get("body") or "").split())[:400]
        messages.append(f"💬 #{number} «{issue_title(number, titles)}» — {author}:\n{body}")

    fresh = gh_json(f"repos/{REPO}/issues", {"since": since, "state": "all", "per_page": "100"})
    for it in fresh:
        if it.get("user", {}).get("login") == OWNER or it.get("pull_request"):
            continue
        if not it.get("created_at") or it["created_at"] <= since:
            continue
        key = f"i{it['number']}"
        if key in seen:
            continue
        seen.add(key)
        messages.append(f"🆕 #{it['number']} «{it['title']}» — открыл {it['user']['login']}")

    if messages:
        save_state({"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "seen": sorted(seen)[-500:]})
    return messages


# ——— telegram ———

def telegram_send(text: str) -> None:
    env = {}
    for line in (Path.home() / ".hermes/.env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_HOME_CHANNEL")
    if not token or not chat:
        print("нет TELEGRAM_BOT_TOKEN/TELEGRAM_HOME_CHANNEL — только печать", file=sys.stderr)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000],
                                   "disable_web_page_preview": "true"}).encode()
    # api.telegram.org с этой машины доступен только через прокси — тот же,
    # которым ходит гейтвей (TELEGRAM_PROXY в ~/.hermes/.env).
    proxy = env.get("TELEGRAM_PROXY")
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with opener.open(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f"telegram: HTTP {r.status}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Задачи как канал общения")
    ap.add_argument("cmd", choices=["digest", "watch"])
    ap.add_argument("--out", type=Path, help="куда сохранить сводку")
    ap.add_argument("--send", action="store_true", help="watch: отправить новое в Telegram")
    ap.add_argument("--init", action="store_true", help="watch: отметить всё прочитанным")
    args = ap.parse_args(argv)

    if args.cmd == "digest":
        text = digest()
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
            print(f"{args.out}: {len(text.splitlines())} строк")
        else:
            print(text)
        return 0

    if args.init:
        save_state({"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "seen": []})
        print("состояние сброшено на сейчас")
        return 0

    if not STATE.exists():
        # Первый запуск: не вываливать заказчику весь архив, а начать с «сейчас».
        save_state({"since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "seen": []})
        print("первый запуск: отметка поставлена на сейчас, старые комментарии не рассылаются", file=sys.stderr)
        return 0

    messages = watch()
    if not messages:
        # stdout остаётся пустым: cron в режиме watchdog ничего не отправляет,
        # когда нового нет. Для человека — строка в stderr.
        print("нового нет", file=sys.stderr)
        return 0
    text = "\n\n".join(messages)
    print(text)
    if args.send:
        telegram_send("Задачи «Лаборатории печатей»\n\n" + text)
        print(f"отправлено в Telegram: {len(messages)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
