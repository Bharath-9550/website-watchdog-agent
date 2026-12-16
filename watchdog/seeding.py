"""Seed the known sites and journeys into a store. Idempotent by name."""
from .journeys_miniyuga import ALL_MINI_YUGA_JOURNEYS, MINI_YUGA_FIXTURE_URL
from .journeys_sevayu import (ALL_SEVAYU_JOURNEYS, SEVAYU_DASHBOARD_JOURNEY,
                              SEVAYU_DASHBOARD_URL, SEVAYU_URL)


def _ensure_journey(store, site_id, journey):
    """Add the journey if missing, and refresh its steps if present.

    Refreshing matters: journey definitions improve over time (and the
    Sevayu booking journey derives a fresh fictional patient from the
    date), so seeding acts as a sync, not just a first time insert.
    """
    import json
    payload = {"steps": journey["steps"], "config": journey.get("config") or {}}
    existing = [j for j in store.list_journeys(site_id) if j["name"] == journey["name"]]
    if existing:
        current = {"steps": existing[0]["steps"], "config": existing[0].get("config") or {}}
        if current != payload:
            store.update_journey_steps(existing[0]["id"], payload)
        return existing[0]["id"], False
    journey_id = store.add_journey(site_id, journey["name"], payload,
                                   journey.get("test_account_ref", ""))
    return journey_id, True


def _ensure_site(store, name, url, note, journeys, user_id=None):
    site = store.find_site_by_url(url)
    created = False
    if site:
        site_id = site["id"]
        if user_id is not None and not site.get("user_id"):
            store.assign_site_owner(site_id, user_id)
    else:
        site_id = store.add_site(name, url, note, user_id=user_id)
        created = True
    added = 0
    for journey in journeys:
        _jid, was_added = _ensure_journey(store, site_id, journey)
        added += 1 if was_added else 0
    return site_id, created, added


def seed_sevayu(store, user_id=None):
    return _ensure_site(store, "Sevayu patient app", SEVAYU_URL,
                        "Public keyless demo, fictional patients only",
                        ALL_SEVAYU_JOURNEYS, user_id=user_id)


def seed_all(store, user_id=None):
    """Seed every version 1 site. Returns a list of summary lines.

    With user_id, the seeded sites belong to that user (the bootstrap
    owner). Existing unowned sites are claimed, not duplicated."""
    lines = []
    site_id, created, added = seed_sevayu(store, user_id=user_id)
    lines.append(f"Sevayu patient app: site {site_id} "
                 f"({'added' if created else 'already present'}), {added} journey(s) added")
    site_id, created, added = _ensure_site(
        store, "Sevayu clinic dashboard", SEVAYU_DASHBOARD_URL,
        "Public demo surface, no staff sign in", [SEVAYU_DASHBOARD_JOURNEY],
        user_id=user_id)
    lines.append(f"Sevayu clinic dashboard: site {site_id} "
                 f"({'added' if created else 'already present'}), {added} journey(s) added")
    site_id, created, added = _ensure_site(
        store, "Mini Yuga store (fixture)", MINI_YUGA_FIXTURE_URL,
        "Local fixture: the live store is a Muse web artifact with no public URL",
        ALL_MINI_YUGA_JOURNEYS, user_id=user_id)
    lines.append(f"Mini Yuga fixture: site {site_id} "
                 f"({'added' if created else 'already present'}), {added} journey(s) added")
    return lines
