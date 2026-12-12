"""
Разбор прайс-листа Trodat («Тродат Рус») в нормализованный вид.

Прайс приходит письмом как xlsx: шапка с датой, строка с колонками на 4-й
строке, дальше позиции, разделённые строками-разделами (в колонке «Название»,
SAP-код пуст). Колонки, которые нам нужны:

    D  Базовая цена для дистрибьюторов с НДС   — от неё считаются скидки
    E  Базовая цена для дистрибьюторов АКЦИЯ   — цена со скидкой по акции
    F  Базовая цена для оптового канала        — не наша колонка, но пусть
    G  Рекомендованная розничная цена (РРЦ)    — от неё считаем свою цену
    H  Скидка по акции (доля, отрицательная)
    I  Акция / Новинка, J «Скидка не даётся», K «Спец заказ» — метки

E = D * (1 + H), проверено на 46025: 387.71 * (1 - 0.0973) = 350. Поэтому
эффективная закупочная цена = E, если заполнена, иначе D.

Проверка «колонки не поехали» встроена: если в строке с SAP-кодом нет
названия или нет ни одной цены — это ошибка разбора, а не пустая позиция.

Запуск:  python3 scripts/prices/trodat.py <прайс.xlsx> [--out путь.json]
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

import openpyxl

# Заголовки, по которым находим строку шапки и сами колонки. Сравниваем по
# началу строки без переносов: поставщик то добавляет «\n с НДС», то нет.
COLUMNS = {
    "sap": "SAP-код",
    "name": "Название",
    "pack": "Количество в упаковке",
    "base": "Базовая цена для дистрибьюторов",
    "promo": "Базовая цена для дистрибьюторов\n с НДС\nАКЦИЯ",
    "wholesale": "Базовая цена для оптового канала",
    "rrp": "Рекомендованная розничная цена",
    "discount": "Скидка по акции",
    "action": "Акция / Новинка",
    "noDiscount": "Скидка не дается",
    "special": "Спец заказ",
}

# Раздел прайса -> семейство в нашем каталоге (поле series у оснастки).
SECTIONS = {
    "PRINTY LINE": "printy",
    "MICRO PRINTY": "micro",
    "СЕРИЯ IDEAL": "ideal",
    "PROFESSIONAL LINE": "professional",
    "CLASSIC LINE": "classic",
    "ОСНАСТКИ ДЛЯ ШТЕМПЕЛЕПРОИЗВОДИТЕЛЕЙ": "stamp",
    "ДОПОЛНИТЕЛЬНЫЙ АССОРТИМЕНТ": "extra",
    "РАСХОДНЫЕ МАТЕРИАЛЫ": "ink",
    "МАТЕРИАЛЫ ДЛЯ ПРОИЗВОДСТВА КЛИШЕ": "plate",
    "ФЛЭШ ПЕЧАТИ": "flash",
    "POS": "pos",
}

MODEL_RE = re.compile(r"^\s*(\d{3,5}(?:/[A-Za-z0-9.]+)?)\b")
SIZE_RE = re.compile(r"(?:диам\.?|диамм\.?|диаметр)\s*[.:]?\s*(\d{2,3}(?:[.,]\d)?)\s*мм", re.I)
RECT_RE = re.compile(r"(\d{2,3})\s*[хx×]\s*(\d{2,3})\s*мм", re.I)
DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")


def model_code(name: str) -> str:
    """Модель из начала названия: «4642 PRINTY 4.0 …» -> 4642, «4911/DB TYPO …» -> 4911/DB."""
    m = MODEL_RE.match(name or "")
    return m.group(1) if m else ""


def code_is_db(name: str) -> bool:
    """Код с пометкой /DB — самонаборный вариант той же модели."""
    return "/DB" in model_code(name).upper()


def size_of(name: str) -> dict[str, float | None]:
    """Размер поля под клише, если он есть в названии. У оснасток под печать — диаметр."""
    out: dict[str, float | None] = {"diameterMm": None, "lengthMm": None, "widthMm": None}
    m = SIZE_RE.search(name or "")
    if m:
        out["diameterMm"] = float(m.group(1).replace(",", "."))
    else:
        m = RECT_RE.search(name or "")
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            out["lengthMm"], out["widthMm"] = max(a, b), min(a, b)
    return out


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).replace("\xa0", "").replace(" ", "").replace(",", ".").strip()
    if not s or s in {"-", "—"}:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _text(v):
    if v is None:
        return ""
    return " ".join(str(v).replace("\xa0", " ").split())


def find_header(ws) -> tuple[int, dict[str, int]]:
    """Строка шапки и номера колонок. Бросаем, если шапку не нашли: молча
    разобрать чужой файл как прайс — хуже, чем упасть."""
    for r in range(1, min(ws.max_row, 20) + 1):
        first = _text(ws.cell(r, 1).value).lower()
        if first.startswith("sap"):
            cols = {}
            for c in range(1, ws.max_column + 1):
                head = _text(ws.cell(r, c).value)
                for key in COLUMNS:
                    if head.lower().startswith(COLUMNS[key].lower()):
                        cols.setdefault(key, c)
            missing = [k for k in ("sap", "name", "base", "rrp") if k not in cols]
            if missing:
                raise ValueError(f"в шапке нет колонок: {missing}")
            return r, cols
    raise ValueError("не нашли строку шапки «SAP-код» — это не прайс Trodat?")


def price_date(path: Path, ws) -> str | None:
    """Дата прайса: из названия файла, иначе из шапки листа."""
    for text in (path.stem, _text(ws.cell(1, 2).value), _text(ws.cell(1, 1).value)):
        m = DATE_RE.search(text or "")
        if m:
            d, mo, y = m.groups()
            return f"{y}-{mo}-{d}"
    return None


def parse(path: Path) -> dict:
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb["ПрайсЛист"] if "ПрайсЛист" in wb.sheetnames else wb.worksheets[0]
    head, cols = find_header(ws)

    items, section, errors = [], None, []
    for r in range(head + 1, ws.max_row + 1):
        sap_raw = ws.cell(r, cols["sap"]).value
        name = _text(ws.cell(r, cols["name"]).value)
        if sap_raw in (None, ""):
            if name:
                section = name
            continue
        if not name:
            errors.append({"row": r, "error": "SAP-код без названия"})
            continue

        def col(key):
            c = cols.get(key)
            return ws.cell(r, c).value if c else None

        base = _num(col("base"))
        promo = _num(col("promo"))
        rrp = _num(col("rrp"))
        if base is None and rrp is None:
            errors.append({"row": r, "sap": str(sap_raw), "error": "нет ни одной цены"})
            continue

        flags = [f for f in (_text(col("action")), _text(col("noDiscount")), _text(col("special"))) if f]
        items.append({
            "sap": str(sap_raw).strip(),
            "section": section,
            "family": SECTIONS.get(section or "", "other"),
            "code": model_code(name),
            "name": name,
            **size_of(name),
            # Самонаборный вариант и пустая оснастка делят код модели (4928 TYPO
            # и 4928 — разные изделия и разные цены), поэтому признак нужен для
            # сопоставления, иначе 1290 ₽ «пустой» оснастке достаётся РРЦ штампа.
            "typo": ("TYPO" in name.upper()) or ("САМОНАБОР" in name.upper()) or code_is_db(name),
            "pack": _num(col("pack")),
            "base": base,
            "promo": promo,
            "purchase": promo if promo is not None else base,
            "wholesale": _num(col("wholesale")),
            "rrp": rrp,
            "discount": _num(col("discount")),
            "flags": flags,
        })

    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "supplier": "Trodat (ООО «Тродат Рус»)",
        "source": {
            "file": path.name,
            "date": price_date(path, ws),
            "sha256": digest,
            "parsedAt": dt.date.today().isoformat(),
            "sheet": ws.title,
        },
        "columns": {
            "base": "Базовая цена для дистрибьюторов с НДС",
            "promo": "Базовая цена для дистрибьюторов с НДС, акция",
            "wholesale": "Базовая цена для оптового канала с НДС",
            "rrp": "Рекомендованная розничная цена с НДС",
        },
        "sections": {s: f for s, f in SECTIONS.items()},
        "errors": errors,
        "items": items,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Прайс Trodat: xlsx -> нормализованный JSON")
    ap.add_argument("xlsx", type=Path)
    ap.add_argument("--out", type=Path, help="куда положить JSON (по умолчанию content/prices/trodat-<дата>.json)")
    args = ap.parse_args(argv)

    data = parse(args.xlsx)
    out = args.out or Path("content/prices") / f"trodat-{data['source']['date'] or 'unknown'}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    fams: dict[str, int] = {}
    for it in data["items"]:
        fams[it["family"]] = fams.get(it["family"], 0) + 1
    print(f"{out}: {len(data['items'])} позиций, разделы {fams}")
    if data["errors"]:
        print(f"строк с ошибками: {len(data['errors'])}", file=sys.stderr)
        for e in data["errors"][:10]:
            print("  ", e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
