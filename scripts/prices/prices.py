"""
Сверка каталога оснасток с прайсом поставщика и обновление цен.

Три шага, каждый отдельной командой, чтобы обновление цен было ревьюируемым:

    python3 scripts/prices/prices.py map     — сверить каталог с прайсом, обновить mapping.json
    python3 scripts/prices/prices.py check   — отчёт: чего нет в прайсе, чего нет у нас, как цены
    python3 scripts/prices/prices.py apply --write   — пересчитать цены в content/mounts.json

Правило цены живёт в scripts/prices/rules.json (см. docs/обновление-цен.md).

Почему mapping.json отдельным файлом: SAP-коды поставщика по цветам (у 4642 их
десять), а у нас одна карточка оснастки. Связь «наша карточка -> строка прайса»
— это знание, которое нельзя вывести из названий, и оно должно быть в git,
а не в голове скрипта.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MOUNTS = ROOT / "content/mounts.json"
MAPPING = Path(__file__).with_name("mapping.json")
RULES = Path(__file__).with_name("rules.json")
PRICES = ROOT / "content/prices"
REPORTS = ROOT / "reports/prices"

# series в каталоге -> семейство прайса
SERIES_FAMILY = [
    ("micro", "micro"),
    ("ideal", "ideal"),
    ("typography", "ideal"),
    ("printy", "printy"),
    ("professional", "professional"),
    ("classic", "classic"),
    ("expert", "classic"),
]


def family_of(series: str) -> str:
    s = (series or "").lower()
    for needle, fam in SERIES_FAMILY:
        if needle in s:
            return fam
    return "other"


MODEL_CODE_RE = re.compile(r"^\s*(\d{3,5}(?:/[A-Za-z0-9.]+)?)\b")


def code_of(model: str) -> str:
    """Код модели из поля model: «46042 Ideal» -> 46042, «4911/DB typo» -> 4911/DB."""
    m = MODEL_CODE_RE.match(model or "")
    return m.group(1) if m else ""


def typo_of(entry: dict) -> bool:
    """Наша карточка — самонаборный вариант? Признак берём из id и серии:
    «trodat-4911/db-typo», «Ideal typo», код с /DB."""
    blob = f"{entry['id']} {entry['model']} {entry['series']}".lower()
    return "/db" in blob or "typo" in blob


def load_mounts() -> dict:
    return json.loads(MOUNTS.read_text(encoding="utf-8"))


def latest_snapshot(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit)
    files = sorted(PRICES.glob("trodat-*.json"))
    if not files:
        raise SystemExit("нет снапшотов прайса в content/prices — сначала scripts/prices/trodat.py")
    return files[-1]


def load_rules() -> dict:
    base = {"mode": "per-item", "ratio": 1.18, "round": "up10", "minPrice": 0,
            "onMissing": "keep", "brands": ["Trodat"], "writePriceOld": False}
    if RULES.exists():
        base.update(json.loads(RULES.read_text(encoding="utf-8")))
    return base


def round_price(v: float, mode: str) -> int:
    if mode == "none":
        return int(round(v))
    step = {"up10": 10, "up50": 50, "up100": 100, "down10": -10}.get(mode, 10)
    if step < 0:
        s = -step
        return int(v // s * s)
    return int(-(-v // step) * step)


# ——— map ———

def cmd_map(snapshot_path: Path) -> None:
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    mounts = load_mounts()["items"]

    # Индекс прайса: код -> семья -> строки. Один код встречается в разных
    # линиях (4910 есть и в PRINTY, и в IDEAL), поэтому семья обязательна;
    # внутри семьи отдельно держим пустые оснастки и самонаборные варианты.
    by_code: dict[tuple[str, str], list[dict]] = {}
    for it in snap["items"]:
        if not it["code"]:
            continue
        by_code.setdefault((it["code"], it["family"]), []).append(it)

    old = {}
    if MAPPING.exists():
        old = json.loads(MAPPING.read_text(encoding="utf-8")).get("items", {})

    result, stats = {}, {"matched": 0, "mismatch": 0, "absent": 0, "skipped": 0}
    for m in mounts:
        if m["brand"] not in load_rules()["brands"]:
            stats["skipped"] += 1
            continue
        fam = family_of(m["series"])
        code = code_of(m["model"])
        want_typo = typo_of(m)
        rows = by_code.get((code, fam))
        if rows is not None:
            same = [r for r in rows if r["typo"] == want_typo]
            if not same:
                result[m["id"]] = {"code": code, "family": fam, "series": m["series"],
                                   "sap": [r["sap"] for r in rows],
                                   "review": "в прайсе только "
                                             + ("самонаборный вариант" if not want_typo else "пустая оснастка")}
                stats["mismatch"] += 1
                continue
            rows = same
        if rows is None:
            # код есть, но в другой линии — это повод посмотреть руками
            alt = [(k[1], [r for r in v if r["typo"] == want_typo]) for k, v in by_code.items() if k[0] == code]
            alt = [(f, rs) for f, rs in alt if rs]
            if alt:
                fam2, rows2 = alt[0]
                result[m["id"]] = {"code": code, "family": fam2, "series": m["series"],
                                   "sap": [r["sap"] for r in rows2],
                                   "review": f"в каталоге серия {m['series']!r}, в прайсе раздел {fam2}"}
                stats["mismatch"] += 1
            else:
                result[m["id"]] = dict(old.get(m["id"], {"code": code, "family": fam, "sap": []}))
                result[m["id"]].update({"code": code, "family": fam,
                                        "review": "нет в прайсе"})
                stats["absent"] += 1
            continue
        rrp = min(r["rrp"] for r in rows if r["rrp"] is not None) if any(r["rrp"] for r in rows) else None
        purchase = min(r["purchase"] for r in rows if r["purchase"] is not None) if any(r["purchase"] for r in rows) else None
        entry = {
            "code": m["model"],
            "family": fam,
            "series": m["series"],
            "sap": [r["sap"] for r in rows],
            "variants": len(rows),
            "purchase": purchase,
            "rrp": rrp,
            "flags": sorted({f for r in rows for f in r["flags"]}),
        }
        # наценка фиксируется один раз: отношение нашей цены к РРЦ на дату
        # снапшота. Дальше цена едет за РРЦ, а не за «средним по больнице».
        if rrp:
            entry["factor"] = round(m["price"] / rrp, 6)
        if m["id"] in old and old[m["id"]].get("factor"):
            entry.setdefault("factor", old[m["id"]]["factor"])
        if m["id"] in old and old[m["id"]].get("note"):
            entry["note"] = old[m["id"]]["note"]
        result[m["id"]] = entry
        stats["matched"] += 1

    payload = {
        "supplier": snap["supplier"],
        "sourceDate": snap["source"]["date"],
        "sourceFile": snap["source"]["file"],
        "items": dict(sorted(result.items())),
    }
    MAPPING.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"mapping.json: {stats}")
    print("требуют просмотра руками:", [k for k, v in result.items() if v.get("review")])


# ——— check ———

def cmd_check(snapshot_path: Path, write_report: bool = True) -> dict:
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    mounts = {m["id"]: m for m in load_mounts()["items"]}
    mapping = json.loads(MAPPING.read_text(encoding="utf-8"))["items"] if MAPPING.exists() else {}
    rules = load_rules()

    rows = []
    for mid, entry in mapping.items():
        m = mounts.get(mid)
        if not m:
            continue
        rrp = entry.get("rrp")
        rows.append({
            "id": mid,
            "model": m["model"],
            "series": m["series"],
            "price": m["price"],
            "rrp": rrp,
            "purchase": entry.get("purchase"),
            "factor": round(m["price"] / rrp, 3) if rrp else None,
            "markup": round((m["price"] / entry["purchase"] - 1) * 100, 0) if entry.get("purchase") else None,
            "status": "нет в прайсе" if entry.get("review") else "",
            "flags": ", ".join(entry.get("flags") or []),
        })

    covered = {c for e in mapping.values() for c in e.get("sap") or []}
    not_in_catalog = [it for it in snap["items"]
                      if it["sap"] not in covered and it["family"] in {"printy", "micro", "ideal", "professional"}]
    # какие модели прайса мы вообще не продаём (по коду и линии)
    sold_codes = {(e.get("code"), e.get("family")) for e in mapping.values() if not e.get("review")}
    missing_models = {}
    for it in not_in_catalog:
        key = (it["code"], it["family"])
        if key in sold_codes:
            continue
        missing_models.setdefault(key, []).append(it)

    report = {
        "source": snap["source"],
        "generated": date.today().isoformat(),
        "counts": {
            "mounts": len(mounts),
            "in_price": sum(1 for r in rows if not r["status"]),
            "not_in_price": sum(1 for r in rows if r["status"]),
            "price_lines": len(snap["items"]),
        },
        "rows": rows,
        "not_in_catalog": [
            {"code": k[0], "family": k[1], "name": v[0]["name"], "rrp": v[0]["rrp"],
             "purchase": v[0]["purchase"], "variants": len(v), "flags": ", ".join(sorted({f for i in v for f in i["flags"]}))}
            for k, v in sorted(missing_models.items(), key=lambda kv: kv[1][0]["name"])
        ],
    }

    if write_report:
        REPORTS.mkdir(parents=True, exist_ok=True)
        tag = snap["source"]["date"] or "unknown"
        (REPORTS / f"check-{tag}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        (REPORTS / f"check-{tag}.csv").write_text(_rows_csv(rows), encoding="utf-8")
        (REPORTS / f"check-{tag}.md").write_text(_rows_md(report, rules), encoding="utf-8")

    _print_summary(report)
    return report


def _rows_csv(rows: list[dict]) -> str:
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), delimiter=";")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def _rows_md(report: dict, rules: dict) -> str:
    c = report["counts"]
    lines = [f"# Сверка с прайсом от {report['source']['date']}", "",
             f"Прайс: `{report['source']['file']}`, строк {c['price_lines']}.", "",
             f"Оснасток в каталоге: **{c['mounts']}**, из них в прайсе: **{c['in_price']}**, "
             f"нет в прайсе: **{c['not_in_price']}**.", "",
             "## Позиции каталога", "",
             "| id | модель | серия | наша цена | РРЦ | наша наценка | наценка к закупке | примечание |",
             "|---|---|---|---|---|---|---|---|"]
    for r in sorted(report["rows"], key=lambda x: (x["status"] == "", x["id"])):
        rrp = f"{r['rrp']:.0f}" if r["rrp"] else "—"
        fac = f"×{r['factor']}" if r["factor"] else "—"
        mk = f"{r['markup']:.0f}%" if r["markup"] is not None else "—"
        lines.append(f"| {r['id']} | {r['model']} | {r['series']} | {r['price']} | {rrp} | {fac} | {mk} | {r['status'] or r['flags']} |")
    lines += ["", "## Есть в прайсе, нет в каталоге", "",
              "| модель | раздел | название | закупка | РРЦ | вариантов |", "|---|---|---|---|---|---|"]
    for it in report["not_in_catalog"]:
        lines.append(f"| {it['code'] or '—'} | {it['family']} | {it['name'][:80]} | "
                     f"{it['purchase'] or '—'} | {it['rrp'] or '—'} | {it['variants']} |")
    return "\n".join(lines) + "\n"


def _print_summary(report: dict) -> None:
    c = report["counts"]
    print(f"каталог {c['mounts']}: в прайсе {c['in_price']}, нет в прайсе {c['not_in_price']}")
    print(f"позиций прайса {c['price_lines']}, моделей мимо каталога: {len(report['not_in_catalog'])}")
    for r in report["rows"]:
        if r["status"]:
            print(f"  нет в прайсе: {r['id']} ({r['model']}, {r['price']} ₽)")


# ——— apply ———

def cmd_apply(snapshot_path: Path, write: bool) -> None:
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    rules = load_rules()
    data = load_mounts()
    mapping = json.loads(MAPPING.read_text(encoding="utf-8"))["items"] if MAPPING.exists() else {}

    by_sap = {it["sap"]: it for it in snap["items"]}
    changes, skipped = [], []
    for m in data["items"]:
        e = mapping.get(m["id"])
        if not e:
            if m["brand"] in rules["brands"]:
                skipped.append((m["id"], "нет в mapping"))
            continue
        if e.get("review"):
            # спорное сопоставление (серия не совпала, в прайсе только
            # самонаборный вариант) — цену не трогаем до решения человека
            skipped.append((m["id"], f"на проверку: {e['review']}"))
            continue
        prices = [by_sap[s] for s in e.get("sap") or [] if s in by_sap]
        if not prices:
            if rules["onMissing"] == "flag":
                m["note"] = (m.get("note") or "") + " · нет в прайсе поставщика"
            skipped.append((m["id"], "нет в прайсе"))
            continue
        rrp = min((p["rrp"] for p in prices if p["rrp"] is not None), default=None)
        purchase = min((p["purchase"] for p in prices if p["purchase"] is not None), default=None)
        if rrp is None:
            skipped.append((m["id"], "нет РРЦ"))
            continue

        if rules["mode"] == "ratio":
            target = rrp * rules["ratio"]
        else:  # per-item: своя наценка каждой позиции, зафиксированная в mapping
            factor = e.get("factor") or rules["ratio"]
            target = rrp * factor

        # Если расчёт разошёлся с текущей ценой меньше чем на 0,5%, это шум
        # пересчёта (наценка хранится дробью), а не изменение прайса: цену не
        # трогаем, иначе округление вверх поднимает весь каталог на 10 ₽ на
        # каждом прогоне без единого изменения у поставщика.
        if abs(target - m["price"]) / max(m["price"], 1) < 0.005:
            target = m["price"]
        new = round_price(max(target, rules["minPrice"]), rules["round"])

        if new != m["price"]:
            changes.append({"id": m["id"], "model": m["model"], "old": m["price"], "new": new,
                            "delta": new - m["price"], "pct": round((new / m["price"] - 1) * 100, 1),
                            "rrp": rrp, "purchase": purchase})
            if write:
                if rules.get("writePriceOld"):
                    m["priceOld"] = m["price"]
                m["price"] = new
        # не забываем актуальную дату прайса в карточке
        if write:
            m["priceDate"] = snap["source"]["date"]

    print(f"изменений: {len(changes)}, пропущено: {len(skipped)}"
          + ("" if write else " (dry-run, добавьте --write)"))
    for c in sorted(changes, key=lambda x: -abs(x["delta"]))[:40]:
        print(f"  {c['id']:28} {c['old']:>6} -> {c['new']:>6}  ({c['pct']:+.0f}%)  РРЦ {c['rrp']:.0f} закуп {c['purchase']:.0f}")
    if len(changes) > 40:
        print(f"  … и ещё {len(changes) - 40}")
    if skipped:
        print("пропущены:", sorted({s[1] for s in skipped}), len(skipped))

    if write and changes:
        if "priceDate" not in MOUNTS.read_text(encoding="utf-8"):
            _extend_type()
        MOUNTS.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        REPORTS.mkdir(parents=True, exist_ok=True)
        tag = snap["source"]["date"] or "unknown"
        (REPORTS / f"applied-{tag}.json").write_text(json.dumps(
            {"source": snap["source"], "rules": rules, "changes": changes}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")


def _extend_type() -> None:
    """В типе Mount появляется priceDate — правим lib/mounts.ts, если поля ещё нет."""
    ts = ROOT / "lib/mounts.ts"
    src = ts.read_text(encoding="utf-8")
    if "priceDate" in src:
        return
    src = src.replace("  price: number;", "  price: number;\n  /** дата прайса поставщика, по которому посчитана цена */\n  priceDate?: string;")
    ts.write_text(src, encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Сверка и обновление цен оснасток")
    ap.add_argument("cmd", choices=["map", "check", "apply"])
    ap.add_argument("--price", help="снапшот прайса (по умолчанию последний в content/prices)")
    ap.add_argument("--write", action="store_true", help="для apply: записать изменения в mounts.json")
    args = ap.parse_args(argv)

    snap = latest_snapshot(args.price)
    if args.cmd == "map":
        cmd_map(snap)
    elif args.cmd == "check":
        cmd_check(snap)
    else:
        cmd_apply(snap, args.write)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
