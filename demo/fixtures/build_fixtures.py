"""
Generate the bulky, deterministic fixtures for the demo.

Run once from demo/:  python fixtures/build_fixtures.py
Outputs: tools/mcp_catalog.json, fixtures/{orders,refunds,tracking,user_profile}.json,
fixtures/screenshot.png. Hand-written fixtures (KB articles, conversations,
system prompt) are not touched.
"""

import json
import random
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "fixtures"
rng = random.Random(7)


def p(type_, desc, **extra):
    return {"type": type_, "description": desc, **extra}


def tool(name, description, properties, required):
    return {
        "name": name,
        "description": description,
        "input_schema": {"type": "object", "properties": properties, "required": required},
    }


ORDER_ID = p("string", "The order identifier, e.g. 'A1001'. Always starts with a letter followed by digits.")
CUSTOMER_ID = p("string", "Internal customer identifier from the CRM, e.g. 'u_42'.")
LIMIT = p("integer", "Maximum number of records to return. Defaults to 20, maximum 200.")
SINCE = p("string", "ISO 8601 timestamp. Only return records created at or after this time.")

# The six tools the support bot actually needs. Stage 2+ sends only these.
SUPPORT_TOOLS = [
    tool("get_order",
         "Fetch the complete order record for a single order, including line items, prices, taxes, "
         "discounts, payment details, shipping and billing addresses, fulfilment status, warehouse "
         "assignment and audit metadata. Use this whenever the customer refers to a specific order.",
         {"order_id": ORDER_ID, "include_audit": p("boolean", "Include the audit log. Defaults to true.")},
         ["order_id"]),
    tool("search_orders",
         "Search a customer's orders. Returns full order records matching the filters, newest first. "
         "Use when the customer does not give an order number or refers to 'my last order'.",
         {"customer_id": CUSTOMER_ID, "status": p("string", "Filter by status.", enum=[
             "processing", "shipped", "delivered", "cancelled", "refunded", "refund_pending"]),
          "since": SINCE, "limit": LIMIT},
         ["customer_id"]),
    tool("get_refund_status",
         "Look up the refund associated with an order: amount, method, current state, expected "
         "settlement date and the processing history from the payment provider.",
         {"order_id": ORDER_ID}, ["order_id"]),
    tool("get_shipment_tracking",
         "Get carrier tracking for an order: carrier, tracking number, promised delivery window and the "
         "full list of scan events reported by the carrier.",
         {"order_id": ORDER_ID}, ["order_id"]),
    tool("issue_refund",
         "Start a refund for an order or for specific line items. Refunds above 200 EUR or outside the "
         "30-day window are queued for human approval instead of being executed immediately.",
         {"order_id": ORDER_ID,
          "line_item_ids": p("array", "Line items to refund. Omit to refund the whole order.", items={"type": "string"}),
          "reason": p("string", "Reason code.", enum=["damaged", "not_received", "wrong_item", "changed_mind", "other"]),
          "note": p("string", "Free-text note shown to the approver.")},
         ["order_id", "reason"]),
    tool("create_ticket",
         "Create a ticket in the support queue for a human agent to follow up. Use whenever the issue "
         "needs an action you cannot take yourself.",
         {"customer_id": CUSTOMER_ID, "order_id": ORDER_ID,
          "category": p("string", "Ticket category.", enum=[
              "refund_status", "shipping_delay", "damaged_item", "cancellation", "billing",
              "account", "product_question", "other"]),
          "priority": p("string", "Ticket priority.", enum=["low", "normal", "high"]),
          "summary": p("string", "One or two sentences describing what the customer needs.")},
         ["customer_id", "category", "summary"]),
]

# Everything else the company's MCP gateway exposes. The bot never needs these.
OTHER_SPEC = [
    ("crm_get_contact", "Fetch a CRM contact with all custom fields, consent flags, segments and activity history.", ["contact_id"]),
    ("crm_update_contact", "Update one or more fields on a CRM contact. Changes are written to the audit log.", ["contact_id", "fields"]),
    ("crm_list_segments", "List marketing and lifecycle segments a contact belongs to, with entry dates and rules.", ["contact_id"]),
    ("crm_merge_contacts", "Merge two duplicate CRM contacts. The secondary contact is archived after the merge.", ["primary_id", "secondary_id"]),
    ("crm_add_note", "Attach a timestamped note to a CRM contact, visible to sales and support.", ["contact_id", "text"]),
    ("inventory_get_sku", "Get stock levels for a SKU across all warehouses, including reserved and in-transit units.", ["sku"]),
    ("inventory_reserve", "Reserve units of a SKU in a given warehouse for an order. Fails if stock is insufficient.", ["sku", "warehouse_id", "quantity"]),
    ("inventory_transfer", "Create a stock transfer between two warehouses.", ["sku", "from_warehouse", "to_warehouse", "quantity"]),
    ("inventory_forecast", "Return a 12-week demand forecast for a SKU with confidence intervals.", ["sku"]),
    ("shipping_create_label", "Buy and generate a shipping label with the cheapest eligible carrier.", ["order_id", "parcel"]),
    ("shipping_void_label", "Void an unused shipping label and request a carrier refund.", ["label_id"]),
    ("shipping_rate_quote", "Get rate quotes from all configured carriers for a parcel and destination.", ["parcel", "destination"]),
    ("marketing_send_campaign", "Schedule an email campaign to a segment. Requires an approved template.", ["campaign_id", "segment_id", "send_at"]),
    ("marketing_create_coupon", "Create a coupon code with usage limits, expiry and eligible products.", ["code", "discount", "expires_at"]),
    ("marketing_get_campaign_stats", "Opens, clicks, conversions and revenue attributed to a campaign.", ["campaign_id"]),
    ("analytics_run_query", "Run a read-only SQL query against the analytics warehouse. Results are capped at 10,000 rows.", ["sql"]),
    ("analytics_get_dashboard", "Fetch the tiles and current values of a saved BI dashboard.", ["dashboard_id"]),
    ("analytics_export_csv", "Export a saved report as CSV to cloud storage and return a signed URL.", ["report_id"]),
    ("hr_get_employee", "Fetch an employee record: role, manager, location, start date and leave balance.", ["employee_id"]),
    ("hr_request_leave", "Submit a leave request on behalf of an employee for manager approval.", ["employee_id", "start", "end", "type"]),
    ("hr_list_open_roles", "List open job requisitions with hiring manager and stage counts.", []),
    ("devops_get_incident", "Get an incident from the on-call system with timeline and responders.", ["incident_id"]),
    ("devops_restart_service", "Restart a service deployment in a given environment. Requires on-call role.", ["service", "environment"]),
    ("devops_get_logs", "Fetch recent log lines for a service, filtered by level and time range.", ["service", "since", "level"]),
    ("calendar_create_event", "Create a calendar event and send invitations to attendees.", ["title", "start", "end", "attendees"]),
    ("slack_post_message", "Post a message to a Slack channel as the support bot.", ["channel", "text"]),
]


def other_tool(name, desc, req):
    props = {r: p("string", f"The {r.replace('_', ' ')}. See the {name.split('_')[0].upper()} API reference for accepted formats.")
             for r in req}
    props["dry_run"] = p("boolean", "Validate the request without applying any change. Defaults to false.")
    props["request_id"] = p("string", "Optional idempotency key. Requests with the same key within 24 hours are deduplicated.")
    return tool(name, desc + " Part of the internal MCP gateway; calls are logged and rate-limited per team.", props, req)


def order(oid, status, days_ago, items, extra=None):
    lines = []
    for i, (sku, name, qty, price) in enumerate(items, 1):
        lines.append({
            "line_item_id": f"{oid}-L{i}", "sku": sku, "name": name, "quantity": qty,
            "unit_price_eur": price, "tax_rate": 0.19, "tax_eur": round(qty * price * 0.19, 2),
            "discount_eur": 0.0, "weight_g": rng.randint(200, 4000), "warehouse_id": "WH-BER-2",
            "hs_code": f"{rng.randint(8400, 9500)}.{rng.randint(10, 99)}", "gift_wrap": False,
            "fulfilment_status": "fulfilled" if status != "processing" else "unfulfilled",
        })
    subtotal = round(sum(l["quantity"] * l["unit_price_eur"] for l in lines), 2)
    o = {
        "order_id": oid, "customer_id": "u_42", "status": status, "channel": "web", "currency": "EUR",
        "created_at": f"2026-12-{17 - days_ago:02d}T09:{rng.randint(10, 59)}:00Z",
        "updated_at": f"2026-12-{min(17, 17 - days_ago + 2):02d}T14:{rng.randint(10, 59)}:00Z",
        "line_items": lines, "subtotal_eur": subtotal, "shipping_eur": 4.99,
        "tax_eur": round(subtotal * 0.19, 2), "total_eur": round(subtotal * 1.19 + 4.99, 2),
        "payment": {"method": "card", "brand": "visa", "last4": "4242", "captured": True,
                    "psp": "stripe", "psp_charge_id": f"ch_{rng.getrandbits(64):016x}", "risk_score": rng.randint(1, 30),
                    "three_ds": "authenticated"},
        "shipping_address": {"name": "Mara Klein", "line1": "Lindenstrasse 12", "line2": "3. OG",
                             "city": "Berlin", "postcode": "10969", "country": "DE", "phone": "+49 30 1234567"},
        "billing_address": {"name": "Mara Klein", "line1": "Lindenstrasse 12", "line2": "3. OG",
                            "city": "Berlin", "postcode": "10969", "country": "DE"},
        "shipping_method": "standard", "carrier": "DHL", "promised_delivery": None,
        "coupon_codes": [], "loyalty_points_earned": int(subtotal), "notes": None,
        "fraud_review": {"status": "passed", "rules_triggered": [], "reviewed_by": "auto"},
        "audit": [
            {"at": "created", "by": "checkout-service", "event": "order.created"},
            {"at": "+2m", "by": "payment-service", "event": "payment.captured"},
            {"at": "+15m", "by": "wms", "event": "order.allocated", "warehouse": "WH-BER-2"},
            {"at": "+1d", "by": "wms", "event": "order.packed", "packer_id": "P-118"},
        ],
        "metadata": {"utm_source": "newsletter", "ab_bucket": "checkout_v3", "app_version": "web-5.14.2",
                     "ip_country": "DE", "device": "desktop", "session_id": f"s_{rng.getrandbits(48):012x}"},
    }
    o.update(extra or {})
    return o


def main():
    catalog = SUPPORT_TOOLS + [other_tool(*spec) for spec in OTHER_SPEC]
    (ROOT / "tools").mkdir(exist_ok=True)
    (ROOT / "tools" / "mcp_catalog.json").write_text(json.dumps(catalog, indent=2))

    orders = {
        "A1001": order("A1001", "refund_pending", 12,
                       [("KB-77", "Mechanical keyboard, brown switches", 1, 129.0)],
                       {"return": {"rma": "RMA-5521", "received_at": "2026-12-11", "condition": "as_new"}}),
        "A1002": order("A1002", "shipped", 6,
                       [("HD-12", "Wireless headphones", 1, 89.0), ("CB-03", "USB-C cable 2m", 2, 9.5)],
                       {"promised_delivery": "2026-12-14/2026-12-16"}),
        "A1003": order("A1003", "delivered", 4,
                       [("MN-27", "27-inch monitor", 1, 249.0)]),
        "A1004": order("A1004", "processing", 1,
                       [("DL-01", "Desk lamp", 1, 39.0), ("MP-02", "Mouse pad XL", 1, 19.0)]),
    }
    (FIX / "orders.json").write_text(json.dumps(orders, indent=2))

    refunds = {
        "A1001": {"refund_id": "R-88213", "order_id": "A1001", "amount_eur": 158.5, "method": "original_card",
                  "state": "processing", "initiated_at": "2026-12-11T16:02:00Z", "expected_settlement": "2026-12-18",
                  "psp": "stripe", "psp_refund_id": "re_3Pq9xL2", "approver": "auto",
                  "history": [{"at": "2026-12-11T16:02:00Z", "state": "created"},
                              {"at": "2026-12-11T16:05:00Z", "state": "submitted_to_psp"},
                              {"at": "2026-12-12T08:00:00Z", "state": "processing", "note": "bank batch"}]},
    }
    (FIX / "refunds.json").write_text(json.dumps(refunds, indent=2))

    def events(n, last):
        hubs = ["Berlin-Schoenefeld", "Leipzig Hub", "Hannover Hub", "Berlin Hub", "Berlin-Kreuzberg Depot"]
        ev = [{"at": f"2026-12-{11 + i // 2:02d}T{6 + 3 * (i % 4):02d}:15:00Z", "location": hubs[i % len(hubs)],
               "code": "TRANSIT", "description": "Shipment in transit", "scanner_id": f"SC-{rng.randint(1000, 9999)}"}
              for i in range(n)]
        ev.append(last)
        return ev

    tracking = {
        "A1002": {"order_id": "A1002", "carrier": "DHL", "tracking_number": "JJD0001234567890",
                  "promised_delivery": "2026-12-14/2026-12-16", "status": "delayed",
                  "events": events(9, {"at": "2026-12-16T07:40:00Z", "location": "Berlin Hub", "code": "DELAY",
                                       "description": "Delay due to high volume. New estimate: 2026-12-19"})},
        "A1003": {"order_id": "A1003", "carrier": "DHL", "tracking_number": "JJD0009876543210",
                  "promised_delivery": "2026-12-15/2026-12-16", "status": "delivered",
                  "events": events(6, {"at": "2026-12-15T11:02:00Z", "location": "Berlin-Kreuzberg", "code": "DELIVERED",
                                       "description": "Delivered to recipient"})},
    }
    (FIX / "tracking.json").write_text(json.dumps(tracking, indent=2))

    profile = {
        "customer_id": "u_42", "name": "Mara Klein", "email": "mara.klein@example.com", "phone": "+49 30 1234567",
        "preferred_language": "en", "tier": "gold", "member_since": "2021-03-14", "lifetime_value_eur": 2841.70,
        "orders_count": 37, "returns_count": 3, "open_tickets": 1, "nps_last": 8, "churn_risk": 0.12,
        "marketing_consent": {"email": True, "sms": False, "push": True, "updated_at": "2025-06-02"},
        "segments": ["gold_members", "electronics_buyers", "newsletter_engaged", "berlin_metro", "q4_gift_shoppers"],
        "addresses": [{"type": "home", "city": "Berlin", "postcode": "10969", "country": "DE"}],
        "payment_methods": [{"brand": "visa", "last4": "4242", "default": True}, {"brand": "paypal", "default": False}],
        "recent_tickets": [
            {"id": "T-7710", "category": "shipping_delay", "status": "closed", "opened": "2026-09-02",
             "summary": "Parcel stuck in Leipzig for 4 days; resolved after carrier claim."},
            {"id": "T-8102", "category": "refund_status", "status": "open", "opened": "2026-12-12",
             "summary": "Customer asked when the refund for the returned keyboard (A1001) arrives."},
        ],
        "recent_views": ["MN-32 32-inch monitor", "KB-80 low-profile keyboard", "HD-15 noise cancelling headphones"],
        "flags": {"vip": False, "chargeback_history": False, "fraud_watch": False, "do_not_contact": False},
    }
    (FIX / "user_profile.json").write_text(json.dumps(profile, indent=2))

    # A 1000x800 "photo of the damaged monitor": billed by pixels, whatever it shows.
    w, h = 1000, 800
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            crack = abs((x - 500) - (y - 400) * 0.6) < 3 or abs((x - 300) + (y - 250) * 1.4) < 2
            v = 30 if crack else 200 - (x + y) // 20
            raw += bytes((v, v, min(255, v + 20)))
    png = b"\x89PNG\r\n\x1a\n"
    for tag, data in [(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)),
                      (b"IDAT", zlib.compress(bytes(raw), 9)), (b"IEND", b"")]:
        png += struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    (FIX / "screenshot.png").write_bytes(png)

    print(f"catalog: {len(catalog)} tools, orders: {len(orders)}, screenshot: {w}x{h}")


if __name__ == "__main__":
    main()
