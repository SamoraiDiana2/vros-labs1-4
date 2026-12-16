import asyncio
import os
import random
import socket
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Generator, Literal

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from psycopg import errors as pg_errors
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Date, SmallInteger, String, create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

# ==========================================
# 0. КОНФІГУРАЦІЯ ВАРІАНТА 21 ТА ЛР4
# ==========================================

HOSTNAME = socket.gethostname()
POD_NAME = os.environ.get("POD_NAME") or HOSTNAME

# Варіант 21: ресурс /shifts, розмір пулу з'єднань 5
DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "5"))
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

# Параметри ЛР4 (варіант 21)
Q_LO = float(os.environ.get("Q_LO", "0.01"))
Q_HI = float(os.environ.get("Q_HI", "0.99"))
POLL_MS = float(os.environ.get("POLL_MS", "50.0"))      # T_poll = 50 мс
LEASE_S = float(os.environ.get("LEASE_S", "15.0"))      # L = 15 с
D3_MODE = os.environ.get("D3_MODE", "subquery").lower() # off | subquery | advisory_lock
D3_ENABLED = os.environ.get("D3_ENABLED", "1") == "1"
ACTIVE_D3 = D3_MODE if D3_ENABLED else "off"

TASKS_SAMPLE_S = float(os.environ.get("TASKS_SAMPLE_S", "5"))
LEASE_REAP = os.environ.get("LEASE_REAP", "1") == "1"
SEED_MAX = 1 << 31

TASK_COLS = (
    "id, record_id, status, seed, attempts, max_attempts, token, lease_until, "
    "worker_id, created_at, started_at, finished_at"
)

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
# 1. КОНФІГУРАЦІЯ БАЗИ ДАНИХ ТА ПУЛУ (5)
# ==========================================

def build_database_url() -> str:
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    host = os.environ.get("DB_HOST", "localhost")
    port = os.environ.get("DB_PORT", "5432")
    db = os.environ.get("POSTGRES_DB", "db")
    user = os.environ.get("POSTGRES_USER", "user")
    password = os.environ.get("POSTGRES_PASSWORD", "pass")
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{db}"


DATABASE_URL = build_database_url()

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
# 2. МОДЕЛІ SQLALCHEMY (/shifts)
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
# 3. СХЕМИ PYDANTIC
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
# 4. МЕТРИКИ PROMETHEUS (Г3 + М4 + ПУЛ + ЛР4)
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

POOL_BUSY = Gauge(
    "db_pool_connections_busy",
    "Зайняті з'єднання пулу",
)

POOL_SIZE = Gauge(
    "db_pool_size",
    "Розмір пулу з'єднань",
)

POOL_WAIT = Histogram(
    "db_pool_wait_seconds",
    "Час очікування з'єднання з пулу, с",
    buckets=G3_BUCKETS_SEC,
)

TARGET_RPS = Gauge(
    "load_target_rps",
    "Задана інтенсивність навантаження на поточній сходинці, зап/с",
)

M4_SHARE = Gauge(
    "http_requests_within_threshold_share",
    "Метрика М4: частка запитів із тривалістю <= поріг за бакетом гістограми Г3",
    ["threshold_ms"],
)

# Метрики ЛР4 (черга задач, Ф1 та Д3)
TASKS_QUEUED = Gauge("tasks_queued", "Задачі у статусі queued")
TASKS_RUNNING = Gauge("tasks_running", "Задачі у статусі running")
TASKS_DONE = Gauge("tasks_done", "Задачі у статусі done")
TASKS_FAILED = Gauge("tasks_failed", "Задачі у статусі failed")

LEASE_REQUEUED = Counter(
    "tasks_lease_requeued_total",
    "Задачі, зняті зі спливлим lease (сценарій Ф1 / відновлення після збою)",
    ["to", "d3_mode"],
)
for _to in ("queued", "failed"):
    LEASE_REQUEUED.labels(_to, ACTIVE_D3).inc(0)

LR4_PARAMS = Gauge(
    "lr4_variant21_config",
    "Параметри ЛР4 для варіанта 21",
    ["q_lo", "q_hi", "poll_ms", "lease_s", "d3_mode"],
)
LR4_PARAMS.labels(str(Q_LO), str(Q_HI), str(POLL_MS), str(LEASE_S), ACTIVE_D3).set(1)

POOL_SIZE.set(DB_POOL_SIZE)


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
        "pod": POD_NAME,
        "pool_size": DB_POOL_SIZE,
        "threshold_ms": threshold_ms,
        "threshold_sec": threshold_sec,
        "within_threshold_requests": int(bucket_hits),
        "total_requests": int(total_hits),
        "share": round(share, 6),
        "share_percent": round(share * 100.0, 2),
    }


# ==========================================
# 5. ФОНОВИЙ ЗБІР ТА REAP ПРОСТРОЧЕНИХ LEASE (Ф1)
# ==========================================

REAP_SQL = text("""
    UPDATE tasks
       SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'queued' END,
           worker_id = NULL,
           lease_until = NULL,
           finished_at = CASE WHEN attempts >= max_attempts THEN now() ELSE finished_at END
     WHERE status = 'running'
       AND lease_until IS NOT NULL
       AND lease_until < now()
    RETURNING id, record_id, attempts, status
""")


def sample_tasks_once() -> None:
    """Повертає задачі зі спливлим lease (L = 15 с) та оновлює лічильники станів черги."""
    with engine.begin() as conn:
        if LEASE_REAP:
            reaped_rows = conn.execute(REAP_SQL).mappings().all()
            for r in reaped_rows:
                LEASE_REQUEUED.labels(r["status"], ACTIVE_D3).inc()

        rows = conn.execute(
            text(
                "SELECT status, count(*) AS n FROM tasks "
                "WHERE status IN ('queued', 'running', 'done', 'failed') GROUP BY status"
            )
        ).mappings().all()

    counts = {r["status"]: r["n"] for r in rows}
    TASKS_QUEUED.set(counts.get("queued", 0))
    TASKS_RUNNING.set(counts.get("running", 0))
    TASKS_DONE.set(counts.get("done", 0))
    TASKS_FAILED.set(counts.get("failed", 0))


async def sample_tasks_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(sample_tasks_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(TASKS_SAMPLE_S)


# ==========================================
# 6. FASTAPI APP, LIFESPAN & MIDDLEWARE
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    sampler = asyncio.create_task(sample_tasks_loop())
    try:
        yield
    finally:
        sampler.cancel()
        try:
            await sampler
        except asyncio.CancelledError:
            pass
        engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    title="Сервіс змін (/shifts)",
    version="2.1.0",
    description=(
        "CRUD-сервіс для ресурсу /shifts (варіант 21, пул БД 5, гістограма Г3, "
        "метрика М4 та черга задач ЛР4: q_lo=0.01, q_hi=0.99, T_poll=50ms, L=15s, Ф1, Д3)."
    ),
)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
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

    resp.headers["X-Instance"] = HOSTNAME
    resp.headers["X-Pod"] = POD_NAME
    return resp


# ==========================================
# 7. ENDPOINTS: /shifts, /tasks (ЛР4), /healthz, /livez, /metrics
# ==========================================

SHIFT_ID = Path(ge=1, le=2**63 - 1)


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


@app.get("/shifts")
def list_shifts(
    department: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    session: Session = Depends(get_session),
):
    if not (1 <= limit <= MAX_LIMIT) or offset < 0:
        raise HTTPException(
            status_code=400,
            detail=f"limit від 1 до {MAX_LIMIT}, offset від нуля",
        )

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


@app.get("/shifts/{id}", response_model=ShiftOut)
def get_shift(id: int = SHIFT_ID, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")
    return shift


@app.put("/shifts/{id}", response_model=ShiftOut)
def update_shift(id: int = SHIFT_ID, body: ShiftIn = ..., session: Session = Depends(get_session)):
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


@app.delete("/shifts/{id}", status_code=204)
def delete_shift(id: int = SHIFT_ID, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")
    session.delete(shift)
    session.commit()


# ------------------------------------------------- ЛР4: задачі обробки (/shifts/{id}/tasks, /tasks)

@app.post("/shifts/{id}/tasks", status_code=202, summary="Створити задачу обробки для чергування")
def create_shift_task(id: int = SHIFT_ID, session: Session = Depends(get_session)):
    shift = session.get(Shift, id)
    if shift is None:
        raise HTTPException(status_code=404, detail="Зміну не знайдено")

    seed = random.randrange(1, SEED_MAX)
    try:
        row = session.execute(
            text(
                f"INSERT INTO tasks (record_id, seed) VALUES (:record_id, :seed) "
                f"RETURNING {TASK_COLS}"
            ),
            {"record_id": id, "seed": seed},
        ).mappings().one()
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if isinstance(exc.orig, pg_errors.ForeignKeyViolation):
            raise HTTPException(status_code=404, detail="Зміну не знайдено")
        raise HTTPException(status_code=400, detail="Помилка цілісності даних")

    data = dict(row)
    data["lr4_config"] = {
        "q_lo": Q_LO,
        "q_hi": Q_HI,
        "poll_ms": POLL_MS,
        "lease_s": LEASE_S,
        "d3_mode": ACTIVE_D3,
    }
    return data


@app.get("/tasks/{id}", summary="Стан задачі, результати (Ф1) та історія спроб")
def get_task(id: int = SHIFT_ID, session: Session = Depends(get_session)):
    task_row = session.execute(
        text(f"SELECT {TASK_COLS} FROM tasks WHERE id = :id"),
        {"id": id},
    ).mappings().first()
    if task_row is None:
        raise HTTPException(status_code=404, detail="Задачу не знайдено")

    results = session.execute(
        text(
            "SELECT id, task_id, token, worker_id, result, created_at "
            "FROM task_results WHERE task_id = :id ORDER BY id"
        ),
        {"id": id},
    ).mappings().all()

    out = dict(task_row)
    out["results"] = [dict(r) for r in results]
    out["results_count"] = len(results)
    out["result"] = dict(results[-1]) if results else None
    return out


@app.get("/tasks", summary="Перелік задач із кількістю результатів та статусом (Ф1 / Д3)")
def list_tasks(
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0, le=2**63 - 1),
    status: Literal["queued", "running", "done", "failed"] | None = None,
    session: Session = Depends(get_session),
):
    where_sql = "WHERE status = :status" if status is not None else ""
    params: dict = {"limit": limit, "offset": offset}
    if status is not None:
        params["status"] = status

    items = session.execute(
        text(
            f"SELECT t.id, t.record_id, t.status, t.seed, t.attempts, t.max_attempts, "
            f"t.token, t.lease_until, t.worker_id, t.created_at, t.started_at, t.finished_at, "
            f"COALESCE(tr.cnt, 0) AS results_count "
            f"FROM tasks t "
            f"LEFT JOIN (SELECT task_id, count(*) AS cnt FROM task_results GROUP BY task_id) tr "
            f"ON tr.task_id = t.id "
            f"{where_sql} "
            f"ORDER BY t.id LIMIT :limit OFFSET :offset"
        ),
        params,
    ).mappings().all()

    total = session.scalar(
        text(f"SELECT count(*) FROM tasks {where_sql}"),
        {"status": status} if status is not None else {},
    )
    return {
        "items": [dict(r) for r in items],
        "total": total,
        "limit": limit,
        "offset": offset,
        "d3_mode": ACTIVE_D3,
        "lease_s": LEASE_S,
        "poll_ms": POLL_MS,
        "q_lo": Q_LO,
        "q_hi": Q_HI,
    }


@app.get("/healthz")
def healthz(session: Session = Depends(get_session)):
    t0 = time.perf_counter()
    try:
        session.execute(select(1))
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={"status": "not ready", "error": str(exc)},
        )
    finally:
        POOL_WAIT.observe(time.perf_counter() - t0)
    return {"status": "ok"}


@app.get("/livez")
async def livez():
    return {"status": "alive"}


@app.get("/metrics")
def metrics_endpoint():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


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