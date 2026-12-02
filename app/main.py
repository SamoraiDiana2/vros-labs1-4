import os
import socket
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Generator

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Date, SmallInteger, String, create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

# ==========================================
# 0. КОНФІГУРАЦІЯ ВАРІАНТА 21
# ==========================================

DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "5"))
POD = os.environ.get("POD_NAME") or socket.gethostname()

# Набір бакетів гістограми Г3 у мілісекундах та секундах
G3_BUCKETS_MS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)
G3_BUCKETS_SEC = tuple(ms / 1000.0 for ms in G3_BUCKETS_MS)


def select_m4_threshold_sec(baseline_p99_ms: float) -> float:
    """Вибирає межу бакета Г3 (у секундах), найближчу до baseline_p99_ms.
    За рівної відстані вибирається більша межа.
    """
    best_ms = min(
        G3_BUCKETS_MS,
        key=lambda b: (abs(b - baseline_p99_ms), -b),
    )
    return best_ms / 1000.0


# ==========================================
# 1. DATABASE CONFIGURATION
# ==========================================

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql+psycopg://user:pass@localhost:5432/db",
)

engine = create_engine(
    DATABASE_URL,
    pool_size=DB_POOL_SIZE,
    max_overflow=0,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def get_session() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session


# ==========================================
# 2. SQLALCHEMY MODELS
# ==========================================

class Base(DeclarativeBase):
    pass


class Shift(Base):
    __tablename__ = "shifts"

    id: Mapped[int] = mapped_column(primary_key=True)
    doctor: Mapped[str] = mapped_column(String(64))
    department: Mapped[str] = mapped_column(String(64), index=True)
    shift_date: Mapped[date] = mapped_column(Date)
    beginning_time: Mapped[str] = mapped_column(String(8))
    duration_hours: Mapped[int] = mapped_column(SmallInteger)
    shift_type: Mapped[str] = mapped_column(String(64))


# ==========================================
# 3. PYDANTIC SCHEMAS
# ==========================================

class ShiftIn(BaseModel):
    doctor: str = Field(..., min_length=3, max_length=64)
    department: str = Field(..., min_length=3, max_length=64)
    shift_date: date
    beginning_time: str = Field(..., min_length=4, max_length=8)
    duration_hours: int
    shift_type: str = Field(..., min_length=3, max_length=64)

    @field_validator("duration_hours")
    @classmethod
    def duration_hours_in_range(cls, v: int) -> int:
        if not (4 <= v <= 24):
            raise ValueError("очікується від 4 до 24")
        return v


class ShiftOut(ShiftIn):
    model_config = ConfigDict(from_attributes=True)

    id: int


# ==========================================
# 4. PROMETHEUS METRICS (Г3 + М4)
# ==========================================

REQS = Counter(
    "http_requests_total",
    "Загальна кількість HTTP-запитів",
    ["method", "path", "code"],
)

LAT = Histogram(
    "http_requests_duration_seconds",
    "Тривалість обробки HTTP-запитів (гістограма Г3)",
    ["path"],
    buckets=G3_BUCKETS_SEC,
)

INPROG = Gauge(
    "http_requests_in_progress",
    "Кількість запитів у процесі обробки",
)

# Допоміжні метрики для відстеження заданої інтенсивності та частки М4 у Prometheus
TARGET_RPS = Gauge(
    "load_target_rps",
    "Задана інтенсивність навантаження на поточній сходинці, зап/с",
)

M4_SHARE = Gauge(
    "http_requests_within_threshold_share",
    "Метрика М4: частка запитів із тривалістю <= поріг за бакетом гістограми Г3",
    ["threshold_ms"],
)


def compute_m4_from_histogram(threshold_sec: float, path_filter: str | None = None) -> dict:
    """Обчислює метрику М4 безпосередньо за лічильниками бакетів гістограми LAT."""
    le_label = f"{threshold_sec:g}"
    bucket_hits = 0.0
    total_hits = 0.0

    for metric in LAT.collect():
        for sample in metric.samples:
            sample_path = sample.labels.get("path")
            if sample_path in ("/metrics", "/metrics/m4", "/livez", "/healthz"):
                continue
            if path_filter is not None and sample_path != path_filter:
                continue

            if sample.name.endswith("_bucket") and sample.labels.get("le") == le_label:
                bucket_hits += sample.value
            elif sample.name.endswith("_count"):
                total_hits += sample.value

    share = (bucket_hits / total_hits) if total_hits > 0 else 0.0
    threshold_ms = round(threshold_sec * 1000, 3)
    M4_SHARE.labels(threshold_ms=f"{threshold_ms:g}").set(share)

    return {
        "metric": "M4",
        "pod": POD,
        "pool_size": DB_POOL_SIZE,
        "threshold_ms": threshold_ms,
        "threshold_sec": threshold_sec,
        "within_threshold_requests": int(bucket_hits),
        "total_requests": int(total_hits),
        "share": round(share, 6),
        "share_percent": round(share * 100.0, 2),
    }


# ==========================================
# 5. FASTAPI APP, LIFESPAN & MIDDLEWARE
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    engine.dispose()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    # Якщо генератор навантаження передає поточну інтенсивність сходинки у заголовку
    rps_hdr = request.headers.get("X-Target-RPS")
    if rps_hdr is not None:
        try:
            TARGET_RPS.set(float(rps_hdr))
        except ValueError:
            pass

    INPROG.inc()
    t0 = time.perf_counter()
    code = 500
    try:
        resp = await call_next(request)
        code = resp.status_code
    except Exception:
        resp = JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    finally:
        elapsed = time.perf_counter() - t0
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        LAT.labels(path=path).observe(elapsed)
        REQS.labels(method=request.method, path=path, code=str(code)).inc()
        INPROG.dec()

    resp.headers["X-Pod"] = POD
    return resp


# ==========================================
# 6. CRUD & HEALTH / METRICS ENDPOINTS
# ==========================================

# 1. POST /shifts — створення (201 / 400)
@app.post("/shifts", response_model=ShiftOut, status_code=201)
def create_shift(body: ShiftIn, session: Session = Depends(get_session)):
    shift = Shift(**body.model_dump())
    session.add(shift)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if isinstance(exc.orig, UniqueViolation):
            raise HTTPException(status_code=400, detail="код уже існує")
        raise HTTPException(status_code=400, detail="Помилка цілісності даних")
    session.refresh(shift)
    return shift


# 2. GET /shifts — перелік із пагінацією та фільтрацією (200 / 400)
@app.get("/shifts")
def list_shifts(
    department: str | None = None,
    limit: int = 50,
    offset: int = 0,
    session: Session = Depends(get_session),
):
    if not (1 <= limit <= 200) or offset < 0:
        raise HTTPException(status_code=400, detail="limit від 1 до 200, offset від нуля")

    stat = select(Shift)
    if department:
        stat = stat.where(Shift.department == department)

    total = session.scalar(select(func.count()).select_from(stat.subquery()))
    rows = session.scalars(
        stat.order_by(Shift.id).limit(limit).offset(offset)
    ).all()

    return {
        "items": [ShiftOut.model_validate(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


# 3. GET /shifts/{id} — отримати один запис (200 / 404)
@app.get("/shifts/{id}", response_model=ShiftOut)
def get_shift(id: int, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")
    return shift


# 4. PUT /shifts/{id} — повна заміна запису (200 / 404 / 400)
@app.put("/shifts/{id}", response_model=ShiftOut)
def update_shift(id: int, body: ShiftIn, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")

    for key, value in body.model_dump().items():
        setattr(shift, key, value)

    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if isinstance(exc.orig, UniqueViolation):
            raise HTTPException(status_code=400, detail="код уже існує")
        raise HTTPException(status_code=400, detail="Помилка цілісності даних")

    session.refresh(shift)
    return shift


# 5. DELETE /shifts/{id} — видалення (204 / 404)
@app.delete("/shifts/{id}", status_code=204)
def delete_shift(id: int, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")
    session.delete(shift)
    session.commit()


# 6. GET /healthz — перевірка готовності сервісу (200 / 503)
@app.get("/healthz")
def healthz(session: Session = Depends(get_session)):
    try:
        session.execute(select(1))
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={"status": "not ready", "error": str(exc)},
        )
    return {"status": "ok"}


# 7. GET /livez — перевірка життєздатності процесу (200)
@app.get("/livez")
async def livez():
    return {"status": "alive"}


# 8. GET /metrics — експорт метрик Prometheus
@app.get("/metrics")
def metrics_endpoint():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# 9. GET /metrics/m4 — розрахунок метрики М4 варіанта 21 за лічильником бакета Г3
@app.get("/metrics/m4")
def metric_m4_endpoint(
    baseline_p99_ms: float = Query(
        ...,
        gt=0,
        description="p99 сервера (мс) на першій сходинці прогону на одному екземплярі",
    ),
    target_rps: float | None = Query(
        None,
        gt=0,
        description="Задана інтенсивність навантаження для поточної сходинки, зап/с",
    ),
    path: str | None = Query(
        None,
        description="Фільтр за шаблоном маршруту (наприклад, /shifts або /shifts/{id})",
    ),
):
    if target_rps is not None:
        TARGET_RPS.set(target_rps)
    threshold_sec = select_m4_threshold_sec(baseline_p99_ms)
    res = compute_m4_from_histogram(threshold_sec, path_filter=path)
    res["baseline_p99_ms"] = baseline_p99_ms
    res["target_rps"] = target_rps
    return res
