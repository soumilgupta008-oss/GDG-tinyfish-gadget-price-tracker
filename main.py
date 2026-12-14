import asyncio
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
TINYFISH_RUN_ASYNC_URL = "https://agent.tinyfish.ai/v1/automation/run-async"
TINYFISH_RUN_STATUS_URL = "https://agent.tinyfish.ai/v1/runs/{run_id}"

RETAILER_URLS: dict[str, str] = {
    "Amazon India": "https://www.amazon.in/s?k={q}",
    "Flipkart": "https://www.flipkart.com/search?q={q}",
    "Croma": "https://www.croma.com/searchB?q={q}%3Arelevance",
    "Reliance Digital": "https://www.reliancedigital.in/search?q={q}",
}

CACHE_TTL_SECONDS = 300  # 5 minutes
POLL_INTERVAL_SECONDS = 5
MAX_POLL_SECONDS = 180

# In-memory cache keyed by (retailer, normalized_query, normalized_pincode)
_RETAILER_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_TINYFISH_SEMAPHORE = asyncio.Semaphore(1)

app = FastAPI(title="Bounty 2: Gadget Price Checker")


class CheckRetailerRequest(BaseModel):
    retailer: str
    query: str
    pincode: Optional[str] = ""
    bank_cards: Optional[str] = ""
    max_budget: Optional[Any] = None
    force_fresh: bool = False
    low_confidence_override: bool = False


def parse_inr_price(value: Any) -> Optional[int]:
    """Strip INR currency symbols, spaces, and commas and return an integer amount."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(value)) if value >= 0 else None

    text = str(value).strip()
    if not text:
        return None

    # Strip ₹, Rs., Rs, INR, spaces, and commas before numeric extraction
    cleaned = re.sub(r"(?i)(?:₹|rs\.?|inr|\s|,)", "", text)
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    return int(round(float(match.group(0))))


def _extract_json_payload(raw_result: Any) -> dict[str, Any]:
    """Parse TinyFish result field whether it is already a dict or a JSON string."""
    if isinstance(raw_result, dict):
        return raw_result
    if isinstance(raw_result, str):
        text = raw_result.strip()
        # Strip optional markdown fences
        fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
        if fence_match:
            text = fence_match.group(1).strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _parse_user_cards(bank_cards_str: Optional[str]) -> list[dict[str, Optional[str]]]:
    """Parse user-declared bank cards into normalized (bank, card_type) entries."""
    if not bank_cards_str or not bank_cards_str.strip():
        return []

    known_banks = [
        "standard chartered",
        "hdfc",
        "icici",
        "sbi",
        "axis",
        "kotak",
        "amex",
        "american express",
        "idfc",
        "rbl",
        "yes",
        "hsbc",
        "citibank",
        "citi",
        "indusind",
        "bob",
        "bank of baroda",
        "onecard",
        "au",
        "federal",
        "pnb",
        "canara",
        "union bank",
        "flipkart axis",
        "amazon pay icici",
    ]

    cards: list[dict[str, Optional[str]]] = []
    for chunk in re.split(r"[,;\n]+", bank_cards_str):
        entry = chunk.strip().lower()
        if not entry:
            continue
        card_type: Optional[str] = None
        if "credit" in entry:
            card_type = "credit"
        elif "debit" in entry:
            card_type = "debit"

        matched_bank: Optional[str] = None
        for bank in known_banks:
            if bank in entry:
                matched_bank = bank
                break
        if not matched_bank:
            # Fallback to first meaningful token
            tokens = [
                t for t in re.split(r"\s+", entry)
                if t not in {"card", "cards", "bank", "credit", "debit"}
            ]
            matched_bank = tokens[0] if tokens else entry

        cards.append({"bank": matched_bank, "card_type": card_type, "raw": chunk.strip()})
    return cards


def _format_inr_amount(amount: int) -> str:
    """Format an integer INR amount with Indian comma grouping (e.g., 114900 -> ₹1,14,900)."""
    s = str(amount)
    if len(s) <= 3:
        return f"₹{s}"
    last3 = s[-3:]
    rest = s[:-3]
    groups = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    return "₹" + ",".join(reversed(groups)) + "," + last3


def _compute_best_offer_no_card_filter(
    listed_price: Optional[int],
    instant_discounts: list[dict[str, Any]],
    cashback_offers: list[Any],
) -> tuple[Optional[int], Optional[dict[str, Any]]]:
    """When bank_cards is empty, evaluate all instant_discounts and cashback_offers across all banks."""
    if not listed_price:
        return None, None

    best_amount = 0
    best_offer: Optional[dict[str, Any]] = None

    for offer in instant_discounts:
        if not isinstance(offer, dict):
            continue
        provider = str(offer.get("provider") or "").strip()
        offer_type = str(offer.get("card_type") or "").strip()
        amount_or_pct = str(offer.get("amount_or_pct") or "").strip()
        max_cap = parse_inr_price(offer.get("max_cap"))
        min_order = parse_inr_price(offer.get("min_order_value"))

        if not amount_or_pct:
            continue
        if min_order and listed_price < min_order:
            continue

        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", amount_or_pct)
        if pct_match:
            pct = float(pct_match.group(1))
            discount_val = int(round(listed_price * (pct / 100.0)))
        else:
            discount_val = parse_inr_price(amount_or_pct) or 0

        if max_cap and max_cap > 0:
            discount_val = min(discount_val, max_cap)

        card_label = f"{provider} {offer_type}".strip() or "Bank Card"
        if discount_val > best_amount:
            best_amount = discount_val
            best_offer = {
                "provider": provider or card_label,
                "card_type": offer_type or None,
                "amount_or_pct": amount_or_pct,
                "max_cap": max_cap,
                "min_order_value": min_order,
                "computed_discount": discount_val,
                "matched_card": card_label,
                "source": "instant_discount",
                "label": f"Best available offer (no card filter): {_format_inr_amount(discount_val)} off with {card_label}",
            }

    for cb in cashback_offers:
        if isinstance(cb, dict):
            cb_text = " ".join(
                str(v) for v in [cb.get("provider"), cb.get("card_type"), cb.get("amount_or_pct"), cb.get("description")] if v
            ).strip()
        else:
            cb_text = str(cb or "").strip()
        if not cb_text:
            continue

        # Check optional min order / max cap in cashback text
        min_match = re.search(r"(?:min(?:imum)?(?:\s+order|\s+spend|\s+purchase)?)\s*(?:of|:)?\s*(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", cb_text, re.IGNORECASE)
        if min_match:
            min_order_cb = parse_inr_price(min_match.group(1))
            if min_order_cb and listed_price < min_order_cb:
                continue

        cap_match = re.search(r"(?:up\s*to|upto|max(?:imum)?)\s*(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", cb_text, re.IGNORECASE)
        cap_cb = parse_inr_price(cap_match.group(1)) if cap_match else None

        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", cb_text)
        if pct_match:
            pct = float(pct_match.group(1))
            cb_val = int(round(listed_price * (pct / 100.0)))
        else:
            amt_match = re.search(r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", cb_text, re.IGNORECASE)
            cb_val = parse_inr_price(amt_match.group(1)) if amt_match else 0

        if cap_cb and cap_cb > 0:
            cb_val = min(cb_val, cap_cb)

        card_match = re.search(r"(?:on|with|using)\s+(.+?)(?:\s*\(|$)", cb_text, re.IGNORECASE)
        card_label = card_match.group(1).strip(" .") if card_match else cb_text

        if cb_val > best_amount:
            best_amount = cb_val
            best_offer = {
                "provider": card_label,
                "card_type": "Cashback",
                "amount_or_pct": pct_match.group(0) if pct_match else _format_inr_amount(cb_val),
                "max_cap": cap_cb,
                "min_order_value": None,
                "computed_discount": cb_val,
                "matched_card": card_label,
                "source": "cashback",
                "label": f"Best available offer (no card filter): {_format_inr_amount(cb_val)} off with {card_label}",
            }

    if best_amount <= 0:
        return None, None
    return best_amount, best_offer


def _compute_best_instant_discount(
    listed_price: Optional[int],
    instant_discounts: list[dict[str, Any]],
    user_cards: list[dict[str, Optional[str]]],
) -> tuple[Optional[int], Optional[dict[str, Any]]]:
    """Return (single_largest_eligible_discount_inr, applied_offer_details)."""
    if not listed_price or not user_cards or not instant_discounts:
        return None, None

    best_amount = 0
    best_offer: Optional[dict[str, Any]] = None

    for offer in instant_discounts:
        if not isinstance(offer, dict):
            continue
        provider = str(offer.get("provider") or "").strip().lower()
        offer_type = str(offer.get("card_type") or "").strip().lower()
        amount_or_pct = str(offer.get("amount_or_pct") or "").strip()
        max_cap = parse_inr_price(offer.get("max_cap"))
        min_order = parse_inr_price(offer.get("min_order_value"))

        if not provider or not amount_or_pct:
            continue
        if min_order and listed_price < min_order:
            continue

        # Check if any user card matches provider and card type
        matched_user_card = None
        for uc in user_cards:
            bank_token = uc["bank"] or ""
            if not bank_token:
                continue
            bank_match = (bank_token in provider) or (provider in bank_token)
            if not bank_match:
                continue

            uc_type = uc["card_type"]
            if uc_type and offer_type:
                has_credit = "credit" in offer_type
                has_debit = "debit" in offer_type
                if (has_credit or has_debit) and uc_type not in offer_type:
                    continue
            matched_user_card = uc
            break

        if not matched_user_card:
            continue

        # Compute discount INR
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", amount_or_pct)
        if pct_match:
            pct = float(pct_match.group(1))
            discount_val = int(round(listed_price * (pct / 100.0)))
        else:
            discount_val = parse_inr_price(amount_or_pct) or 0

        if max_cap and max_cap > 0:
            discount_val = min(discount_val, max_cap)

        if discount_val > best_amount:
            best_amount = discount_val
            best_offer = {
                "provider": offer.get("provider"),
                "card_type": offer.get("card_type"),
                "amount_or_pct": offer.get("amount_or_pct"),
                "max_cap": max_cap,
                "min_order_value": min_order,
                "computed_discount": discount_val,
                "matched_card": matched_user_card["raw"],
            }

    if best_amount <= 0:
        return None, None
    return best_amount, best_offer


def _build_tinyfish_goal(retailer: str, query: str, pincode: str) -> str:
    pincode_instruction = (
        f"If a pincode input is directly visible on the product page without login, check delivery for '{pincode}'."
        if pincode
        else "Read general availability and delivery estimate if shown."
    )
    return (
        f"You are already on {retailer}'s search results page for '{query}'. "
        "Check ONLY the first page of search results—do NOT paginate to page 2 or 3. "
        "If no exact matching product is visible on page 1, immediately return status 'not_found'. "
        "Click the single best exact matching product listing (match exact model, RAM, and storage; "
        "ignore accessories, cases, renewed/refurbished items, or wrong storage/RAM variants). "
        "If blocked by a CAPTCHA or bot-wall, stop and report blocked status. "
        f"{pincode_instruction} "
        "On the product page, open/expand the Bank Offers / Available Offers panel if visible. "
        "Extract and return ONLY a single valid JSON object with these exact keys:\n"
        "{\n"
        '  "status": "ok" | "out_of_stock" | "blocked" | "not_found",\n'
        '  "reason": string or null,\n'
        '  "listed_title": string or null,\n'
        '  "matched_variant": string or null,\n'
        '  "listed_price": string or null,\n'
        '  "mrp": string or null,\n'
        '  "discount_pct": string or null,\n'
        '  "seller": string or null,\n'
        '  "availability": string or null,\n'
        '  "delivery_estimate": string or null,\n'
        '  "product_url": string or null,\n'
        '  "match_confidence": "High" | "Medium" | "Low",\n'
        '  "instant_discounts": [\n'
        '    {"provider": string, "card_type": string, "amount_or_pct": string, "max_cap": string or null, "min_order_value": string or null}\n'
        "  ],\n"
        '  "cashback_offers": [string],\n'
        '  "no_cost_emi": [string],\n'
        '  "exchange_offers": [string]\n'
        "}\n"
        "Do not invent prices or fields. If a field is unavailable, set it to null or []."
    )


def _classify_failure(message: str) -> str:
    lower = message.lower()
    if any(k in lower for k in ["block", "captcha", "access denied", "403", "forbidden", "bot"]):
        return "Blocked"
    if "timeout" in lower or "timed out" in lower:
        return "Timeout"
    if any(k in lower for k in ["out of stock", "unavailable", "sold out"]):
        return "Out of Stock"
    return "Blocked" if "denied" in lower else "Error"


def _format_retailer_response(
    retailer: str,
    raw_data: dict[str, Any],
    base_status: str,
    reason: Optional[str],
    retrieved_at: str,
    req: CheckRetailerRequest,
    is_cached: bool,
) -> dict[str, Any]:
    listed_price = parse_inr_price(raw_data.get("listed_price"))
    mrp = parse_inr_price(raw_data.get("mrp"))

    discount_pct = raw_data.get("discount_pct")
    if discount_pct is None and listed_price and mrp and mrp > listed_price:
        discount_pct = f"{round(((mrp - listed_price) / mrp) * 100)}%"

    instant_discounts = raw_data.get("instant_discounts") or []
    if not isinstance(instant_discounts, list):
        instant_discounts = []

    cashback_offers = raw_data.get("cashback_offers") or []
    if not isinstance(cashback_offers, list):
        cashback_offers = []

    user_cards = _parse_user_cards(req.bank_cards)
    if not user_cards:
        applied_discount_inr, applied_offer = _compute_best_offer_no_card_filter(
            listed_price, instant_discounts, cashback_offers
        )
    else:
        applied_discount_inr, applied_offer = _compute_best_instant_discount(
            listed_price, instant_discounts, user_cards
        )

    effective_price: Optional[int] = None
    if listed_price is not None:
        effective_price = max(0, listed_price - (applied_discount_inr or 0))

    has_product = bool(raw_data.get("listed_title") or raw_data.get("matched_variant"))
    match_confidence = (raw_data.get("match_confidence") or "Medium") if has_product else None
    if has_product and req.low_confidence_override:
        match_confidence = "Low"

    availability_text = str(raw_data.get("availability") or "").lower()
    raw_status = str(raw_data.get("status") or "").lower()
    final_status = base_status

    if raw_status == "blocked":
        final_status = "Blocked"
    elif raw_status == "out_of_stock" or any(
        k in availability_text for k in ["out of stock", "currently unavailable", "sold out"]
    ):
        final_status = "Out of Stock"
    elif raw_status == "not_found" or (
        final_status in {"Done", "Cached"} and not has_product and listed_price is None
    ):
        final_status = "Not Found"
    elif is_cached and final_status == "Done":
        final_status = "Cached"

    max_budget_val = parse_inr_price(req.max_budget)
    over_budget = bool(
        max_budget_val is not None and effective_price is not None and effective_price > max_budget_val
    )

    return {
        "retailer": retailer,
        "status": final_status,
        "cached": is_cached,
        "reason": reason or raw_data.get("reason"),
        "listed_title": raw_data.get("listed_title"),
        "matched_variant": raw_data.get("matched_variant"),
        "listed_price": listed_price,
        "mrp": mrp,
        "discount_pct": discount_pct,
        "seller": raw_data.get("seller"),
        "availability": raw_data.get("availability"),
        "delivery_estimate": raw_data.get("delivery_estimate"),
        "product_url": raw_data.get("product_url") if has_product else None,
        "match_confidence": match_confidence,
        "instant_discounts": instant_discounts,
        "applied_discount_inr": applied_discount_inr,
        "applied_offer": applied_offer,
        "effective_price": effective_price,
        "over_budget": over_budget,
        "cashback_offers": raw_data.get("cashback_offers") or [],
        "no_cost_emi": raw_data.get("no_cost_emi") or [],
        "exchange_offers": raw_data.get("exchange_offers") or [],
        "retrieved_at": retrieved_at,
    }


async def _run_tinyfish_task(
    api_key: str, start_url: str, goal: str
) -> tuple[str, dict[str, Any], Optional[str]]:
    """Start async TinyFish run (with proxy_config 400 fallback) and poll until completion."""
    headers = {
        "X-API-Key": api_key,
        "Content-Type": "application/json",
    }
    payload_with_proxy = {
        "url": start_url,
        "goal": goal,
        "browser_profile": "stealth",
        "proxy_config": {"enabled": True, "country_code": "IN"},
    }
    payload_without_proxy = {
        "url": start_url,
        "goal": goal,
        "browser_profile": "stealth",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(TINYFISH_RUN_ASYNC_URL, headers=headers, json=payload_with_proxy)
        if resp.status_code == 400:
            # Retry immediately without proxy_config if 400 is returned
            resp = await client.post(
                TINYFISH_RUN_ASYNC_URL, headers=headers, json=payload_without_proxy
            )

        if resp.status_code >= 400:
            detail = resp.text[:300]
            return _classify_failure(detail), {}, f"TinyFish API error ({resp.status_code}): {detail}"

        start_data = resp.json()
        run_id = start_data.get("run_id") or start_data.get("id")
        if not run_id:
            return "Error", {}, "TinyFish did not return a run_id."

        print(f"[TinyFish] Started run_id={run_id} url={start_url}", flush=True)
        deadline = time.monotonic() + MAX_POLL_SECONDS
        poll_url = TINYFISH_RUN_STATUS_URL.format(run_id=run_id)
        last_status: Optional[str] = None
        last_http_code: Optional[int] = None

        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            poll_resp = await client.get(poll_url, headers=headers)
            last_http_code = poll_resp.status_code

            if poll_resp.status_code in {401, 403, 404}:
                snippet = poll_resp.text[:200]
                print(
                    f"[TinyFish] Poll run_id={run_id} http={poll_resp.status_code} (exiting)",
                    flush=True,
                )
                status_label = "Blocked" if poll_resp.status_code in {401, 403} else "Error"
                return status_label, {}, f"TinyFish poll HTTP {poll_resp.status_code}: {snippet}"

            if poll_resp.status_code >= 400:
                print(
                    f"[TinyFish] Poll run_id={run_id} http={poll_resp.status_code} status=None",
                    flush=True,
                )
                continue

            run_data = poll_resp.json()
            run_status = str(run_data.get("status") or "").upper()
            last_status = run_status
            print(
                f"[TinyFish] Poll run_id={run_id} http={poll_resp.status_code} status={run_status}",
                flush=True,
            )

            if run_status in {"COMPLETED", "SUCCEEDED", "DONE"}:
                raw_output = run_data.get("result") or run_data.get("resultJson") or run_data.get("output")
                extracted = _extract_json_payload(raw_output)
                if not extracted:
                    return "Error", {}, "Completed run returned empty or unparseable result."
                return "Done", extracted, extracted.get("reason")

            if run_status in {"FAILED", "CANCELLED", "CANCELED", "TIMED_OUT"}:
                err_msg = str(
                    run_data.get("error")
                    or run_data.get("message")
                    or f"TinyFish task ended with status {run_status}."
                )
                fail_label = "Timeout" if run_status == "TIMED_OUT" else _classify_failure(err_msg)
                return fail_label, {}, err_msg

        try:
            await client.post(f"https://agent.tinyfish.ai/v1/runs/{run_id}/cancel", headers=headers)
        except Exception:
            pass

        return (
            "Timeout",
            {},
            f"Timed out after {MAX_POLL_SECONDS}s (run_id={run_id}, last_status={last_status}, last_http={last_http_code})",
        )


@app.get("/")
async def serve_index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.post("/api/check-retailer")
async def check_retailer(req: CheckRetailerRequest) -> dict[str, Any]:
    if req.retailer not in RETAILER_URLS:
        raise HTTPException(status_code=400, detail=f"Unsupported retailer: {req.retailer}")

    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Product query is required.")

    pincode = (req.pincode or "").strip()
    cache_key = (req.retailer, query.lower(), pincode.lower())

    if not req.force_fresh and cache_key in _RETAILER_CACHE:
        cached_entry = _RETAILER_CACHE[cache_key]
        if time.time() - cached_entry["timestamp"] < CACHE_TTL_SECONDS:
            return _format_retailer_response(
                retailer=req.retailer,
                raw_data=cached_entry["raw_data"],
                base_status=cached_entry["status"],
                reason=cached_entry["reason"],
                retrieved_at=cached_entry["retrieved_at"],
                req=req,
                is_cached=True,
            )

    api_key = os.getenv("TINYFISH_API_KEY", "").strip()
    if not api_key or api_key == "PASTE_YOUR_NEW_VIT_KEY_HERE":
        return _format_retailer_response(
            retailer=req.retailer,
            raw_data={},
            base_status="Error",
            reason="TINYFISH_API_KEY is missing or still set to placeholder in .env.",
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            req=req,
            is_cached=False,
        )

    goal = _build_tinyfish_goal(req.retailer, query, pincode)
    encoded_query = quote_plus(query)
    async with _TINYFISH_SEMAPHORE:
        status, raw_data, reason = await _run_tinyfish_task(
            api_key=api_key,
            start_url=RETAILER_URLS[req.retailer].format(q=encoded_query),
            goal=goal,
        )
    retrieved_at = datetime.now(timezone.utc).isoformat()

    if status in {"Done", "Out of Stock", "Blocked"}:
        _RETAILER_CACHE[cache_key] = {
            "timestamp": time.time(),
            "raw_data": raw_data,
            "status": status,
            "reason": reason,
            "retrieved_at": retrieved_at,
        }

    return _format_retailer_response(
        retailer=req.retailer,
        raw_data=raw_data,
        base_status=status,
        reason=reason,
        retrieved_at=retrieved_at,
        req=req,
        is_cached=False,
    )
