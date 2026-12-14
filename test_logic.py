from main import (
    CheckRetailerRequest,
    _compute_best_instant_discount,
    _format_retailer_response,
    _parse_user_cards,
    parse_inr_price,
)


def test_inr_parsing() -> None:
    assert parse_inr_price("₹1,14,900") == 114900
    assert parse_inr_price("Rs. 79,900.00") == 79900
    assert parse_inr_price("INR 54,999") == 54999
    assert parse_inr_price(69900) == 69900
    assert parse_inr_price(None) is None
    assert parse_inr_price("") is None


def test_bank_card_matching_pct_cap_and_min_order() -> None:
    cards = _parse_user_cards("HDFC Credit Card, ICICI Debit Card")
    offers = [
        # Eligible: 10% of 114900 = 11490, capped at 4000
        {
            "provider": "HDFC Bank",
            "card_type": "Credit Card",
            "amount_or_pct": "10%",
            "max_cap": "₹4,000",
            "min_order_value": "₹50,000",
        },
        # Ineligible: min_order_value exceeds listed_price
        {
            "provider": "HDFC Bank",
            "card_type": "Credit Card",
            "amount_or_pct": "₹10,000",
            "max_cap": None,
            "min_order_value": "₹1,20,000",
        },
        # Ineligible: card_type mismatch (Credit vs user's ICICI Debit Card)
        {
            "provider": "ICICI Bank",
            "card_type": "Credit Card",
            "amount_or_pct": "₹6,000",
            "max_cap": None,
            "min_order_value": "₹30,000",
        },
        # Eligible: flat 2500 (smaller than HDFC 4000)
        {
            "provider": "ICICI Bank",
            "card_type": "Debit Card",
            "amount_or_pct": "₹2,500",
            "max_cap": None,
            "min_order_value": "₹20,000",
        },
    ]

    disc, applied = _compute_best_instant_discount(114900, offers, cards)
    assert disc == 4000
    assert applied is not None
    assert applied["provider"] == "HDFC Bank"
    assert applied["computed_discount"] == 4000


def test_non_empty_cards_and_cashback_emi_not_subtracted() -> None:
    raw = {
        "status": "ok",
        "listed_title": "Apple iPhone 15 (128 GB) - Black",
        "matched_variant": "iPhone 15 128GB Black",
        "listed_price": "₹69,900",
        "mrp": "₹79,900",
        "product_url": "https://www.amazon.in/dp/B0CHX1W1XY",
        "match_confidence": "High",
        "instant_discounts": [
            {
                "provider": "HDFC Bank",
                "card_type": "Credit Card",
                "amount_or_pct": "₹4,000",
                "max_cap": None,
                "min_order_value": "₹40,000",
            }
        ],
        "cashback_offers": ["5% unlimited cashback on Amazon Pay ICICI Card"],
        "no_cost_emi": ["No Cost EMI starting at ₹3,389/month"],
        "exchange_offers": ["Up to ₹25,000 off on exchange"],
    }

    # Non-matching card declared -> effective_price must equal listed_price, cashback/EMI never subtracted
    req_non_matching = CheckRetailerRequest(
        retailer="Amazon India",
        query="iPhone 15 128GB Black",
        bank_cards="Axis Credit Card",
    )
    res_non_matching = _format_retailer_response(
        retailer="Amazon India",
        raw_data=raw,
        base_status="Done",
        reason=None,
        retrieved_at="2026-12-14T00:00:00Z",
        req=req_non_matching,
        is_cached=False,
    )
    assert res_non_matching["listed_price"] == 69900
    assert res_non_matching["mrp"] == 79900
    assert res_non_matching["applied_discount_inr"] is None
    assert res_non_matching["effective_price"] == 69900
    assert len(res_non_matching["cashback_offers"]) == 1
    assert len(res_non_matching["no_cost_emi"]) == 1
    assert len(res_non_matching["exchange_offers"]) == 1

    # With HDFC Credit Card -> only instant discount subtracted (cashback/EMI/exchange untouched)
    req_hdfc = CheckRetailerRequest(
        retailer="Amazon India",
        query="iPhone 15 128GB Black",
        bank_cards="HDFC Credit Card",
    )
    res_hdfc = _format_retailer_response(
        retailer="Amazon India",
        raw_data=raw,
        base_status="Done",
        reason=None,
        retrieved_at="2026-12-14T00:00:00Z",
        req=req_hdfc,
        is_cached=False,
    )
    assert res_hdfc["applied_discount_inr"] == 4000
    assert res_hdfc["effective_price"] == 65900


def test_empty_bank_cards_evaluates_all_offers() -> None:
    raw = {
        "status": "ok",
        "listed_title": "Apple iPhone 15 (128 GB) - Black",
        "matched_variant": "iPhone 15 128GB Black",
        "listed_price": "₹69,900",
        "mrp": "₹79,900",
        "product_url": "https://www.amazon.in/dp/B0CHX1W1XY",
        "match_confidence": "High",
        "instant_discounts": [
            {
                "provider": "SBI/ICICI/AXIS Bank",
                "card_type": "Credit Card",
                "amount_or_pct": "₹5,000",
                "max_cap": None,
                "min_order_value": "₹40,000",
            },
            {
                "provider": "HDFC Bank",
                "card_type": "Debit Card",
                "amount_or_pct": "₹2,000",
                "max_cap": None,
                "min_order_value": "₹20,000",
            },
        ],
        "cashback_offers": ["5% unlimited cashback on Amazon Pay ICICI Card"],
        "no_cost_emi": ["No Cost EMI starting at ₹3,389/month"],
        "exchange_offers": ["Up to ₹25,000 off on exchange"],
    }

    for blank_cards in ["", "   "]:
        req_empty = CheckRetailerRequest(
            retailer="Amazon India",
            query="iPhone 15 128GB Black",
            bank_cards=blank_cards,
        )
        res = _format_retailer_response(
            retailer="Amazon India",
            raw_data=raw,
            base_status="Done",
            reason=None,
            retrieved_at="2026-12-14T00:00:00Z",
            req=req_empty,
            is_cached=False,
        )
        assert res["applied_discount_inr"] == 5000
        assert res["effective_price"] == 64900
        assert res["applied_offer"] is not None
        assert (
            res["applied_offer"]["label"]
            == "Best available offer (no card filter): ₹5,000 off with SBI/ICICI/AXIS Bank Credit Card"
        )
        assert len(res["instant_discounts"]) == 2
        assert len(res["cashback_offers"]) == 1
        assert len(res["no_cost_emi"]) == 1


def test_honest_failure_null_confidence_and_url() -> None:
    req = CheckRetailerRequest(retailer="Flipkart", query="iPhone 15 128GB Black")
    res = _format_retailer_response(
        retailer="Flipkart",
        raw_data={},
        base_status="Timeout",
        reason="Timed out after 180s",
        retrieved_at="2026-12-14T00:00:00Z",
        req=req,
        is_cached=False,
    )
    assert res["status"] == "Timeout"
    assert res["match_confidence"] is None
    assert res["product_url"] is None


if __name__ == "__main__":
    test_inr_parsing()
    test_bank_card_matching_pct_cap_and_min_order()
    test_non_empty_cards_and_cashback_emi_not_subtracted()
    test_empty_bank_cards_evaluates_all_offers()
    test_honest_failure_null_confidence_and_url()
    print("All unit tests passed!")
