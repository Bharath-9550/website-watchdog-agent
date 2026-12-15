"""Mini Yuga store journeys.

The live Mini Yuga complete store is a Muse web artifact with a server
layer. It is not shared and has no public URL, so a browser cannot open
it. These journeys therefore run against the local store fixture in
fixtures/store.html, which mirrors the store flow: products, product
detail, add to bag, pay on delivery checkout, order confirmation, and a
newsletter form. The blocker is recorded in the README: the journey
engine and the store flow are proven, the live store itself is not
reachable by Playwright until it is hosted at a public URL.
"""

MINI_YUGA_FIXTURE_URL = "http://127.0.0.1:8791/store.html"
MINI_YUGA_REF = "local fixture, live store has no public URL yet"

STORE_HOME_JOURNEY = {
    "name": "Mini Yuga (fixture): home loads with products",
    "test_account_ref": MINI_YUGA_REF,
    "steps": [
        {"action": "assert_text", "text": "Mini Yuga", "name": "store_name_visible"},
        {"action": "assert_text", "text": "Shiva Trail Hoodie Set", "name": "products_visible"},
    ],
    "config": {},
}

STORE_BAG_STEPS = [
    {"action": "click_text", "text": "Shiva Trail Hoodie Set", "name": "open_product"},
    {"action": "wait_visible", "selector": "#productDetail", "timeout": 10,
     "name": "detail_open"},
    {"action": "click_text", "text": "Add to bag", "name": "add_to_bag"},
    {"action": "assert_text", "text": "Bag (1)", "name": "bag_count_one"},
]

STORE_BAG_JOURNEY = {
    "name": "Mini Yuga (fixture): product opens, add to bag",
    "test_account_ref": MINI_YUGA_REF,
    "steps": STORE_BAG_STEPS,
    "config": {},
}

STORE_CHECKOUT_JOURNEY = {
    "name": "Mini Yuga (fixture): pay on delivery checkout",
    "test_account_ref": MINI_YUGA_REF,
    "steps": STORE_BAG_STEPS + [
        {"action": "click_text", "text": "Checkout", "name": "open_checkout"},
        {"action": "assert_text", "text": "Pay on delivery", "name": "pay_on_delivery_offered"},
        {"action": "fill", "selector": "#coName", "value": "Watchdog Test",
         "name": "checkout_name"},
        {"action": "fill", "selector": "#coAddress", "value": "1 Test Street, Test Town",
         "name": "checkout_address"},
        {"action": "click_text", "text": "Place order", "name": "place_order"},
        {"action": "assert_text", "text": "Order placed", "name": "order_confirmed"},
    ],
    "config": {"stop_on_real_payment": True},
}

STORE_FORM_JOURNEY = {
    "name": "Mini Yuga (fixture): newsletter form",
    "test_account_ref": MINI_YUGA_REF,
    "steps": [
        {"action": "fill", "selector": "#nlEmail", "value": "watchdog.test@example.com",
         "name": "newsletter_email"},
        {"action": "click_text", "text": "Subscribe", "name": "newsletter_submit"},
        {"action": "assert_text", "text": "Thanks for subscribing", "name": "form_confirmed"},
    ],
    "config": {},
}

ALL_MINI_YUGA_JOURNEYS = [STORE_HOME_JOURNEY, STORE_BAG_JOURNEY,
                          STORE_CHECKOUT_JOURNEY, STORE_FORM_JOURNEY]
