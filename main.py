import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from db import (
    add_saved_item,
    clear_saved_items,
    delete_saved_item,
    get_cached_search,
    init_db,
    list_saved_items,
    set_cached_search,
)
from normalizer import (
    annotate_size_comparison,
    apply_rule_normalization,
    compute_prices,
    enrich_with_gemini,
)
from searchers import extract_product_from_url, run_all_searches

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Cuánto Sale API", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


class SearchRequest(BaseModel):
    query: str
    normalize: bool = True
    include_shipping: bool = True
    scope: str = "all"
    hide_traps: bool = True
    postal_code: str = "5000"
    gemini_api_key: Optional[str] = None
    serper_api_key: Optional[str] = None
    force_refresh: bool = False


class SaveListItemRequest(BaseModel):
    query: str = ""
    title: str
    store: str
    store_type: str = "Conocida"
    price: float
    shipping_cost: Optional[float] = None
    shipping_status: str = "confirm"
    total_price: float
    unit_price: Optional[float] = None
    unit_label: Optional[str] = None
    url: str
    image: Optional[str] = None


def _rank_items(items: List[Dict[str, Any]], normalize: bool) -> List[Dict[str, Any]]:
    sort_field = "unit_price" if normalize else "total_price"
    return sorted(
        items,
        key=lambda x: (
            float(x.get(sort_field) or x["total_price"]),
            0 if x.get("shipping_status") in ("free", "known") else 1,
        ),
    )


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "has_env_gemini": bool(os.getenv("GEMINI_API_KEY")),
        "has_env_serper": bool(os.getenv("SERPER_API_KEY")),
    }


@app.post("/api/search")
async def api_search(req: SearchRequest) -> Dict[str, Any]:
    raw_input = req.query.strip()
    if not raw_input:
        raise HTTPException(status_code=400, detail="Ingresa un producto o pega un link para buscar.")

    t0 = time.perf_counter()
    url_context: Optional[Dict[str, Any]] = None
    query = raw_input

    if raw_input.lower().startswith(("http://", "https://")):
        url_context = await extract_product_from_url(raw_input)
        query = url_context["clean_query"]

    gemini_key = (req.gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip() or None
    serper_key = (req.serper_api_key or os.getenv("SERPER_API_KEY") or "").strip() or None

    cache_key = f"{query.lower()}|{req.scope}|{bool(serper_key)}|{bool(gemini_key)}"
    cached_raw = None if req.force_refresh else get_cached_search(cache_key)

    if cached_raw:
        raw_items = cached_raw["items"]
        ai_verdict = cached_raw.get("ai_verdict")
        from_cache = True
    else:
        raw_items = await run_all_searches(
            query=query,
            scope=req.scope,
            serper_api_key=serper_key,
            include_ml_browser=True,
        )
        raw_items = apply_rule_normalization(query, raw_items)
        raw_items, ai_verdict = await enrich_with_gemini(query, raw_items, gemini_key)
        set_cached_search(cache_key, {"items": raw_items, "ai_verdict": ai_verdict})
        from_cache = False

    priced = compute_prices(raw_items, include_shipping=req.include_shipping)
    traps = [it for it in priced if it.get("is_trap")]
    clean = [it for it in priced if not it.get("is_trap")] if req.hide_traps else priced

    ranked = _rank_items(clean, normalize=req.normalize)
    if req.normalize:
        ranked = annotate_size_comparison(ranked)

    winner = ranked[0] if ranked else None

    savings_pct = None
    if len(ranked) >= 2:
        metric = "unit_price" if req.normalize else "total_price"
        best_val = float(ranked[0][metric])
        others = sorted(float(x[metric]) for x in ranked[1:])
        mid_val = others[len(others) // 2]
        if mid_val > best_val > 0:
            savings_pct = round(((mid_val - best_val) / mid_val) * 100)

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "query": query,
        "url_context": url_context,
        "winner": winner,
        "savings_pct": savings_pct,
        "results": ranked,
        "hidden_traps": traps,
        "ai_verdict": ai_verdict,
        "ai_active": bool(gemini_key),
        "serper_active": bool(serper_key),
        "cached": from_cache,
        "timing_ms": elapsed_ms,
    }


@app.get("/api/list")
def api_get_list() -> Dict[str, Any]:
    items = list_saved_items()
    total = round(sum(float(x["total_price"]) for x in items), 2)
    grouped: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"store": "", "count": 0, "subtotal": 0.0})
    for it in items:
        st = it["store"]
        grouped[st]["store"] = st
        grouped[st]["count"] += 1
        grouped[st]["subtotal"] = round(grouped[st]["subtotal"] + float(it["total_price"]), 2)
    by_store = sorted(grouped.values(), key=lambda x: x["subtotal"], reverse=True)
    return {"items": items, "total_estimated": total, "by_store": by_store}


@app.post("/api/list")
def api_add_list_item(item: SaveListItemRequest) -> Dict[str, Any]:
    item_id = add_saved_item(item.model_dump())
    return {"ok": True, "id": item_id}


@app.delete("/api/list/{item_id}")
def api_delete_list_item(item_id: int) -> Dict[str, Any]:
    delete_saved_item(item_id)
    return {"ok": True}


@app.delete("/api/list")
def api_clear_list() -> Dict[str, Any]:
    clear_saved_items()
    return {"ok": True}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.json")
def manifest() -> FileResponse:
    return FileResponse(STATIC_DIR / "manifest.json")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
