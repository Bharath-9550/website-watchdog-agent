"""Sevayu journeys, worked out from the live patient app on Dec 11, 2026.

The public demo is keyless and uses fictional data only. The sign in
sequence, confirmed live: dismiss the intro (Skip button), enter a
fictional mobile number, tap Send code, read the demo code the page
itself shows on screen, type it into the six code boxes, tap Verify,
then, for a first time number only, add a name and skip the optional
profile, tap Enter the app, pick a hospital in the hub, and land on the
app Home. Later sign ins with the same fictional number skip the name
and profile screens, so those steps are conditional.

The booking sequence, confirmed live: open the Chat and book tab, send
one message asking for Dr. Gupta, and the assistant books it and replies
with a token. One wrinkle, also confirmed live: the default slot
(tomorrow, 10:00 AM) has capacity 1, so once any demo patient holds it,
the assistant refuses and offers alternative times in its reply. (The
tappable time chips it shows only send the bare time as a message,
which the assistant does not parse, confirmed live.) The journey
therefore checks for a token, and if none arrives, reads the first
offered alternative time out of the reply text and answers with a full
booking sentence using that time, then checks for the token again. The booking then appears in My visits, and on the clinic
dashboard under Appointments, All, with the patient name and token.

No credentials are stored here. The phone number and name are fictional
test data for the public demo, not a real person.
"""

SEVAYU_URL = "https://bharath-9550.github.io/hospital-ai-demo/patient-app-login.html"
SEVAYU_DASHBOARD_URL = "https://bharath-9550.github.io/hospital-ai-demo/dashboard-v2/index.html"
SEVAYU_BACKEND_HEALTH = "https://backend-rbvn.onrender.com/health"

TEST_PHONE = "9000000011"
TEST_NAME = "Watchdog Test Patient"
BOOKING_NAME = "Watchdog Booking Patient"


def _rotating_booking_phone():
    """A fresh fictional booking patient per day.

    A patient with a visit already in progress cannot book again, the
    assistant rightly refuses, so reusing one booking patient makes
    every run after the first fail. Deriving the fictional number from
    the date gives each daily run a clean patient, with no state to
    store. Format: 9000 followed by MMDDYY, always 10 digits.
    """
    from datetime import datetime
    return "9000" + datetime.now().strftime("%m%d%y")


BOOKING_PHONE = _rotating_booking_phone()
TEST_ACCOUNT_REF = "public keyless demo, fictional patient only"

SEVAYU_GENERIC_JOURNEY = {
    "name": "Sevayu patient app: load and sign in screen",
    "test_account_ref": TEST_ACCOUNT_REF,
    "steps": [
        {"action": "assert_text", "text": "Sevayu", "name": "sign_in_screen_shows_sevayu"},
        {"action": "assert_visible", "selector": "#paPhone", "name": "sign_in_phone_field_visible"},
    ],
    "config": {},
}

def _sign_in_steps(phone, name):
    """The full demo sign in sequence for one fictional patient.

    The landing assertion uses the app tab bar, not any one Home
    section, because Home content changes with the patient visit
    state: a patient with a visit in progress does not see the
    "Book through chat" panel.
    """
    return [
        {"action": "click_if_visible", "selector": "#pinSkip", "name": "dismiss_intro"},
        {"action": "fill", "selector": "#paPhone", "value": phone, "name": "enter_phone"},
        {"action": "click", "selector": "#paSend", "name": "send_code"},
        {"action": "wait_visible", "selector": "#paDemoCode", "timeout": 45,
         "name": "demo_code_shown"},
        {"action": "capture", "selector": "#paDemoCode", "pattern": r"\b(\d{6})\b",
         "var": "demo_code", "name": "read_demo_code"},
        {"action": "fill_boxes", "selector": "#paBoxes input", "var": "demo_code",
         "name": "enter_code"},
        {"action": "click", "selector": "#paVerify", "name": "verify_code"},
        {"action": "wait", "ms": 6000, "name": "wait_for_verify"},
        {"action": "if_visible", "selector": "#paName", "name": "first_time_name", "steps": [
            {"action": "fill", "selector": "#paName", "value": name, "name": "enter_name"},
            {"action": "click", "selector": "#paNameBtn", "name": "create_account"},
            {"action": "wait", "ms": 3000, "name": "wait_name_saved"},
        ]},
        {"action": "if_visible", "selector": "#paProfSkip", "name": "optional_profile",
         "steps": [
             {"action": "click", "selector": "#paProfSkip", "name": "skip_profile"},
             {"action": "wait", "ms": 1500, "name": "wait_profile"},
         ]},
        {"action": "if_visible", "selector": "#paEnter", "name": "done_screen", "steps": [
            {"action": "click", "selector": "#paEnter", "name": "enter_app"},
            {"action": "wait", "ms": 3500, "name": "wait_gate_close"},
        ]},
        {"action": "wait_visible", "selector": "#paHubList [data-hid]", "timeout": 30,
         "name": "hub_loaded"},
        {"action": "click_first", "selector": "#paHubList [data-hid]",
         "name": "choose_hospital"},
        {"action": "wait", "ms": 4000, "name": "wait_home"},
        {"action": "assert_visible", "selector": ".tabbar button[data-view='chat']",
         "name": "landed_in_app"},
        {"action": "assert_text", "text": "Talk to book", "name": "home_voice_card"},
    ]


SIGN_IN_STEPS = _sign_in_steps(TEST_PHONE, TEST_NAME)

SEVAYU_SIGNIN_JOURNEY = {
    "name": "Sevayu patient app: full demo sign in",
    "test_account_ref": TEST_ACCOUNT_REF,
    "steps": SIGN_IN_STEPS,
    "config": {"stop_on_external_code": True},
}

BOOKING_STEPS = _sign_in_steps(BOOKING_PHONE, BOOKING_NAME) + [
    {"action": "click", "selector": ".tabbar button[data-view='chat']", "name": "open_chat"},
    {"action": "wait_visible", "selector": "#chatInput", "timeout": 20, "name": "chat_ready"},
    {"action": "fill", "selector": "#chatInput",
     "value": "I need an appointment with Dr. Gupta for a fever", "name": "chat_message"},
    {"action": "click", "selector": "#sendBtn", "name": "chat_send"},
    {"action": "assert_regex", "pattern": r"token is (T-\d+)", "var": "token",
     "timeout": 60, "no_retry": True, "optional": True, "name": "first_reply_token"},
    {"action": "capture_body",
     "pattern": r"nearest open times are:.*?at (\d{1,2}:\d{2}\s?[AP]M)",
     "var": "offered_time", "optional": True, "no_retry": True,
     "name": "read_offered_alternative_time"},
    {"action": "fill_template", "selector": "#chatInput",
     "template": "Book Dr. Gupta tomorrow at {offered_time} for a fever",
     "optional": True, "name": "reply_with_offered_time"},
    {"action": "click", "selector": "#sendBtn", "optional": True,
     "name": "send_alternative_time"},
    {"action": "assert_regex", "pattern": r"token is (T-\d+)", "var": "token",
     "timeout": 90, "no_retry": True, "name": "booking_confirmed_with_token"},
    {"action": "click", "selector": ".tabbar button[data-view='visits']", "name": "open_visits"},
    {"action": "wait", "ms": 3000, "name": "wait_visits"},
    {"action": "assert_regex", "pattern": r"(T-\d+)", "timeout": 30, "no_retry": True,
     "name": "booking_visible_in_my_visits"},
]

SEVAYU_BOOKING_JOURNEY = {
    "name": "Sevayu patient app: chat booking",
    "test_account_ref": TEST_ACCOUNT_REF,
    "steps": BOOKING_STEPS,
    "config": {"stop_on_external_code": True},
}

SEVAYU_DASHBOARD_JOURNEY = {
    "name": "Sevayu clinic dashboard: load, sections, booking cross check",
    "test_account_ref": "public demo surface, no staff sign in",
    "steps": [
        {"action": "wait_visible", "selector": "text=Appointments", "timeout": 45,
         "name": "dashboard_nav_loaded"},
        {"action": "assert_text", "text": "Patients", "name": "patients_section_present"},
        {"action": "click_text", "text": "Appointments", "name": "open_appointments"},
        {"action": "wait", "ms": 4000, "name": "wait_appointments"},
        {"action": "click_text", "text": "All", "name": "show_all_appointments"},
        {"action": "wait", "ms": 4000, "name": "wait_all"},
        {"action": "assert_regex", "pattern": r"Token (T-\d+)", "timeout": 30,
         "name": "appointment_rows_visible"},
        {"action": "assert_text", "text": BOOKING_NAME, "name": "watchdog_booking_on_dashboard",
         "optional": True},
    ],
    "config": {"ignore_console_patterns": ["WebGL", "THREE"]},
}

ALL_SEVAYU_JOURNEYS = [SEVAYU_GENERIC_JOURNEY, SEVAYU_SIGNIN_JOURNEY, SEVAYU_BOOKING_JOURNEY]
