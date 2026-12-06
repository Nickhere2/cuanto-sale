import json
import re
from typing import Any, Dict, List, Optional, Tuple


_PACK_RE = re.compile(
    r"(?:\bpack\s*(?:de|x)?\s*(\d{1,3})\b|\b(\d{1,3})\s*(?:x|u|unid(?:ades)?)\b|\bx\s*(\d{1,3})\b)",
    re.IGNORECASE,
)

_MEASURE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(kg|kilos?|g|gr|grs|gramos?|l|lt|lts|litros?|ml|cc|cm3)\b",
    re.IGNORECASE,
)

_TRAP_KEYWORDS = (
    "funda",
    "estuche",
    "maletin",
    "maletín",
    "repuesto",
    "carcasa",
    "protector",
    "templado",
    "cable",
    "adaptador",
    "manual",
    "caja vacia",
    "caja vacía",
)


def _to_float(val: str) -> Optional[float]:
    try:
        return float(val.replace(",", "."))
    except ValueError:
        return None


def extract_pack_and_measure(title: str) -> Tuple[int, Optional[float], str]:
    pack_qty = 1
    pack_match = _PACK_RE.search(title)
    if pack_match:
        for grp in pack_match.groups():
            if grp:
                n = int(grp)
                if 1 < n <= 100:
                    pack_qty = n
                break

    measure_match = _MEASURE_RE.search(title)
    if measure_match:
        raw_num = _to_float(measure_match.group(1))
        raw_unit = measure_match.group(2).lower()
        if raw_num and raw_num > 0:
            if raw_unit.startswith("k"):
                return pack_qty, raw_num * pack_qty, "kg"
            if raw_unit.startswith("g"):
                return pack_qty, (raw_num / 1000.0) * pack_qty, "kg"
            if raw_unit.startswith("l"):
                return pack_qty, raw_num * pack_qty, "L"
            if raw_unit in ("ml", "cc", "cm3"):
                return pack_qty, (raw_num / 1000.0) * pack_qty, "L"

    return pack_qty, float(pack_qty), "u"


def is_likely_trap(query: str, title: str) -> bool:
    q_low = query.lower()
    t_low = title.lower()
    for kw in _TRAP_KEYWORDS:
        if kw in t_low and kw not in q_low:
            return True
    return False


def apply_rule_normalization(query: str, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    enriched: List[Dict[str, Any]] = []
    for item in items:
        copy = dict(item)
        pack_qty, std_amount, std_unit = extract_pack_and_measure(copy["title"])
        copy["pack_qty"] = pack_qty
        copy["std_amount"] = round(std_amount, 4) if std_amount else None
        copy["std_unit"] = std_unit
        copy["is_trap"] = is_likely_trap(query, copy["title"])
        copy["trap_reason"] = "Posible accesorio o repuesto" if copy["is_trap"] else None
        enriched.append(copy)
    return enriched


def compute_prices(items: List[Dict[str, Any]], include_shipping: bool = True) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in items:
        copy = dict(item)
        price = float(copy["price"])
        ship_cost = copy.get("shipping_cost")
        if include_shipping and ship_cost is not None:
            total = price + float(ship_cost)
        else:
            total = price
        copy["total_price"] = round(total, 2)

        std_amount = copy.get("std_amount")
        std_unit = copy.get("std_unit") or "u"
        if std_amount and std_amount > 0:
            copy["unit_price"] = round(total / float(std_amount), 2)
            copy["unit_label"] = f"$/{std_unit}"
        else:
            copy["unit_price"] = round(total, 2)
            copy["unit_label"] = "$/u"
        out.append(copy)
    return out


def annotate_size_comparison(ranked_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add 'size_insight' comparing smaller vs larger packs of the same unit (kg/L)."""
    if len(ranked_items) < 2:
        return ranked_items

    best = ranked_items[0]
    unit = best.get("std_unit")
    best_amt = float(best.get("std_amount") or 0)
    best_up = float(best.get("unit_price") or 0)

    if unit not in ("kg", "L") or best_amt <= 0 or best_up <= 0:
        return ranked_items

    same_unit = [
        it for it in ranked_items[1:]
        if it.get("std_unit") == unit and float(it.get("std_amount") or 0) > 0
    ]
    if not same_unit:
        return ranked_items

    larger = [it for it in same_unit if float(it["std_amount"]) > best_amt * 1.15]
    smaller = [it for it in same_unit if float(it["std_amount"]) < best_amt * 0.85]

    if larger:
        ref = min(larger, key=lambda x: float(x["unit_price"]))
        ref_up = float(ref["unit_price"])
        if ref_up > best_up:
            pct = round(((ref_up - best_up) / ref_up) * 100)
            if pct >= 3:
                best["size_insight"] = (
                    f"Envase chico rinde más: ahorrás ~{pct}% por {unit} frente al de {ref['std_amount']} {unit}"
                )
    elif smaller:
        ref = min(smaller, key=lambda x: float(x["unit_price"]))
        ref_up = float(ref["unit_price"])
        if ref_up > best_up:
            pct = round(((ref_up - best_up) / ref_up) * 100)
            if pct >= 3:
                best["size_insight"] = (
                    f"Conviene envase grande: ahorrás ~{pct}% por {unit} frente al de {ref['std_amount']} {unit}"
                )

    return ranked_items


async def enrich_with_gemini(
    query: str,
    items: List[Dict[str, Any]],
    gemini_api_key: Optional[str],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if not gemini_api_key or not items:
        return items, None

    try:
        import google.generativeai as genai  # type: ignore

        genai.configure(api_key=gemini_api_key)
        model = genai.GenerativeModel("gemini-3.5-flash-lite")

        compact = [
            {
                "idx": i,
                "title": it["title"][:140],
                "store": it["store"],
                "price": it["price"],
                "shipping_text": it.get("shipping_text", ""),
            }
            for i, it in enumerate(items[:25])
        ]

        prompt = (
            f'El usuario buscó: "{query}".\n'
            "Analiza estos productos reales de tiendas argentinas y devuelve SOLO un JSON válido con:\n"
            "{\n"
            '  "verdict": "1 frase corta y práctica indicando cuál conviene más y por qué (ej. si conviene 2 packs chicos)",\n'
            '  "items": [\n'
            "    {\n"
            '      "idx": 0,\n'
            '      "is_trap": false,\n'
            '      "trap_reason": "",\n'
            '      "pack_qty": 1,\n'
            '      "std_amount": 0.5,\n'
            '      "std_unit": "kg"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "Reglas:\n"
            "- Marca is_trap=true si es un accesorio, repuesto, funda, manual o producto distinto al pedido.\n"
            "- Convierte gramos a kg (500g -> std_amount: 0.5, std_unit: 'kg'), ml/cc a L, o deja 'u' si es por unidad.\n"
            "- Si dice pack x N (ej. 2 x 250g), std_amount es el total (0.5 kg) y pack_qty=2.\n"
            "- NO inventes ni modifiques precios.\n\n"
            f"Productos:\n{json.dumps(compact, ensure_ascii=False)}"
        )

        resp = model.generate_content(
            prompt,
            generation_config={"response_mime_type": "application/json", "temperature": 0.1},
        )
        data = json.loads(resp.text)
        by_idx = {int(x["idx"]): x for x in data.get("items", []) if "idx" in x}

        for i, it in enumerate(items):
            if i in by_idx:
                ai = by_idx[i]
                it["is_trap"] = bool(ai.get("is_trap", it.get("is_trap", False)))
                if ai.get("trap_reason"):
                    it["trap_reason"] = str(ai["trap_reason"])
                if ai.get("std_amount") and float(ai["std_amount"]) > 0:
                    it["std_amount"] = float(ai["std_amount"])
                if ai.get("std_unit") in ("kg", "L", "u"):
                    it["std_unit"] = ai["std_unit"]
                if ai.get("pack_qty"):
                    it["pack_qty"] = int(ai["pack_qty"])

        return items, data.get("verdict")
    except Exception:
        return items, None
