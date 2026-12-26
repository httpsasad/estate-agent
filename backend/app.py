"""
EstateAgent — AI CRM for Property Dealers
FastAPI backend: multi-dealer CRM, listings, clients/leads pipeline,
smart matching, AI listing descriptions, ready client messages,
viewings and analytics.

Honest limits:
- Listing descriptions are template/rule-based by default. LLM generation
  (Gemini/OpenAI) only activates when GEMINI_API_KEY or OPENAI_API_KEY is set.
- WhatsApp sending is NOT live. Messages are copy-ready text only;
  official WhatsApp Cloud API integration is roadmap.
- Lead score and matching are transparent rule-based scoring, documented below.
- Zameen listing import uses the third-party API.SH Zameen API (Zameen.com
  has no official public API) and only works when the dealer's own
  APISH_KEY environment variable is set. Imported listings keep their
  Zameen source link; agent phone numbers are never imported or stored.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import (Column, DateTime, Float, ForeignKey, Integer, String,
                        Text, create_engine, inspect, text)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./estate_agent.db")
JWT_SECRET = os.getenv("JWT_SECRET", "dev-only-change-me")
SEED_DEMO = os.getenv("SEED_DEMO", "false").lower() == "true"
APISH_ZAMEEN_SEARCH_URL = "https://api.api.sh/zameen/v1/search"


def apish_key() -> str:
    """API.SH key from env (APISH_KEY, alias ZAMEEN_API_KEY). Never logged."""
    return (os.getenv("APISH_KEY") or os.getenv("ZAMEEN_API_KEY") or "").strip()

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False)
Base = declarative_base()


def now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, index=True)
    password_hash = Column(String(255))
    agency_name = Column(String(255), default="My Agency")
    created_at = Column(DateTime, default=now)
    listings = relationship("Listing", back_populates="owner")
    clients = relationship("Client", back_populates="owner")


class Listing(Base):
    __tablename__ = "listings"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), index=True)
    title = Column(String(255))
    type = Column(String(50), default="house")  # house|flat|plot|commercial
    price = Column(Float, default=0)
    area = Column(String(120), default="")
    city = Column(String(120), default="")
    rooms = Column(Integer, default=0)
    baths = Column(Integer, default=0)
    size = Column(String(80), default="")  # e.g. "10 Marla", "1200 sq ft"
    status = Column(String(50), default="available")  # available|reserved|sold|rented
    description = Column(Text, default="")
    photo_url = Column(String(500), default="")
    source = Column(String(50), default="manual")  # manual|zameen
    source_url = Column(String(500), default="")
    external_id = Column(String(120), default="", index=True)
    created_at = Column(DateTime, default=now)
    owner = relationship("User", back_populates="listings")


class Client(Base):
    __tablename__ = "clients"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), index=True)
    name = Column(String(255))
    contact = Column(String(120), default="")
    budget_min = Column(Float, default=0)
    budget_max = Column(Float, default=0)
    preferred_area = Column(String(120), default="")
    rooms = Column(Integer, default=0)
    type = Column(String(50), default="house")
    stage = Column(String(50), default="new")  # new|viewing|negotiation|deal|lost
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=now)
    owner = relationship("User", back_populates="clients")


class Viewing(Base):
    __tablename__ = "viewings"
    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("users.id"), index=True)
    client_id = Column(Integer, ForeignKey("clients.id"))
    listing_id = Column(Integer, ForeignKey("listings.id"))
    scheduled_at = Column(DateTime)
    status = Column(String(50), default="scheduled")  # scheduled|completed|cancelled
    notes = Column(Text, default="")
    created_at = Column(DateTime, default=now)


Base.metadata.create_all(engine)


def _migrate_listing_columns():
    """Lightweight migration: add newer listing columns to existing DBs."""
    new_columns = {
        "city": "VARCHAR(120) DEFAULT ''",
        "source": "VARCHAR(50) DEFAULT 'manual'",
        "source_url": "VARCHAR(500) DEFAULT ''",
        "external_id": "VARCHAR(120) DEFAULT ''",
    }
    try:
        existing = {c["name"] for c in inspect(engine).get_columns("listings")}
        missing = {k: v for k, v in new_columns.items() if k not in existing}
        if missing:
            with engine.begin() as conn:
                for name, ddl in missing.items():
                    conn.execute(text(
                        f"ALTER TABLE listings ADD COLUMN {name} {ddl}"))
    except Exception:
        # Fresh DBs already have the columns via create_all; never block boot.
        pass


_migrate_listing_columns()

app = FastAPI(title="EstateAgent API", version="1.0.0")
STATIC_DIR = Path(__file__).parent / "static"
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])


# ---------------- auth helpers ----------------
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, digest_b64 = stored.split("$", 1)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), base64.b64decode(salt_b64), 200_000)
        return hmac.compare_digest(base64.b64encode(digest).decode(), digest_b64)
    except Exception:
        return False


def make_token(user_id: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=")
    payload = base64.urlsafe_b64encode(json.dumps(
        {"sub": user_id, "exp": int(time.time()) + 7 * 24 * 3600}).encode()).rstrip(b"=")
    sig = hmac.new(JWT_SECRET.encode(), header + b"." + payload, hashlib.sha256).digest()
    return (header + b"." + payload + b"." +
            base64.urlsafe_b64encode(sig).rstrip(b"=")).decode()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_user(request: Request, db=Depends(get_db)):
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Login required")
    token = auth.split(" ", 1)[1]
    try:
        header, payload, sig = token.split(".")
        expected = hmac.new(JWT_SECRET.encode(),
                            f"{header}.{payload}".encode(), hashlib.sha256).digest()
        given = base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4))
        if not hmac.compare_digest(expected, given):
            raise ValueError("bad signature")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if data["exp"] < int(time.time()):
            raise ValueError("expired")
        user = db.query(User).get(data["sub"])
        if not user:
            raise ValueError("no user")
        return user
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Invalid or expired token")


# ---------------- schemas ----------------
class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    agency_name: str = "My Agency"


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class ListingIn(BaseModel):
    title: str
    type: str = "house"
    price: float = 0
    area: str = ""
    city: str = ""
    rooms: int = 0
    baths: int = 0
    size: str = ""
    status: str = "available"
    description: str = ""
    photo_url: str = ""


class ClientIn(BaseModel):
    name: str
    contact: str = ""
    budget_min: float = 0
    budget_max: float = 0
    preferred_area: str = ""
    rooms: int = 0
    type: str = "house"
    stage: str = "new"
    notes: str = ""


class ViewingIn(BaseModel):
    client_id: int
    listing_id: int
    scheduled_at: datetime
    status: str = "scheduled"
    notes: str = ""


# ---------------- scoring (transparent, rule-based) ----------------
def match_score(client: Client, listing: Listing):
    """0-100: budget fit 40, area 25, rooms 20, type 15. Returns (score, reasons)."""
    score, reasons = 0, []
    if client.budget_max and client.budget_min <= listing.price <= client.budget_max:
        score += 40
        reasons.append("Price is inside the client's budget")
    elif client.budget_min and listing.price < client.budget_min:
        score += 25
        reasons.append("Price is below the client's minimum budget")
    elif client.budget_max and listing.price <= client.budget_max * 1.15:
        score += 22
        reasons.append("Price is slightly above budget (within 15%)")
    if client.preferred_area and listing.area and \
            client.preferred_area.lower() in listing.area.lower():
        score += 25
        reasons.append(f"Located in preferred area ({listing.area})")
    if client.rooms and listing.rooms >= client.rooms:
        score += 20
        reasons.append(f"Has {listing.rooms} rooms (client wants {client.rooms}+)")
    elif client.rooms and listing.rooms == client.rooms - 1:
        score += 10
        reasons.append(f"Has {listing.rooms} rooms, one less than wanted")
    if client.type and listing.type == client.type:
        score += 15
        reasons.append(f"Property type matches ({listing.type})")
    return score, reasons


def lead_score(db, client: Client):
    """0-100 rule-based: matching stock 35, viewings 25, stage 25, recency 15."""
    score, reasons = 0, []
    available = db.query(Listing).filter(
        Listing.owner_id == client.owner_id, Listing.status == "available").all()
    good = [l for l in available if match_score(client, l)[0] >= 60]
    if len(good) >= 3:
        score += 35
        reasons.append(f"{len(good)} available listings match this client well")
    elif good:
        score += 20
        reasons.append(f"{len(good)} available listing(s) match this client")
    else:
        reasons.append("No strong matching listing in current stock")
    viewings = db.query(Viewing).filter(Viewing.client_id == client.id).count()
    if viewings >= 2:
        score += 25
        reasons.append(f"{viewings} viewings booked — high engagement")
    elif viewings == 1:
        score += 15
        reasons.append("1 viewing booked")
    stage_points = {"new": 5, "viewing": 15, "negotiation": 25, "deal": 25, "lost": 0}
    score += stage_points.get(client.stage, 5)
    reasons.append(f"Pipeline stage: {client.stage}")
    created = client.created_at
    if created is not None:
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        days = (now() - created).days
        if days <= 7:
            score += 15
            reasons.append("Fresh lead (added this week)")
        elif days <= 30:
            score += 8
            reasons.append("Added within the last month")
    return min(score, 100), reasons


# ---------------- serializers ----------------
def listing_out(l: Listing):
    return {"id": l.id, "title": l.title, "type": l.type, "price": l.price,
            "area": l.area, "city": getattr(l, "city", "") or "",
            "rooms": l.rooms, "baths": l.baths, "size": l.size,
            "status": l.status, "description": l.description,
            "photo_url": l.photo_url,
            "source": getattr(l, "source", "manual") or "manual",
            "source_url": getattr(l, "source_url", "") or "",
            "external_id": getattr(l, "external_id", "") or "",
            "created_at": l.created_at.isoformat() if l.created_at else None}


def client_out(db, c: Client):
    score, reasons = lead_score(db, c)
    return {"id": c.id, "name": c.name, "contact": c.contact,
            "budget_min": c.budget_min, "budget_max": c.budget_max,
            "preferred_area": c.preferred_area, "rooms": c.rooms, "type": c.type,
            "stage": c.stage, "notes": c.notes, "lead_score": score,
            "lead_score_reasons": reasons,
            "created_at": c.created_at.isoformat() if c.created_at else None}


def viewing_out(db, v: Viewing):
    client = db.query(Client).get(v.client_id)
    listing = db.query(Listing).get(v.listing_id)
    return {"id": v.id, "client_id": v.client_id, "listing_id": v.listing_id,
            "client_name": client.name if client else "",
            "listing_title": listing.title if listing else "",
            "scheduled_at": v.scheduled_at.isoformat() if v.scheduled_at else None,
            "status": v.status, "notes": v.notes}


def fmt_pkr(amount: float) -> str:
    if amount >= 10_000_000:
        return f"PKR {amount / 10_000_000:.2f} crore"
    if amount >= 100_000:
        return f"PKR {amount / 100_000:.1f} lakh"
    return f"PKR {amount:,.0f}"


# ---------------- description + message generators ----------------
def template_description(l: Listing) -> str:
    parts = [f"{l.title} — a {l.type} for sale in {l.area}." if l.area
             else f"{l.title} — a {l.type} for sale."]
    specs = []
    if l.size:
        specs.append(f"{l.size} of space")
    if l.rooms:
        specs.append(f"{l.rooms} bedrooms")
    if l.baths:
        specs.append(f"{l.baths} bathrooms")
    if specs:
        parts.append("This property offers " + ", ".join(specs) + ".")
    parts.append(f"Priced at {fmt_pkr(l.price)}, it is well suited for families "
                 "and investors looking for value in a well-connected location.")
    parts.append("Contact us today to schedule a viewing.")
    return " ".join(parts)


def llm_description(l: Listing):
    """Optional LLM description. Returns None when no key / on any failure."""
    prompt = ("Write a professional real-estate listing description (80-110 words) "
              f"for: title={l.title}, type={l.type}, area={l.area}, "
              f"price={fmt_pkr(l.price)}, rooms={l.rooms}, baths={l.baths}, "
              f"size={l.size}. Do not invent amenities not given.")
    try:
        if os.getenv("GEMINI_API_KEY"):
            r = httpx.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-2.0-flash:generateContent",
                params={"key": os.getenv("GEMINI_API_KEY")},
                json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=20)
            r.raise_for_status()
            return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if os.getenv("OPENAI_API_KEY"):
            r = httpx.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.getenv('OPENAI_API_KEY')}"},
                json={"model": "gpt-4o-mini",
                      "messages": [{"role": "user", "content": prompt}]}, timeout=20)
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
    return None


def ready_message(db, client: Client, agency: str, lang: str = "en") -> str:
    available = db.query(Listing).filter(
        Listing.owner_id == client.owner_id, Listing.status == "available").all()
    ranked = sorted(((match_score(client, l)[0], l) for l in available),
                    key=lambda x: -x[0])[:3]
    lines = []
    if lang == "ur":
        lines.append(f"Assalam o Alaikum {client.name} sahab, {agency} ki taraf se "
                     "aap ke budget aur pasand ke hisaab se ye properties mili hain:")
        for score, l in ranked:
            lines.append(f"• {l.title} ({l.area}) — {fmt_pkr(l.price)}, "
                         f"{l.rooms} rooms, {l.size}")
        lines.append("Agar aap chahein to hum is week viewing schedule kar dein. "
                     "Bata dein konsa din suit karega. Shukriya!")
    else:
        lines.append(f"Hello {client.name}, this is {agency}. Based on your budget "
                     "and preferences, these properties match you best:")
        for score, l in ranked:
            lines.append(f"• {l.title} ({l.area}) — {fmt_pkr(l.price)}, "
                         f"{l.rooms} rooms, {l.size}")
        lines.append("Would you like us to schedule a viewing this week? "
                     "Please let us know a day that suits you. Thank you!")
    return "\n".join(lines)


# ---------------- routes ----------------
@app.get("/")
def home():
    """Python-served web frontend (landing + CRM dashboard)."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {"status": "ok", "service": "estate-agent"}


@app.post("/api/auth/register")
def register(body: RegisterIn, db=Depends(get_db)):
    if db.query(User).filter(User.email == body.email).first():
        raise HTTPException(400, "Email already registered")
    user = User(email=body.email, password_hash=hash_password(body.password),
                agency_name=body.agency_name)
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": make_token(user.id),
            "user": {"id": user.id, "email": user.email, "agency_name": user.agency_name}}


@app.post("/api/auth/login")
def login(body: LoginIn, db=Depends(get_db)):
    user = db.query(User).filter(User.email == body.email).first()
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "Invalid email or password")
    return {"token": make_token(user.id),
            "user": {"id": user.id, "email": user.email, "agency_name": user.agency_name}}


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"id": user.id, "email": user.email, "agency_name": user.agency_name}


@app.get("/api/public/demo")
def public_demo(db=Depends(get_db)):
    """Landing-page DEMO showcase: clearly-labeled demo agency listings only."""
    demo = db.query(User).filter(User.email == "demo@estateagent.example").first()
    if not demo:
        return {"agency_name": None, "listings": []}
    listings = db.query(Listing).filter(Listing.owner_id == demo.id).limit(8).all()
    return {"agency_name": demo.agency_name,
            "listings": [listing_out(l) for l in listings]}


# listings
@app.get("/api/listings")
def list_listings(q: str = "", type: str = "", status: str = "", area: str = "",
                  min_price: float = 0, max_price: float = 0, min_rooms: int = 0,
                  user=Depends(current_user), db=Depends(get_db)):
    query = db.query(Listing).filter(Listing.owner_id == user.id)
    if q:
        query = query.filter(Listing.title.ilike(f"%{q}%"))
    if type:
        query = query.filter(Listing.type == type)
    if status:
        query = query.filter(Listing.status == status)
    if area:
        query = query.filter(Listing.area.ilike(f"%{area}%"))
    if min_price:
        query = query.filter(Listing.price >= min_price)
    if max_price:
        query = query.filter(Listing.price <= max_price)
    if min_rooms:
        query = query.filter(Listing.rooms >= min_rooms)
    return [listing_out(l) for l in query.order_by(Listing.id.desc()).all()]


def own_listing(db, user, listing_id):
    listing = db.query(Listing).filter(
        Listing.id == listing_id, Listing.owner_id == user.id).first()
    if not listing:
        raise HTTPException(404, "Listing not found")
    return listing


def own_client(db, user, client_id):
    client = db.query(Client).filter(
        Client.id == client_id, Client.owner_id == user.id).first()
    if not client:
        raise HTTPException(404, "Client not found")
    return client


@app.post("/api/listings")
def create_listing(body: ListingIn, user=Depends(current_user), db=Depends(get_db)):
    listing = Listing(owner_id=user.id, **body.model_dump())
    db.add(listing)
    db.commit()
    db.refresh(listing)
    return listing_out(listing)


@app.get("/api/listings/{listing_id}")
def get_listing(listing_id: int, user=Depends(current_user), db=Depends(get_db)):
    return listing_out(own_listing(db, user, listing_id))


@app.put("/api/listings/{listing_id}")
def update_listing(listing_id: int, body: ListingIn,
                   user=Depends(current_user), db=Depends(get_db)):
    listing = own_listing(db, user, listing_id)
    for key, value in body.model_dump().items():
        setattr(listing, key, value)
    db.commit()
    db.refresh(listing)
    return listing_out(listing)


@app.delete("/api/listings/{listing_id}")
def delete_listing(listing_id: int, user=Depends(current_user), db=Depends(get_db)):
    db.delete(own_listing(db, user, listing_id))
    db.commit()
    return {"ok": True}


@app.post("/api/listings/{listing_id}/generate-description")
def generate_description(listing_id: int, user=Depends(current_user),
                         db=Depends(get_db)):
    listing = own_listing(db, user, listing_id)
    text = llm_description(listing)
    mode = "llm" if text else "template"
    if not text:
        text = template_description(listing)
    return {"description": text, "mode": mode}


@app.get("/api/listings/{listing_id}/matching-clients")
def matching_clients(listing_id: int, user=Depends(current_user), db=Depends(get_db)):
    listing = own_listing(db, user, listing_id)
    clients = db.query(Client).filter(
        Client.owner_id == user.id, Client.stage != "lost").all()
    ranked = []
    for c in clients:
        score, reasons = match_score(c, listing)
        ranked.append({"client": client_out(db, c), "match_score": score,
                       "reasons": reasons})
    return sorted(ranked, key=lambda x: -x["match_score"])


# clients
@app.get("/api/clients")
def list_clients(stage: str = "", user=Depends(current_user), db=Depends(get_db)):
    query = db.query(Client).filter(Client.owner_id == user.id)
    if stage:
        query = query.filter(Client.stage == stage)
    return [client_out(db, c) for c in query.order_by(Client.id.desc()).all()]


@app.post("/api/clients")
def create_client(body: ClientIn, user=Depends(current_user), db=Depends(get_db)):
    client = Client(owner_id=user.id, **body.model_dump())
    db.add(client)
    db.commit()
    db.refresh(client)
    return client_out(db, client)


@app.put("/api/clients/{client_id}")
def update_client(client_id: int, body: ClientIn,
                  user=Depends(current_user), db=Depends(get_db)):
    client = own_client(db, user, client_id)
    for key, value in body.model_dump().items():
        setattr(client, key, value)
    db.commit()
    db.refresh(client)
    return client_out(db, client)


@app.delete("/api/clients/{client_id}")
def delete_client(client_id: int, user=Depends(current_user), db=Depends(get_db)):
    db.delete(own_client(db, user, client_id))
    db.commit()
    return {"ok": True}


@app.get("/api/clients/{client_id}/matches")
def client_matches(client_id: int, user=Depends(current_user), db=Depends(get_db)):
    client = own_client(db, user, client_id)
    available = db.query(Listing).filter(
        Listing.owner_id == user.id, Listing.status == "available").all()
    ranked = []
    for l in available:
        score, reasons = match_score(client, l)
        ranked.append({"listing": listing_out(l), "match_score": score,
                       "reasons": reasons})
    return sorted(ranked, key=lambda x: -x["match_score"])


@app.get("/api/clients/{client_id}/message")
def client_message(client_id: int, lang: str = Query("en"),
                   user=Depends(current_user), db=Depends(get_db)):
    client = own_client(db, user, client_id)
    return {"message": ready_message(db, client, user.agency_name, lang),
            "lang": lang,
            "note": "Copy-ready text only. WhatsApp sending is not live; "
                    "official WhatsApp Cloud API is roadmap."}


# viewings
@app.get("/api/viewings")
def list_viewings(user=Depends(current_user), db=Depends(get_db)):
    rows = db.query(Viewing).filter(Viewing.owner_id == user.id) \
        .order_by(Viewing.scheduled_at).all()
    return [viewing_out(db, v) for v in rows]


@app.post("/api/viewings")
def create_viewing(body: ViewingIn, user=Depends(current_user), db=Depends(get_db)):
    own_client(db, user, body.client_id)
    own_listing(db, user, body.listing_id)
    viewing = Viewing(owner_id=user.id, **body.model_dump())
    db.add(viewing)
    db.commit()
    db.refresh(viewing)
    return viewing_out(db, viewing)


@app.put("/api/viewings/{viewing_id}")
def update_viewing(viewing_id: int, body: ViewingIn,
                   user=Depends(current_user), db=Depends(get_db)):
    viewing = db.query(Viewing).filter(
        Viewing.id == viewing_id, Viewing.owner_id == user.id).first()
    if not viewing:
        raise HTTPException(404, "Viewing not found")
    own_client(db, user, body.client_id)
    own_listing(db, user, body.listing_id)
    for key, value in body.model_dump().items():
        setattr(viewing, key, value)
    db.commit()
    db.refresh(viewing)
    return viewing_out(db, viewing)


@app.delete("/api/viewings/{viewing_id}")
def delete_viewing(viewing_id: int, user=Depends(current_user), db=Depends(get_db)):
    viewing = db.query(Viewing).filter(
        Viewing.id == viewing_id, Viewing.owner_id == user.id).first()
    if not viewing:
        raise HTTPException(404, "Viewing not found")
    db.delete(viewing)
    db.commit()
    return {"ok": True}


@app.get("/api/analytics")
def analytics(user=Depends(current_user), db=Depends(get_db)):
    listings = db.query(Listing).filter(Listing.owner_id == user.id).all()
    clients = db.query(Client).filter(Client.owner_id == user.id).all()
    viewings = db.query(Viewing).filter(Viewing.owner_id == user.id).all()
    week_start = now() - timedelta(days=7)
    by_status, by_stage, areas = {}, {}, {}
    for l in listings:
        by_status[l.status] = by_status.get(l.status, 0) + 1
        if l.area:
            areas[l.area] = areas.get(l.area, 0) + 1
    for c in clients:
        by_stage[c.stage] = by_stage.get(c.stage, 0) + 1
    pipeline_value = 0.0
    for c in clients:
        if c.stage in ("viewing", "negotiation"):
            pipeline_value += (c.budget_max or 0)
    viewings_week = 0
    for v in viewings:
        when = v.scheduled_at
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= week_start:
                viewings_week += 1
    return {
        "total_listings": len(listings),
        "listings_by_status": by_status,
        "total_clients": len(clients),
        "leads_by_stage": by_stage,
        "total_viewings": len(viewings),
        "viewings_this_week": viewings_week,
        "pipeline_value": pipeline_value,
        "top_areas": sorted(areas.items(), key=lambda x: -x[1])[:5],
    }


# ---------------- Zameen import (third-party API.SH) ----------------
# Zameen.com has no official public API. This integration uses the
# third-party API.SH Zameen API with the dealer's own APISH_KEY.
# Imported listings keep their Zameen source link for attribution.
# Agent phone numbers from the API response are deliberately NOT
# imported or stored.
class ZameenUpstreamError(Exception):
    def __init__(self, status_code: int, message: str = ""):
        super().__init__(message or f"Upstream error {status_code}")
        self.status_code = status_code
        self.message = message


class ZameenImportIn(BaseModel):
    location: str = Field(min_length=1)
    purpose: str = "sale"
    type: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=50)
    price_min: Optional[float] = None
    price_max: Optional[float] = None
    bedrooms: Optional[int] = None


def fetch_zameen_search(params: dict, api_key: str) -> dict:
    """One API.SH Zameen search call. Separate function so tests can
    monkeypatch it. The API key is sent as a header and never logged."""
    try:
        r = httpx.get(APISH_ZAMEEN_SEARCH_URL, params=params,
                      headers={"x-api-key": api_key}, timeout=30)
    except httpx.HTTPError as exc:
        raise ZameenUpstreamError(0, f"network error: {exc.__class__.__name__}")
    try:
        payload = r.json()
    except Exception:
        payload = {}
    if r.status_code >= 400 or payload.get("success") is False:
        raise ZameenUpstreamError(
            r.status_code, str(payload.get("error") or "upstream error"))
    return payload


def _zameen_type(raw: str) -> str:
    t = (raw or "").lower()
    if "flat" in t or "apartment" in t or "penthouse" in t or "portion" in t:
        return "flat"
    if "plot" in t or "land" in t or "file" in t:
        return "plot"
    if "shop" in t or "commercial" in t or "office" in t or "warehouse" in t \
            or "factory" in t or "building" in t:
        return "commercial"
    return "house"  # Houses / Homes / Farm Houses / Rooms


def _size_from_m2(area_m2) -> str:
    try:
        marla = float(area_m2) / 25.2929  # 1 Marla = 25.2929 m²
    except (TypeError, ValueError):
        return ""
    if marla <= 0:
        return ""
    if marla >= 20:
        kanal = marla / 20
        return f"{kanal:.1f}".rstrip("0").rstrip(".") + " Kanal"
    return f"{marla:.1f}".rstrip("0").rstrip(".") + " Marla"


def _map_zameen_result(item: dict, fallback_city: str):
    """Map one API.SH result to Listing fields, or None to skip it.
    NOTE: item phone/agent_name are intentionally never read here."""
    external_id = str(item.get("id") or "").strip()
    title = str(item.get("title") or "").strip()
    try:
        price = float(item.get("price") or 0)
    except (TypeError, ValueError):
        price = 0
    if not external_id or not title or price <= 0:
        return None
    area = item.get("area") or ""
    if isinstance(area, dict):
        area = area.get("name") or ""
    summary = str(item.get("summary") or "").strip()[:1000]
    return {
        "title": title[:255],
        "type": _zameen_type(str(item.get("type") or "")),
        "price": price,
        "area": str(area)[:120],
        "city": str(item.get("city") or fallback_city)[:120],
        "rooms": int(item.get("bedrooms") or 0),
        "baths": int(item.get("bathrooms") or 0),
        "size": _size_from_m2(item.get("area_m2")),
        "status": "available",
        "description": summary,
        "photo_url": str(item.get("cover_photo") or "")[:500],
        "source": "zameen",
        "source_url": str(item.get("url") or "")[:500],
        "external_id": external_id[:120],
    }


@app.get("/api/integrations/zameen/status")
def zameen_status(user=Depends(current_user)):
    return {"configured": bool(apish_key()), "provider": "api.sh",
            "note": "Third-party API.SH Zameen API; Zameen.com has no "
                    "official public API. Set APISH_KEY to enable import."}


@app.post("/api/integrations/zameen/import")
def zameen_import(body: ZameenImportIn, user=Depends(current_user),
                  db=Depends(get_db)):
    api_key = apish_key()
    if not api_key:
        raise HTTPException(400,
            "Zameen import is not configured. Get a free API key from "
            "api.sh (Zameen API, free monthly credits), set it as the "
            "APISH_KEY environment variable, and restart the server.")
    if body.purpose not in ("sale", "rent"):
        raise HTTPException(400, "purpose must be 'sale' or 'rent'")
    params = {"location": body.location.strip(), "purpose": body.purpose}
    if body.type:
        params["type"] = body.type
    if body.price_min:
        params["price_min"] = body.price_min
    if body.price_max:
        params["price_max"] = body.price_max
    if body.bedrooms:
        params["bedrooms"] = body.bedrooms

    results, credits_used, total_available = [], 0, 0
    page = 1
    try:
        while len(results) < body.limit and page <= 5:
            payload = fetch_zameen_search({**params, "page": page}, api_key)
            batch = payload.get("results") or []
            results.extend(batch)
            credits_used += payload.get("credits_used") or 0
            total_available = payload.get("total") or total_available
            if not batch or not payload.get("next_page"):
                break
            page = payload["next_page"] if isinstance(
                payload["next_page"], int) else page + 1
    except ZameenUpstreamError as exc:
        if exc.status_code in (401, 403):
            raise HTTPException(502,
                "API key invalid or not authorized for the Zameen API. "
                "Check APISH_KEY and your api.sh plan/credits.")
        if exc.status_code == 429:
            raise HTTPException(429,
                "Zameen API rate limit or credits exhausted. "
                "Wait or top up credits at api.sh, then retry.")
        raise HTTPException(502,
            "Zameen API upstream unavailable. Please retry shortly.")

    imported = updated = skipped = 0
    seen = set()
    for item in results[:body.limit]:
        fields = _map_zameen_result(item, body.location.strip())
        if fields is None or fields["external_id"] in seen:
            skipped += 1
            continue
        seen.add(fields["external_id"])
        existing = db.query(Listing).filter(
            Listing.owner_id == user.id, Listing.source == "zameen",
            Listing.external_id == fields["external_id"]).first()
        if existing:
            for key, value in fields.items():
                setattr(existing, key, value)
            if not existing.description:
                existing.description = template_description(existing)
            updated += 1
        else:
            listing = Listing(owner_id=user.id, **fields)
            if not listing.description:
                listing.description = template_description(listing)
            db.add(listing)
            imported += 1
    db.commit()
    return {"imported": imported, "updated": updated, "skipped": skipped,
            "total_available": total_available, "credits_used": credits_used,
            "source": "zameen",
            "note": "Imported via third-party API.SH. Source links kept; "
                    "agent phone numbers are not imported."}


# ---------------- DEMO seed ----------------
def seed_demo():
    db = SessionLocal()
    try:
        if db.query(User).filter(User.email == "demo@estateagent.example").first():
            return
        user = User(email="demo@estateagent.example",
                    password_hash=hash_password("Demo1234!"),
                    agency_name="DEMO Skyline Properties")
        db.add(user)
        db.commit()
        db.refresh(user)
        listings_data = [
            ("DEMO 10 Marla Modern House", "house", 42500000, "DHA Phase 6", 5, 5,
             "10 Marla", "available"),
            ("DEMO 1 Kanal Luxury Villa", "house", 145000000, "DHA Phase 5", 6, 7,
             "1 Kanal", "available"),
            ("DEMO 3 Bed Apartment", "flat", 18500000, "Bahria Town", 3, 3,
             "1450 sq ft", "available"),
            ("DEMO 2 Bed Flat Near Park", "flat", 11500000, "Johar Town", 2, 2,
             "950 sq ft", "available"),
            ("DEMO 5 Marla Family House", "house", 21500000, "Johar Town", 4, 4,
             "5 Marla", "available"),
            ("DEMO Residential Plot", "plot", 16000000, "Bahria Town", 0, 0,
             "10 Marla", "available"),
            ("DEMO Commercial Shop", "commercial", 32000000, "DHA Phase 6", 0, 1,
             "600 sq ft", "reserved"),
            ("DEMO 7 Marla Corner House", "house", 29800000, "Valencia Town", 4, 4,
             "7 Marla", "sold"),
        ]
        listings = []
        for title, typ, price, area, rooms, baths, size, status in listings_data:
            listing = Listing(owner_id=user.id, title=title, type=typ, price=price,
                              area=area, rooms=rooms, baths=baths, size=size,
                              status=status)
            listing.description = template_description(listing)
            db.add(listing)
            listings.append(listing)
        db.commit()
        for listing in listings:
            db.refresh(listing)
        clients_data = [
            ("DEMO Ahmed Raza", "0300-0000001", 35000000, 45000000, "DHA Phase 6",
             5, "house", "negotiation"),
            ("DEMO Fatima Noor", "0300-0000002", 15000000, 20000000, "Bahria Town",
             3, "flat", "viewing"),
            ("DEMO Bilal Hussain", "0300-0000003", 18000000, 23000000, "Johar Town",
             4, "house", "viewing"),
            ("DEMO Ayesha Khan", "0300-0000004", 10000000, 13000000, "Johar Town",
             2, "flat", "new"),
            ("DEMO Usman Tariq", "0300-0000005", 14000000, 18000000, "Bahria Town",
             0, "plot", "new"),
            ("DEMO Hassan Ali", "0300-0000006", 120000000, 160000000, "DHA Phase 5",
             6, "house", "deal"),
        ]
        clients = []
        for name, contact, bmin, bmax, area, rooms, typ, stage in clients_data:
            client = Client(owner_id=user.id, name=name, contact=contact,
                            budget_min=bmin, budget_max=bmax, preferred_area=area,
                            rooms=rooms, type=typ, stage=stage,
                            notes="DEMO client for testing the CRM.")
            db.add(client)
            clients.append(client)
        db.commit()
        for client in clients:
            db.refresh(client)
        viewings_data = [
            (clients[0], listings[0], 1, "scheduled"),
            (clients[1], listings[2], 2, "scheduled"),
            (clients[2], listings[4], -1, "completed"),
            (clients[0], listings[1], 3, "scheduled"),
        ]
        for client, listing, days, status in viewings_data:
            db.add(Viewing(owner_id=user.id, client_id=client.id,
                           listing_id=listing.id,
                           scheduled_at=now() + timedelta(days=days, hours=2),
                           status=status, notes="DEMO viewing."))
        db.commit()
    finally:
        db.close()


if SEED_DEMO:
    seed_demo()
