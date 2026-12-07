from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from slowapi.errors import RateLimitExceeded

from app.config import get_settings
from app.db import get_db
from app.models import ensure_indexes
from app.ratelimit import limiter, rate_limit_exceeded
from app.routers import admin, applications, auth, doctor, member_auth, members, payments
from app.services import storage

_s = get_settings()
if problems := _s.production_problems():
    raise RuntimeError("Refusing to start in production:\n  - " + "\n  - ".join(problems))


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_indexes(get_db())  # idempotent; the unique indexes are what prevent double bookings
    yield


app = FastAPI(
    title="SuppAI Doctors API",
    version="1.1.0",
    description="Doctor onboarding, doctor dashboard and member consult booking for suppai.in (MongoDB).",
    lifespan=lifespan,
    docs_url="/docs" if _s.docs_enabled else None,
    redoc_url="/redoc" if _s.docs_enabled else None,
    openapi_url="/openapi.json" if _s.docs_enabled else None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_s.cors_origins,
    allow_credentials=False,  # bearer tokens in the Authorization header, no cookies
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Application-Token"],
    max_age=600,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded)

for r in (applications.router, admin.router, auth.router, doctor.router, member_auth.router, members.router, payments.router):
    app.include_router(r)


@app.get("/health", tags=["Ops"])
def health() -> dict:
    get_db().command("ping")
    return {"ok": True}


@app.get("/files/{key}", tags=["Ops"], include_in_schema=False)
def signed_file(key: str, exp: int = Query(), sig: str = Query()) -> Response:
    """Serves private documents through short-lived signed links."""
    if not storage.check_signature(key, exp, sig):
        raise HTTPException(403, "Link expired")
    try:
        content = storage.read(key)
    except FileNotFoundError:
        raise HTTPException(404, "Not found")
    media = "application/pdf" if key.endswith(".pdf") else "image/png" if key.endswith(".png") else "image/jpeg"
    return Response(content, media_type=media, headers={"Cache-Control": "private, no-store"})
