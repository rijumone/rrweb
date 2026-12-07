import os
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    create_engine,
    inspect,
    select,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker

# -- Environment Variables --
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://rrweb_user:rrweb_password@localhost:5432/rrweb_db")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "*").split(",")
# A recording is split into a new visit when the browser comes back after this
# long and rrweb starts a fresh page snapshot.
VISIT_GAP_MS = int(os.getenv("VISIT_GAP_MINUTES", "30")) * 60 * 1000

RRWEB_META = 4  # rrweb EventType.Meta: first event of every page load / snapshot

# -- Database Setup --
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DbSession(Base):
    """One visit. Holds only metadata; the events live in session_events."""

    __tablename__ = "sessions"
    id = Column(String, primary_key=True)
    client_session_id = Column(String, nullable=False)  # id the browser sends
    site_id = Column(String, index=True)
    domain = Column(String, index=True)
    user_agent = Column(String)
    path = Column(String)
    created_at = Column(DateTime, default=utcnow, index=True)
    last_event_ts = Column(BigInteger)  # rrweb timestamp (ms) of the newest event
    event_count = Column(Integer, nullable=False, default=0)

    __table_args__ = (Index("ix_sessions_client_created", "client_session_id", "created_at"),)


class EventBatch(Base):
    """One POST /events batch. Rows are only ever inserted, never rewritten."""

    __tablename__ = "session_events"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False)
    received_at = Column(DateTime, default=utcnow)
    # json (not jsonb) keeps the text as sent, so replay can concatenate it unparsed.
    events = Column(JSON, nullable=False)

    __table_args__ = (Index("ix_session_events_session_id_id", "session_id", "id"),)


def _check_schema() -> None:
    insp = inspect(engine)
    if insp.has_table("sessions") and "events" in {c["name"] for c in insp.get_columns("sessions")}:
        raise RuntimeError(
            "This database still has the old single-blob `sessions` table. "
            "Start on an empty database and import the old rows with migrations/import_legacy.sh."
        )


_check_schema()
Base.metadata.create_all(bind=engine)

# -- FastAPI App --
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Replays are large and compress ~8x; the backend sits behind a bandwidth-limited
# tunnel, so compress here rather than relying on the proxy.
app.add_middleware(GZipMiddleware, minimum_size=1024)


# -- Models --
class EventPayload(BaseModel):
    session_id: str
    domain: Optional[str] = None
    user_agent: Optional[str] = None
    path: Optional[str] = None
    events: List[Dict[str, Any]]


def _timestamps(events: List[Dict[str, Any]]) -> List[int]:
    return [int(e["timestamp"]) for e in events if isinstance(e.get("timestamp"), (int, float))]


def _require_admin(key: Optional[str]) -> None:
    if not ADMIN_KEY or not key or not secrets.compare_digest(key, ADMIN_KEY):
        raise HTTPException(status_code=401, detail="Unauthorized")


# -- Endpoints --
# Plain `def` (not `async def`): the DB driver blocks, so FastAPI runs these in
# its thread pool instead of stalling the event loop for every other request.


@app.get("/healthz")
def healthz():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}


# 1. Ingest Endpoint (Called by Storefront)
@app.post("/events")
def receive_events(payload: EventPayload, x_site_id: Optional[str] = Header(None)):
    if not x_site_id:
        raise HTTPException(status_code=400, detail="X-Site-ID header is required")
    if not payload.events:
        return {"status": "ok", "total_events": 0}

    ts = _timestamps(payload.events)
    first_ts, last_ts = (min(ts), max(ts)) if ts else (None, None)
    starts_page = payload.events[0].get("type") == RRWEB_META

    with SessionLocal() as db, db.begin():
        # Serialise batches from the same browser so two concurrent first
        # batches can't both create a visit.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": payload.session_id})

        visit = db.execute(
            select(DbSession)
            .where(DbSession.client_session_id == payload.session_id)
            .order_by(DbSession.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        gap_exceeded = (
            visit is not None
            and visit.last_event_ts is not None
            and first_ts is not None
            and first_ts - visit.last_event_ts > VISIT_GAP_MS
        )
        if visit is None or (starts_page and gap_exceeded):
            visit = DbSession(
                id=f"{payload.session_id}-{uuid.uuid4().hex[:8]}",
                client_session_id=payload.session_id,
                site_id=x_site_id,
                domain=payload.domain or "Unknown",
                user_agent=payload.user_agent or "Unknown",
                path=payload.path or "Unknown",
                event_count=0,
            )
            db.add(visit)
            db.flush()

        db.add(EventBatch(session_id=visit.id, events=payload.events))
        visit.event_count += len(payload.events)
        if last_ts is not None:
            visit.last_event_ts = max(last_ts, visit.last_event_ts or 0)
        total = visit.event_count

    return {"status": "ok", "total_events": total}


# 2. Admin Endpoint: List Sessions
@app.get("/sessions")
def list_sessions(x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)

    with SessionLocal() as db:
        sessions = db.execute(select(DbSession).order_by(DbSession.created_at.desc())).scalars().all()

    return [
        {
            "id": s.id,
            "site_id": s.site_id,
            "domain": s.domain,
            "user_agent": s.user_agent,
            "path": s.path,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "event_count": s.event_count,
        }
        for s in sessions
    ]


# 3. Admin Endpoint: Get Events for a Session
@app.get("/events/{session_id}")
def get_session_events(session_id: str, x_admin_key: Optional[str] = Header(None)):
    _require_admin(x_admin_key)

    with SessionLocal() as db:
        if db.get(DbSession, session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        batches = db.execute(
            text("SELECT events::text FROM session_events WHERE session_id = :sid ORDER BY id"),
            {"sid": session_id},
        ).scalars()
        # Each batch is stored as a JSON array; splice them into one array
        # without parsing the (potentially large) event payloads.
        parts = [b.strip()[1:-1].strip() for b in batches]

    body = "[" + ",".join(p for p in parts if p) + "]"
    return Response(content=body, media_type="application/json")
