"""Доступ до Prometheus, оцінка квантиля за гістограмою Г3 та розрахунок метрики М4 (варіант 21).
Лише стандартна бібліотека.
"""
import sys as _sys

try:
    _sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows: cp1252
except (AttributeError, ValueError):
    pass

import argparse
import json
import math
import urllib.parse
import urllib.request
from pathlib import Path

TIMEOUT = 30.0

# Набір бакетів гістограми Г3 (варіант 21) у мілісекундах та секундах
G3_BUCKETS_MS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)
G3_BUCKETS_S = tuple(ms / 1000.0 for ms in G3_BUCKETS_MS)

# Фільтр робочих маршрутів сервісу (без /metrics, /livez, /healthz)
WORKLOAD_GROUPING = '{path=~"/shifts.*"}'


def default_url():
    """Адреса Prometheus з .env."""
    env = Path(__file__).resolve().parent.parent / ".env"
    port = "19090"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("PROM_PORT="):
                port = line.split("=", 1)[1].strip()
    return "http://127.0.0.1:" + port

def k8s_url():
    """Адреса Prometheus у кластері k3d (ЛР3, ЛР4): порт хоста 9090 з умови, у .env —
    K8S_PROM_PORT. Окремо від PROM_PORT стенду Compose (ЛР1, ЛР2)."""
    env = Path(__file__).resolve().parent.parent / ".env"
    port = "9090"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("K8S_PROM_PORT="):
                port = line.split("=", 1)[1].strip()
    return "http://127.0.0.1:" + port

def api(url, path, **params):
    q = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"{url}/api/v1/{path}?{q}", timeout=TIMEOUT) as r:
        body = json.load(r)
    if body.get("status") != "success":
        raise RuntimeError(body)
    return body["data"]


def query(url, expr, at):
    """Миттєвий запит у момент at (unix-час). Повертає [(labels, value)]."""
    data = api(url, "query", query=expr, time=f"{at:.3f}")
    return [(r["metric"], float(r["value"][1])) for r in data["result"]]


def query_range(url, expr, start, end, step=5.0):
    """Запит на відрізку. Повертає [(labels, [(t, value)])]."""
    data = api(
        url,
        "query_range",
        query=expr,
        start=f"{start:.3f}",
        end=f"{end:.3f}",
        step=f"{step:g}",
    )
    return [
        (r["metric"], [(float(t), float(v)) for t, v in r["values"]])
        for r in data["result"]
    ]


def scalar(url, expr, at, default=None):
    """Єдине значення миттєвого запиту; default, якщо ряду немає."""
    res = query(url, expr, at)
    return res[0][1] if res else default


# ---------------------------------------------------------------- квантиль за гістограмою


def buckets_at(url, metric, at, grouping=WORKLOAD_GROUPING):
    """Накопичені лічильники бакетів, просумовані по всіх екземплярах: {le: c}."""
    expr = f"sum by (le) ({metric}_bucket{grouping})"
    return {m["le"]: v for m, v in query(url, expr, at)}


def bucket_increments(url, metric, start, end, grouping=WORKLOAD_GROUPING):
    """Приріст лічильників бакетів за відрізок: [(межа або inf, приріст)] за зростанням."""
    a = buckets_at(url, metric, start, grouping)
    b = buckets_at(url, metric, end, grouping)
    out = []
    for le in set(a) | set(b):
        out.append((float(le), b.get(le, 0.0) - a.get(le, 0.0)))
    out.sort(key=lambda x: x[0])
    return out


def quantile_from_buckets(cum, q=0.99):
    """Оцінка квантиля за гістограмою.

    cum: [(верхня межа, накопичена кількість)] за зростанням, остання межа inf.
    Повертає dict з оцінкою, межами бакета, похибкою і ознакою виходу за останню межу.
    """
    cum = [(b, c) for b, c in cum]
    if not cum:
        return None
    n = cum[-1][1]
    if n <= 0:
        return None
    r = q * n
    finite = [(b, c) for b, c in cum if b != float("inf")]
    b_prev, c_prev = 0.0, 0.0
    for b_i, c_i in finite:
        if c_prev < r <= c_i:
            width = b_i - b_prev
            est = b_prev + width * (r - c_prev) / (c_i - c_prev) if c_i > c_prev else b_i
            return {
                "q": q,
                "n": n,
                "rank": r,
                "value_s": est,
                "value_ms": est * 1000.0,
                "bucket": [b_prev, b_i],
                "max_error_s": width,
                "beyond_last": False,
            }
        b_prev, c_prev = b_i, c_i
    b_k = finite[-1][0] if finite else 0.0
    return {
        "q": q,
        "n": n,
        "rank": r,
        "value_s": b_k,
        "value_ms": b_k * 1000.0,
        "bucket": [b_k, float("inf")],
        "max_error_s": None,
        "beyond_last": True,
        "label": f"> {b_k}",
    }


def server_quantile(url, metric, start, end, q=0.99, grouping=WORKLOAD_GROUPING):
    """p-квантиль сервера на відрізку за приростами бакетів усіх екземплярів."""
    return quantile_from_buckets(bucket_increments(url, metric, start, end, grouping), q)


# ---------------------------------------------------------------- метрика М4 (варіант 21)


def select_m4_threshold_s(baseline_p99_ms):
    """Вибирає межу бакета Г3 (у секундах), найближчу до p99 сервера на першій
    сходинці прогону на одному екземплярі. За рівної відстані — більшу межу.
    """
    best_ms = min(G3_BUCKETS_MS, key=lambda b: (abs(b - baseline_p99_ms), -b))
    return best_ms / 1000.0


def m4_from_buckets(cum, threshold_s):
    """Обчислює метрику М4 за приростами бакетів cum = [(le, count)] для порога threshold_s.

    Повертає словник з часткою запитів <= threshold_s, чисельником і знаменником.
    """
    if not cum:
        return None
    total = cum[-1][1]
    if total <= 0:
        return {
            "threshold_s": threshold_s,
            "threshold_ms": round(threshold_s * 1000.0, 3),
            "within_threshold": 0.0,
            "total": 0.0,
            "share": None,
            "share_percent": None,
        }

    within = None
    for b_i, c_i in cum:
        if math.isclose(b_i, threshold_s, rel_tol=1e-9, abs_tol=1e-9):
            within = c_i
            break
    if within is None:
        raise ValueError(f"Поріг {threshold_s} с відсутній серед бакетів гістограми")

    share = max(0.0, min(1.0, within / total))
    return {
        "threshold_s": threshold_s,
        "threshold_ms": round(threshold_s * 1000.0, 3),
        "within_threshold": within,
        "total": total,
        "share": round(share, 6),
        "share_percent": round(share * 100.0, 2),
    }


def server_m4(url, metric, start, end, threshold_s, grouping=WORKLOAD_GROUPING):
    """Метрика М4 сервера на відрізку [start, end] за бакетом threshold_s."""
    cum = bucket_increments(url, metric, start, end, grouping)
    return m4_from_buckets(cum, threshold_s)


def m4_curve_for_steps(
    url,
    start_wall,
    steps,
    baseline_p99_ms=None,
    metric="http_requests_duration_seconds",
    grouping=WORKLOAD_GROUPING,
):
    """Будує залежність метрики М4 від заданої інтенсивності (target_rps) по сходинках.

    Якщо baseline_p99_ms не передано, береться p99 сервера на першій сходинці (step 0).
    """
    if not steps:
        return {"baseline_p99_ms": baseline_p99_ms, "threshold_ms": None, "points": []}

    if baseline_p99_ms is None:
        w0_start, w0_end = steps[0]["window_s"]
        q0 = server_quantile(
            url, metric, start_wall + w0_start, start_wall + w0_end, q=0.99, grouping=grouping
        )
        if q0 is None:
            raise RuntimeError("Не вдалося оцінити p99 сервера на першій сходинці")
        baseline_p99_ms = q0["value_ms"]

    threshold_s = select_m4_threshold_s(baseline_p99_ms)
    points = []
    for st in steps:
        win_start, win_end = st["window_s"]
        m4 = server_m4(
            url,
            metric,
            start_wall + win_start,
            start_wall + win_end,
            threshold_s,
            grouping=grouping,
        )
        points.append(
            {
                "step": st["step"],
                "target_rps": st["target_rps"],
                "achieved_rps": st.get("achieved_rps"),
                "m4_share": m4["share"] if m4 else None,
                "m4_share_percent": m4["share_percent"] if m4 else None,
                "within_threshold": m4["within_threshold"] if m4 else 0,
                "total": m4["total"] if m4 else 0,
            }
        )

    return {
        "metric": "M4",
        "buckets_g3_ms": list(G3_BUCKETS_MS),
        "baseline_p99_ms": round(baseline_p99_ms, 3),
        "threshold_s": threshold_s,
        "threshold_ms": round(threshold_s * 1000.0, 3),
        "points": points,
    }


# ---------------------------------------------------------------- вивантаження рядів

SERIES = {
    # на екземпляр
    "rps": 'sum by (instance) (rate(http_requests_total{code=~"2..",path=~"/shifts.*"}[15s]))',
    "cpu": 'rate(process_cpu_seconds_total[15s])',
    "in_flight": "http_requests_in_progress",
    "target_rps": "load_target_rps",
    # сумарно по стенду
    "rps_total": 'sum(rate(http_requests_total{path=~"/shifts.*"}[15s]))',
    "rps_2xx_total": 'sum(rate(http_requests_total{code=~"2..",path=~"/shifts.*"}[15s]))',
    "cpu_total": "sum(rate(process_cpu_seconds_total[15s]))",
    "in_flight_total": "sum(http_requests_in_progress)",
    # накопичені лічильники бакетів Г3 (для p99 і метрики М4)
    "dur_buckets": 'sum by (le) (http_requests_duration_seconds_bucket{path=~"/shifts.*"})',
}


def dump(url, start, end, step=5.0, exprs=None):
    """Вивантажує іменовані ряди на відрізку в структуру для діаграм."""
    exprs = exprs or SERIES
    out = {"url": url, "start": start, "end": end, "step": step, "series": {}}
    for name, expr in exprs.items():
        out["series"][name] = [
            {"labels": m, "values": vals}
            for m, vals in query_range(url, expr, start, end, step)
        ]
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--url", default=default_url())
    ap.add_argument("--start", type=float, required=True, help="unix-час початку")
    ap.add_argument("--end", type=float, required=True)
    ap.add_argument("--step", type=float, default=5.0)
    ap.add_argument(
        "--step-json",
        default=None,
        help="шлях до .json результату step.py для побудови кривої М4 по сходинках",
    )
    ap.add_argument(
        "--baseline-p99-ms",
        type=float,
        default=None,
        help="p99 сервера (мс) на першій сходинці одного екземпляра для порога М4",
    )
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    data = dump(a.url, a.start, a.end, a.step)
    if a.step_json:
        step_res = json.loads(Path(a.step_json).read_text(encoding="utf-8"))
        data["m4"] = m4_curve_for_steps(
            a.url,
            step_res["start_wall"],
            step_res["steps"],
            baseline_p99_ms=a.baseline_p99_ms,
        )

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{sum(len(v) for v in data['series'].values())} рядів -> {a.out}")