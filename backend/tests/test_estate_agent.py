import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "test.db")
os.environ["SEED_DEMO"] = "true"
os.environ.pop("GEMINI_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)

from fastapi.testclient import TestClient  # noqa: E402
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
