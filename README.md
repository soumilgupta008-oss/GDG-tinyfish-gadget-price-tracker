# Bounty 2: Gadget Price Checker

A FastAPI + Tailwind CSS web application that compares live gadget prices, stock availability, delivery estimates, and bank-card instant discounts across **Amazon India**, **Flipkart**, **Croma**, and **Reliance Digital** using the TinyFish Web Automation API.

## What It Does
- **Progressive Parallel Search:** The frontend dispatches 4 parallel `POST /api/check-retailer` requests so each retailer card and comparison row updates live as soon as its run completes.
- **Ambiguity Detection:** Queries with fewer than 2 words or missing model/RAM/storage cues trigger a warning asking for specifics, with a **Search Anyway** option that proceeds while marking match confidence as `Low`.
- **INR Parsing & Bank-Offer Math:** Strips `₹`, `Rs.`, `INR`, spaces, and Indian commas (e.g., `₹1,14,900` → `114900`). Subtracts **only the single largest** eligible instant discount matching the user's declared bank cards (respecting `min_order_value` and `max_cap`). Cashback, no-cost EMI, and exchange offers are never subtracted and are shown separately.
- **Best Deal Recommendation & Export:** Highlights the lowest effective price among in-stock results, savings vs MRP, and trade-offs (3rd-party seller, budget overrun, or low match confidence), with **Export JSON** and **Export CSV** buttons.
- **5-Minute Session Cache:** Caches `(retailer, query, pincode)` results in memory for 5 minutes (bypassed when **Force Fresh Run** is checked). `Timeout` and `Error` responses are never cached.

## How TinyFish Is Used
- Each retailer starts from a URL-encoded direct search URL (`quote_plus(query)`).
- Runs are launched asynchronously via `POST https://agent.tinyfish.ai/v1/automation/run-async` with `browser_profile: "stealth"` and `proxy_config: {"enabled": true, "country_code": "IN"}` (automatically retrying without `proxy_config` if HTTP `400` is returned).
- The backend polls `GET https://agent.tinyfish.ai/v1/runs/{run_id}` every **5 seconds** (up to **180 seconds**), logging `run_id`, HTTP status, and run status, and exiting immediately on terminal states (`COMPLETED`/`SUCCEEDED`/`DONE`, `FAILED`/`CANCELLED`/`TIMED_OUT`, or `401`/`403`/`404`).
- Honest failure handling reports `Blocked`, `Timeout`, `Out of Stock`, or `Error` with `match_confidence = null` and `product_url = null` when no product is matched.

## Setup & Local Run
1. Install dependencies:
   ```bash
   pip install fastapi uvicorn httpx python-dotenv
   ```
2. Set your API key in `.env`:
   ```env
   TINYFISH_API_KEY=your_tinyfish_api_key_here
   ```
3. Run unit tests (0 API credits):
   ```bash
   python test_logic.py
   ```
4. Start the server:
   ```bash
   uvicorn main:app --host 127.0.0.1 --port 8000 --reload
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.
