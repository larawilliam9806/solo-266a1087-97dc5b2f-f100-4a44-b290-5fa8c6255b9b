"""FastAPI dispatch API for daily snapshot backups.

Endpoints
---------
GET  /health
GET  /sites
POST /sites
PATCH /sites/{id}/window
POST /claims                       ?at=2026-11-01T06:45:00Z (demo override)
GET  /dispatches                   ?site_id=&local_date=
GET  /sites/{id}/schedule          ?local_date=2026-11-01 (segment inspection)
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from .db import Database
from .service import Service, now_utc, parse_utc_instant
from .scheduling import format_utc

# Container images set BACKUP_DB_PATH=/data explicitly (see Dockerfile);
# a relative default keeps local runs and the test suite writable.
DB_PATH = os.environ.get("BACKUP_DB_PATH", "./data/backups.db")

SEED_SITES = [
    # code, name, IANA zone, window start, window end
    ("ny-fallback", "New York vault", "America/New_York", "01:30", "02:30"),
    ("eu-fallback", "London vault", "Europe/London", "01:15", "02:15"),
    ("sh-fixed", "Shanghai vault", "Asia/Shanghai", "02:00", "03:00"),
    ("ny-skip", "New York gap vault", "America/New_York", "02:10", "02:50"),
]


# --------------------------------------------------------------------- models

class SiteCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=1, max_length=128)
    timezone: str = Field(min_length=1, max_length=64)
    window_start: str = Field(description="Local wall clock HH:MM")
    window_end: str = Field(description="Local wall clock HH:MM, same local day")


class WindowUpdate(BaseModel):
    window_start: str
    window_end: str


# ---------------------------------------------------------------- app wiring

def create_app(db_path: str = DB_PATH) -> FastAPI:
    db = Database(db_path)
    db.init()
    service = Service(db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Seed demo sites only on an empty database; restarts keep state.
        if not service.list_sites():
            for code, name, tz, start, end in SEED_SITES:
                service.create_site(code, name, tz, start, end)
        yield

    app = FastAPI(
        title="Daily snapshot dispatch API",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.service = service

    @app.get("/health")
    def health():
        return {"status": "ok", "utc_now": format_utc(now_utc())}

    @app.get("/sites")
    def list_sites():
        return service.list_sites()

    @app.post("/sites", status_code=201)
    def create_site(payload: SiteCreate):
        try:
            return service.create_site(
                payload.code,
                payload.name,
                payload.timezone,
                payload.window_start,
                payload.window_end,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/sites/{site_id}/window")
    def update_window(site_id: int, payload: WindowUpdate):
        try:
            return service.update_window(
                site_id, payload.window_start, payload.window_end
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/claims")
    def claim(at: str | None = Query(default=None, description="UTC instant override for demos")):
        try:
            instant = parse_utc_instant(at) if at is not None else None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        task = service.claim(instant)
        if task is None:
            raise HTTPException(
                status_code=409,
                detail="no site is currently inside an unclaimed daily window",
            )
        return task

    @app.get("/dispatches")
    def list_dispatches(
        site_id: int | None = None,
        local_date: str | None = Query(default=None, description="YYYY-MM-DD local date"),
    ):
        if local_date is not None:
            try:
                date.fromisoformat(local_date)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="local_date must be YYYY-MM-DD"
                ) from exc
        try:
            return service.list_dispatches(site_id, local_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/sites/{site_id}/schedule")
    def day_schedule(
        site_id: int,
        local_date: str = Query(description="YYYY-MM-DD local date"),
    ):
        try:
            day = date.fromisoformat(local_date)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="local_date must be YYYY-MM-DD"
            ) from exc
        try:
            return service.day_schedule(site_id, day)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return app


app = create_app()
