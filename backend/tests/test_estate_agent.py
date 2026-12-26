import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test.db")
os.environ["SEED_DEMO"] = "true"
os.environ.pop("GEMINI_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("APISH_KEY", None)
os.environ.pop("ZAMEEN_API_KEY", None)

from fastapi.testclient import TestClient  # noqa: E402
import app as app_module  # noqa: E402
from app import app  # noqa: E402

client = TestClient(app)


def register(email="dealer@example.com"):
    r = client.post("/api/auth/register", json={
        "email": email, "password": "secret123", "agency_name": "Test Agency"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_listing(headers, **over):
    body = {"title": "10 Marla House", "type": "house", "price": 40000000,
            "area": "DHA Phase 6", "rooms": 5, "baths": 5, "size": "10 Marla",
            "status": "available"}
    body.update(over)
    r = client.post("/api/listings", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def make_client(headers, **over):
    body = {"name": "Ahmed", "contact": "0300-111", "budget_min": 35000000,
            "budget_max": 45000000, "preferred_area": "DHA Phase 6", "rooms": 5,
            "type": "house", "stage": "new"}
    body.update(over)
    r = client.post("/api/clients", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_health_and_demo_seed():
    assert client.get("/health").json()["status"] == "ok"
    demo = client.get("/api/public/demo").json()
    assert demo["agency_name"] == "DEMO Skyline Properties"
    assert len(demo["listings"]) >= 6
    r = client.post("/api/auth/login", json={
        "email": "demo@estateagent.example", "password": "Demo1234!"})
    assert r.status_code == 200


def test_auth_required_and_bad_login():
    assert client.get("/api/listings").status_code == 401
    r = client.post("/api/auth/login", json={
        "email": "demo@estateagent.example", "password": "wrong-pass"})
    assert r.status_code == 401


def test_listing_crud_and_filters():
    h = register("crud@example.com")
    make_listing(h)
    make_listing(h, title="Small Flat", type="flat", price=12000000,
                 area="Johar Town", rooms=2)
    assert len(client.get("/api/listings", headers=h).json()) == 2
    flats = client.get("/api/listings?type=flat", headers=h).json()
    assert len(flats) == 1 and flats[0]["title"] == "Small Flat"
    cheap = client.get("/api/listings?max_price=20000000", headers=h).json()
    assert len(cheap) == 1
    big = client.get("/api/listings?min_rooms=4", headers=h).json()
    assert len(big) == 1
    listing_id = flats[0]["id"]
    upd = dict(flats[0], status="sold", title="Small Flat Sold")
    upd.pop("id"); upd.pop("created_at")
    r = client.put(f"/api/listings/{listing_id}", json=upd, headers=h)
    assert r.json()["status"] == "sold"
    assert client.delete(f"/api/listings/{listing_id}", headers=h).status_code == 200


def test_tenant_isolation():
    h1 = register("owner1@example.com")
    h2 = register("owner2@example.com")
    listing = make_listing(h1)
    cust = make_client(h1)
    assert client.get("/api/listings", headers=h2).json() == []
    assert client.get(f"/api/listings/{listing['id']}", headers=h2).status_code == 404
    assert client.get(f"/api/clients/{cust['id']}/matches",
                      headers=h2).status_code == 404


def test_matching_ranking_and_reasons():
    h = register("match@example.com")
    good = make_listing(h)
    make_listing(h, title="Far Plot", type="plot", price=90000000,
                 area="Bahria Town", rooms=0)
    cust = make_client(h)
    matches = client.get(f"/api/clients/{cust['id']}/matches", headers=h).json()
    assert matches[0]["listing"]["id"] == good["id"]
    assert matches[0]["match_score"] == 100
    assert any("budget" in r for r in matches[0]["reasons"])
    reverse = client.get(f"/api/listings/{good['id']}/matching-clients",
                         headers=h).json()
    assert reverse[0]["client"]["id"] == cust["id"]


def test_lead_score_explainable():
    h = register("score@example.com")
    for i in range(3):
        make_listing(h, title=f"House {i}")
    cust = make_client(h, stage="negotiation")
    assert cust["lead_score"] >= 60
    assert cust["lead_score_reasons"]


def test_description_fallback_and_message():
    h = register("desc@example.com")
    listing = make_listing(h)
    r = client.post(f"/api/listings/{listing['id']}/generate-description",
                    headers=h).json()
    assert r["mode"] == "template"
    assert "DHA Phase 6" in r["description"]
    cust = make_client(h)
    en = client.get(f"/api/clients/{cust['id']}/message?lang=en", headers=h).json()
    assert "10 Marla House" in en["message"]
    assert "not live" in en["note"]
    ur = client.get(f"/api/clients/{cust['id']}/message?lang=ur", headers=h).json()
    assert "Assalam o Alaikum" in ur["message"]


def test_viewing_flow_and_analytics():
    h = register("view@example.com")
    listing = make_listing(h)
    cust = make_client(h, stage="viewing")
    r = client.post("/api/viewings", json={
        "client_id": cust["id"], "listing_id": listing["id"],
        "scheduled_at": "2026-12-28T11:00:00", "status": "scheduled"}, headers=h)
    assert r.status_code == 200, r.text
    viewing = r.json()
    assert viewing["client_name"] == "Ahmed"
    upd = {"client_id": cust["id"], "listing_id": listing["id"],
           "scheduled_at": "2026-12-28T11:00:00", "status": "completed",
           "notes": "Liked it"}
    r = client.put(f"/api/viewings/{viewing['id']}", json=upd, headers=h)
    assert r.json()["status"] == "completed"
    stats = client.get("/api/analytics", headers=h).json()
    assert stats["total_listings"] == 1
    assert stats["leads_by_stage"]["viewing"] == 1
    assert stats["pipeline_value"] == 45000000
    assert stats["top_areas"][0][0] == "DHA Phase 6"


# ---------------- Zameen import (API.SH, monkeypatched) ----------------
ZAMEEN_PHONE = "0300-9999999"  # fake; must never be stored/returned


def zameen_payload(price1=42500000):
    return {
        "total": 137, "page": 1, "count": 2, "next_page": None,
        "credits_used": 2,
        "results": [
            {"id": "z-1001", "url": "https://www.zameen.com/property/z-1001",
             "title": "10 Marla House DHA Phase 6", "purpose": "for-sale",
             "type": "Houses", "price": price1, "bedrooms": 5, "bathrooms": 5,
             "area_m2": 252.929, "city": "Lahore", "area": "DHA Phase 6",
             "summary": "Brand new house near park.", "verified": True,
             "cover_photo": "https://example.com/house.jpg",
             "agency": {"name": "Some Agency", "url": "https://example.com"},
             "agent_name": "Some Agent", "phone": ZAMEEN_PHONE},
            {"id": "z-1002", "url": "https://www.zameen.com/property/z-1002",
             "title": "1 Kanal Plot DHA Bahawalpur", "purpose": "for-sale",
             "type": "Residential Plots", "price": 18000000, "bedrooms": 0,
             "bathrooms": 0, "area_m2": 505.858, "city": "Bahawalpur",
             "area": "DHA Bahawalpur", "summary": "", "verified": False,
             "cover_photo": "", "agency": {"name": "Other Agency"},
             "agent_name": "Other Agent", "phone": ZAMEEN_PHONE},
        ],
    }


def test_zameen_status_and_missing_key(monkeypatch):
    monkeypatch.delenv("APISH_KEY", raising=False)
    monkeypatch.delenv("ZAMEEN_API_KEY", raising=False)
    assert client.get("/api/integrations/zameen/status").status_code == 401
    h = register("zameen-nokey@example.com")
    s = client.get("/api/integrations/zameen/status", headers=h)
    assert s.status_code == 200 and s.json()["configured"] is False
    r = client.post("/api/integrations/zameen/import",
                    json={"location": "lahore"}, headers=h)
    assert r.status_code == 400
    assert "APISH_KEY" in r.json()["detail"]
    assert "api.sh" in r.json()["detail"]


def test_zameen_import_mapping_dedupe_and_no_phone(monkeypatch):
    monkeypatch.setenv("APISH_KEY", "test-key-not-real")
    h = register("zameen-import@example.com")
    s = client.get("/api/integrations/zameen/status", headers=h).json()
    assert s["configured"] is True
    assert "test-key-not-real" not in str(s)

    calls = []
    def fake_fetch(params, api_key):
        calls.append((params, api_key))
        return zameen_payload()
    monkeypatch.setattr(app_module, "fetch_zameen_search", fake_fetch)

    r = client.post("/api/integrations/zameen/import",
                    json={"location": "lahore", "purpose": "sale", "limit": 20},
                    headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["imported"] == 2 and body["updated"] == 0
    assert body["skipped"] == 0 and body["total_available"] == 137
    assert body["credits_used"] == 2
    assert calls[0][0]["location"] == "lahore"
    assert calls[0][1] == "test-key-not-real"

    rows = client.get("/api/listings", headers=h).json()
    assert len(rows) == 2
    assert ZAMEEN_PHONE not in str(rows)
    house = [x for x in rows if x["external_id"] == "z-1001"][0]
    assert house["type"] == "house" and house["city"] == "Lahore"
    assert house["area"] == "DHA Phase 6" and house["size"] == "10 Marla"
    assert house["source"] == "zameen"
    assert house["source_url"] == "https://www.zameen.com/property/z-1001"
    assert house["photo_url"] == "https://example.com/house.jpg"
    assert house["status"] == "available"
    plot = [x for x in rows if x["external_id"] == "z-1002"][0]
    assert plot["type"] == "plot" and plot["size"] == "1 Kanal"
    assert plot["city"] == "Bahawalpur" and plot["description"]

    # Re-import same external IDs with a changed price: update, no duplicates.
    monkeypatch.setattr(app_module, "fetch_zameen_search",
                        lambda params, key: zameen_payload(price1=39900000))
    r2 = client.post("/api/integrations/zameen/import",
                     json={"location": "lahore"}, headers=h).json()
    assert r2["imported"] == 0 and r2["updated"] == 2
    rows2 = client.get("/api/listings", headers=h).json()
    assert len(rows2) == 2
    house2 = [x for x in rows2 if x["external_id"] == "z-1001"][0]
    assert house2["price"] == 39900000

    # Another dealer importing the same listings gets their own copies.
    h2 = register("zameen-import2@example.com")
    r3 = client.post("/api/integrations/zameen/import",
                     json={"location": "lahore"}, headers=h2).json()
    assert r3["imported"] == 2
    assert len(client.get("/api/listings", headers=h2).json()) == 2
    assert len(client.get("/api/listings", headers=h).json()) == 2


def test_zameen_upstream_error_mapping(monkeypatch):
    monkeypatch.setenv("APISH_KEY", "test-key-not-real")
    h = register("zameen-errors@example.com")
    cases = [
        (401, 502, "API key invalid"),
        (403, 502, "API key invalid"),
        (429, 429, "rate limit or credits"),
        (500, 502, "upstream unavailable"),
        (0, 502, "upstream unavailable"),
    ]
    for upstream_status, expected_status, needle in cases:
        def boom(params, key, s=upstream_status):
            raise app_module.ZameenUpstreamError(s, "upstream said no")
        monkeypatch.setattr(app_module, "fetch_zameen_search", boom)
        r = client.post("/api/integrations/zameen/import",
                        json={"location": "bahawalpur"}, headers=h)
        assert r.status_code == expected_status, (upstream_status, r.text)
        assert needle in r.json()["detail"]
    # Bad purpose is a clear 400, limit over 50 is rejected.
    r = client.post("/api/integrations/zameen/import",
                    json={"location": "lahore", "purpose": "buy"}, headers=h)
    assert r.status_code == 400
    r = client.post("/api/integrations/zameen/import",
                    json={"location": "lahore", "limit": 51}, headers=h)
    assert r.status_code == 422
