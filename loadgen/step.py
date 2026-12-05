"""Ступінчастий відкритий контур навантаження: прогрів 10 с на 200 rps, далі сходинки
по 20 с від 200 rps з приростом 200 rps (вікно вимірювання — останні 15 с).

Адаптовано під варіант 21 (маршрут /shifts/{id}, шкала бакетів Г3, метрика М4).
Лише стандартна бібліотека.
"""
import sys as _sys

try:
    _sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows: cp1252
except (AttributeError, ValueError):
    pass

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse


def _env(name, default):
    """Профіль за умовою задачі; змінні середовища лишені для конфігурації прогонів."""
    return float(os.environ.get(name, default))


TIMEOUT = _env("STEP_TIMEOUT_S", 5.0)       # таймаут запиту, с; перевищення = відповідь не 2xx
WARMUP_S = _env("STEP_WARMUP_S", 10.0)      # прогрів, с
STEP_S = _env("STEP_DURATION_S", 20.0)      # тривалість сходинки, с
TRANSIENT_S = _env("STEP_TRANSIENT_S", 5.0)  # перехідна частина сходинки, не враховується
MEASURE_S = STEP_S - TRANSIENT_S            # вікно вимірювання сходинки, 15 с
RATE0 = _env("STEP_RATE0", 200.0)           # перша сходинка, rps
RATE_STEP = _env("STEP_RATE_STEP", 200.0)   # приріст інтенсивності на сходинку, rps
WARMUP_RATE = _env("STEP_WARMUP_RATE", RATE0)
MAX_STEPS = int(_env("STEP_MAX_STEPS", 40))
START_DELAY = 3.0
FLUSH_LAG = 0.3                             # затримка закриття секунди, с
CONNS = int(_env("STEP_CONNS", 1500))       # максимум одночасних TCP-зʼєднань генератора

# Шкала бакетів гістограми Г3 (варіант 21) у мілісекундах
G3_BUCKETS_MS = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)


def select_m4_threshold_ms(baseline_p99_ms):
    """Межа бакета Г3 (мс), найближча до p99 на першій сходинці одного екземпляра.
    За рівної відстані вибирається більша межа.
    """
    if baseline_p99_ms is None:
        return None
    return min(G3_BUCKETS_MS, key=lambda b: (abs(b - baseline_p99_ms), -b))


def configure(step_s=None, transient_s=None, rate0=None, rate_step=None,
              warmup_s=None, warmup_rate=None, conns=None, req_per_conn=None):
    """Задає профіль прогону. Викликається оркестратором лабораторної роботи до run().

    Значення дублюються у змінні середовища: робочі процеси генератора на Windows
    породжуються заново (spawn) і читають їх під час повторного імпорту модуля.
    """
    global STEP_S, TRANSIENT_S, MEASURE_S, RATE0, RATE_STEP, WARMUP_S, WARMUP_RATE, CONNS
    pairs = (
        ("STEP_DURATION_S", step_s),
        ("STEP_TRANSIENT_S", transient_s),
        ("STEP_RATE0", rate0),
        ("STEP_RATE_STEP", rate_step),
        ("STEP_WARMUP_S", warmup_s),
        ("STEP_WARMUP_RATE", warmup_rate),
        ("STEP_CONNS", conns),
    )
    for name, value in pairs:
        if value is not None:
            os.environ[name] = str(value)
    STEP_S = _env("STEP_DURATION_S", STEP_S)
    TRANSIENT_S = _env("STEP_TRANSIENT_S", TRANSIENT_S)
    MEASURE_S = STEP_S - TRANSIENT_S
    RATE0 = _env("STEP_RATE0", RATE0)
    RATE_STEP = _env("STEP_RATE_STEP", RATE_STEP)
    WARMUP_S = _env("STEP_WARMUP_S", WARMUP_S)
    WARMUP_RATE = _env("STEP_WARMUP_RATE", RATE0)
    CONNS = int(_env("STEP_CONNS", CONNS))


CRLF = "\r\n"
CRLFB = b"\r\n"

STATUS_TIMEOUT = -1     # запит не вклався в TIMEOUT
STATUS_CONNERR = 0      # помилка зʼєднання


# ---------------------------------------------------------------- клієнт


async def read_response(reader):
    """Читає відповідь HTTP/1.1 і повертає код статусу."""
    line = await reader.readuntil(CRLFB)
    status = int(line.split(b" ")[1])
    clen = 0
    chunked = False
    while True:
        h = await reader.readuntil(CRLFB)
        if h == CRLFB:
            break
        k, _, v = h.partition(b":")
        k = k.lower()
        if k == b"content-length":
            clen = int(v.strip())
        elif k == b"transfer-encoding" and b"chunked" in v.lower():
            chunked = True
    if chunked:
        while True:
            size = int((await reader.readuntil(CRLFB)).split(b";")[0], 16)
            await reader.readexactly(size + 2)
            if size == 0:
                break
    elif clen:
        await reader.readexactly(clen)
    return status


class Connections:
    """Пул keep-alive TCP-зʼєднань генератора навантаження."""

    def __init__(self, host, port, limit=CONNS):
        self.host, self.port = host, port
        self.free = []            # [(reader, writer), ...]
        self.limit = limit
        self.open = 0
        self.opened_total = 0

    async def take(self, budget):
        """Повертає вільне зʼєднання або None, якщо за budget с жодне не звільнилося."""
        deadline = time.perf_counter() + budget
        while True:
            while self.free:
                reader, writer = self.free.pop()
                if not writer.is_closing():
                    return reader, writer
                self.open -= 1
            if self.open < self.limit:
                self.open += 1
                try:
                    reader, writer = await asyncio.open_connection(self.host, self.port)
                except BaseException:
                    self.open -= 1
                    raise
                self.opened_total += 1
                return reader, writer
            if time.perf_counter() >= deadline:
                return None
            await asyncio.sleep(0.005)

    def give(self, reader, writer):
        if writer.is_closing():
            self.open -= 1
            return
        self.free.append((reader, writer))

    def drop(self):
        self.open -= 1

    def close_all(self):
        for _, writer in self.free:
            writer.close()
        self.free.clear()


async def fetch(conns, host, path, target_rps, budget):
    """Один GET у межах budget секунд разом з очікуванням вільного зʼєднання."""
    started = time.perf_counter()
    taken = None
    try:
        taken = await conns.take(budget)
        if taken is None:
            return STATUS_TIMEOUT
        reader, writer = taken
        left = budget - (time.perf_counter() - started)
        if left <= 0:
            writer.close()
            conns.drop()
            return STATUS_TIMEOUT
        req = (
            f"GET {path} HTTP/1.1{CRLF}"
            f"Host: {host}{CRLF}"
            f"X-Target-RPS: {target_rps:.0f}{CRLF}"
            f"{CRLF}"
        ).encode("ascii")
        writer.write(req)
        await writer.drain()
        status = await asyncio.wait_for(read_response(reader), left)
    except asyncio.TimeoutError:
        if taken is not None:
            taken[1].close()
            conns.drop()
        return STATUS_TIMEOUT
    except Exception:
        if taken is not None:
            taken[1].close()
            conns.drop()
        return STATUS_CONNERR
    conns.give(reader, writer)
    return status


# ---------------------------------------------------------------- розклад


def step_rate(s):
    """Задана інтенсивність сходинки s (s = -1 це прогрів)."""
    return WARMUP_RATE if s < 0 else RATE0 + s * RATE_STEP


def step_window(s):
    """Початок і кінець сходинки s у секундах від початку прогону."""
    if s < 0:
        return 0.0, WARMUP_S
    return WARMUP_S + s * STEP_S, WARMUP_S + (s + 1) * STEP_S


# ---------------------------------------------------------------- робочий процес


class Buckets:
    """Посекундні агрегати одного процесу."""

    def __init__(self):
        self.hist = Counter()
        self.sent = defaultdict(int)
        self.c2xx = defaultdict(int)
        self.non2xx = defaultdict(int)
        self.connerr = defaultdict(int)
        self.lat = defaultdict(list)

    def add_sent(self, sec):
        self.sent[sec] += 1

    def add_done(self, sec, status, latency):
        self.hist[status] += 1
        self.lat[sec].append(latency)
        if 200 <= status < 300:
            self.c2xx[sec] += 1
        else:
            self.non2xx[sec] += 1
            if status == STATUS_CONNERR:
                self.connerr[sec] += 1

    def drain(self, upto):
        """Віддає і прибирає всі секунди, менші за upto."""
        secs = {
            s
            for d in (self.sent, self.c2xx, self.non2xx, self.connerr, self.lat)
            for s in d
            if s < upto
        }
        out = []
        for s in sorted(secs):
            out.append(
                (
                    s,
                    self.sent.pop(s, 0),
                    self.c2xx.pop(s, 0),
                    self.non2xx.pop(s, 0),
                    self.connerr.pop(s, 0),
                    self.lat.pop(s, []),
                )
            )
        return out


async def worker_main(a, queue, stop):
    base, path_t, ids, start_wall, widx, nworkers, seed, max_steps, max_rate, conns_share = a
    u = urlparse(base)
    host, port = u.hostname, u.port or 80
    conns = Connections(host, port, conns_share)
    rng = random.Random(seed)
    t0 = time.perf_counter() + (start_wall - time.time())
    buckets = Buckets()
    pending = set()

    def done_cb(task, sched):
        pending.discard(task)
        if task.cancelled():
            return
        try:
            status = task.result()
        except BaseException:
            status = STATUS_CONNERR
        finish = time.perf_counter() - t0
        buckets.add_done(int(finish), status, finish - sched)

    async def flusher():
        while True:
            await asyncio.sleep(0.2)
            now = time.perf_counter() - t0
            for row in buckets.drain(int(now - FLUSH_LAG)):
                queue.put((widx, row))

    flush_task = asyncio.create_task(flusher())
    stopped = False
    for s in range(-1, max_steps):
        if stopped:
            break
        rate = step_rate(s)
        begin, end = step_window(s)
        n = int(round(rate * (end - begin)))
        j = widx
        while j < n:
            if stop.is_set():
                stopped = True
                break
            now = time.perf_counter() - t0
            if begin + j / rate > now:
                await asyncio.sleep(min(begin + j / rate - now, 0.002))
                continue
            while j < n:
                sched = begin + j / rate
                if sched > now:
                    break
                j += nworkers
                buckets.add_sent(int(now))
                path = path_t.format(id=rng.choice(ids)) if ids and "{id}" in path_t else path_t
                budget = TIMEOUT - (now - sched)
                if budget <= 0:
                    buckets.add_done(int(sched + TIMEOUT), STATUS_TIMEOUT, TIMEOUT)
                    continue
                task = asyncio.create_task(fetch(conns, host, path, rate, budget))
                pending.add(task)
                task.add_done_callback(lambda t, sc=sched: done_cb(t, sc))
        if max_rate and s >= 0 and rate >= max_rate:
            break

    if pending:
        await asyncio.wait(pending, timeout=TIMEOUT + 1.0)
    flush_task.cancel()
    for row in buckets.drain(10**9):
        queue.put((widx, row))
    queue.put(
        (
            "conns",
            widx,
            {
                "limit": conns.limit,
                "opened": conns.opened_total,
                "statuses": dict(buckets.hist),
            },
        )
    )
    conns.close_all()


def sharpen_timer():
    """Windows: зменшує стандартний крок таймера (~15,6 мс) до 1 мс на час прогону."""
    try:
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def worker(a, queue, stop):
    sharpen_timer()
    asyncio.run(worker_main(a, queue, stop))


# ---------------------------------------------------------------- батьківський процес


def pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(vals) - 1)
    return (vals[f] + (vals[c] - vals[f]) * (k - f)) * 1000.0


def g3_histogram_counts(lat_sec):
    """Розкладає вибірку тривалостей (у секундах) за кумулятивними бакетами Г3."""
    total = len(lat_sec)
    counts = {}
    for b_ms in G3_BUCKETS_MS:
        thr_sec = b_ms / 1000.0
        counts[b_ms] = sum(1 for x in lat_sec if x <= thr_sec)
    return counts, total


class Collector:
    """Посекундні агрегати всіх процесів."""

    def __init__(self):
        self.rows = defaultdict(
            lambda: {"sent": 0, "c2xx": 0, "non2xx": 0, "connerr": 0, "lat": []}
        )
        self.conns = []

    def absorb(self, queue):
        while True:
            try:
                msg = queue.get_nowait()
            except Exception:
                return
            if msg[0] == "conns":
                self.conns.append(msg[2])
                continue
            _, (sec, sent, c2xx, non2xx, connerr, lat) = msg
            r = self.rows[sec]
            r["sent"] += sent
            r["c2xx"] += c2xx
            r["non2xx"] += non2xx
            r["connerr"] += connerr
            r["lat"].extend(lat)

    def measure(self, s):
        """Вимірювальне вікно сходинки s: останні 15 с, перші 5 с перехідні."""
        begin, end = step_window(s)
        secs = range(int(begin + TRANSIENT_S), int(end))
        achieved = [self.rows[k]["c2xx"] for k in secs]
        lat = [x for k in secs for x in self.rows[k]["lat"]]
        total = sum(self.rows[k]["c2xx"] + self.rows[k]["non2xx"] for k in secs)
        non2xx = sum(self.rows[k]["non2xx"] for k in secs)
        g3_counts, g3_total = g3_histogram_counts(lat)
        return {
            "step": s,
            "target_rps": step_rate(s),
            "window_s": [int(begin + TRANSIENT_S), int(end)],
            "achieved_rps": statistics.fmean(achieved) if achieved else 0.0,
            "achieved_sd": statistics.stdev(achieved) if len(achieved) > 1 else 0.0,
            "sent_rps": statistics.fmean([self.rows[k]["sent"] for k in secs]) if achieved else 0.0,
            "p50_ms": pct(lat, 50),
            "p95_ms": pct(lat, 95),
            "p99_ms": pct(lat, 99),
            "responses": total,
            "non2xx": non2xx,
            "non2xx_share": non2xx / total if total else None,
            "connerr": sum(self.rows[k]["connerr"] for k in secs),
            "g3_buckets_le": g3_counts,
            "g3_total": g3_total,
        }


def _attach_m4_metric(steps, baseline_p99_ms=None):
    """Обчислює метрику М4 для кожної сходинки відносно порога бакета Г3,
    найближчого до p99 на першій сходинці (або переданого baseline_p99_ms).
    """
    if not steps:
        return None, []
    ref_p99 = baseline_p99_ms if baseline_p99_ms is not None else steps[0].get("p99_ms")
    threshold_ms = select_m4_threshold_ms(ref_p99)
    curve = []
    for m in steps:
        g3_total = m.get("g3_total", 0)
        if threshold_ms is not None and g3_total > 0:
            within = m["g3_buckets_le"].get(threshold_ms, 0)
            share = within / g3_total
        else:
            within = 0
            share = None
        m["m4_threshold_ms"] = threshold_ms
        m["m4_within_count"] = within
        m["m4_share"] = round(share, 6) if share is not None else None
        m["m4_share_percent"] = round(share * 100.0, 2) if share is not None else None
        curve.append(
            {
                "step": m["step"],
                "target_rps": m["target_rps"],
                "achieved_rps": round(m["achieved_rps"], 2),
                "m4_share": m["m4_share"],
                "m4_share_percent": m["m4_share_percent"],
            }
        )
    return threshold_ms, curve


def run(base, path_t, ids, out, procs=None, max_rate=None, max_steps=MAX_STEPS, label=None,
        conns=CONNS, baseline_p99_ms=None):
    procs = procs or max(1, (os.cpu_count() or 2) // 2)
    procs = min(procs, conns)
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    stop = ctx.Event()
    start_wall = time.time() + START_DELAY + 0.3 * procs
    shares = [conns // procs + (1 if k < conns % procs else 0) for k in range(procs)]
    args = [
        (base, path_t, ids, start_wall, k, procs, 5000 + k, max_steps, max_rate, shares[k])
        for k in range(procs)
    ]
    workers = [ctx.Process(target=worker, args=(a, queue, stop), daemon=True) for a in args]
    for w in workers:
        w.start()

    col = Collector()
    steps, low_in_row = [], 0
    reason = "max_steps"
    for s in range(max_steps):
        _, end = step_window(s)
        deadline = start_wall + end + FLUSH_LAG + 0.6
        while time.time() < deadline:
            col.absorb(queue)
            time.sleep(0.05)
        col.absorb(queue)
        m = col.measure(s)
        steps.append(m)
        print(
            f"сходинка {s}: задано {m['target_rps']:.0f}, досягнуто {m['achieved_rps']:.1f}"
            f" ±{m['achieved_sd']:.1f}, p99 {m['p99_ms'] and round(m['p99_ms'])} мс,"
            f" не-2xx {m['non2xx_share'] and round(m['non2xx_share'] * 100, 1)} %",
            flush=True,
        )
        low_in_row = low_in_row + 1 if m["achieved_rps"] < 0.9 * m["target_rps"] else 0
        if low_in_row >= 2:
            reason = "two_low_steps"
            break
        if max_rate and m["target_rps"] >= max_rate:
            reason = "generator_limit"
            break

    stop.set()
    until = time.time() + TIMEOUT + 3.0
    while time.time() < until:
        col.absorb(queue)
        time.sleep(0.05)
    for w in workers:
        w.join(timeout=5)
        if w.is_alive():
            w.terminate()
    col.absorb(queue)

    m4_threshold_ms, m4_curve = _attach_m4_metric(steps, baseline_p99_ms=baseline_p99_ms)

    held = [
        m
        for m in steps
        if m["achieved_rps"] >= 0.9 * m["target_rps"] and (m["non2xx_share"] or 0) < 0.01
    ]
    best = (
        max(held, key=lambda m: m["achieved_rps"])
        if held
        else (max(steps, key=lambda m: m["achieved_rps"]) if steps else None)
    )
    peak = max(steps, key=lambda m: m["achieved_rps"]) if steps else None
    last = steps[-1] if steps else None

    summary = {
        "variant": 21,
        "label": label,
        "base": base,
        "path": path_t,
        "procs": procs,
        "profile": {
            "warmup_s": WARMUP_S,
            "warmup_rate": WARMUP_RATE,
            "step_s": STEP_S,
            "rate0": RATE0,
            "rate_step": RATE_STEP,
            "transient_s": TRANSIENT_S,
            "timeout_s": TIMEOUT,
        },
        "connections": {
            "total": conns,
            "per_proc": shares,
            "opened": sum(c["opened"] for c in col.conns),
        },
        "statuses": dict(sum((Counter(c.get("statuses", {})) for c in col.conns), Counter())),
        "max_rate_G": max_rate,
        "stop_reason": reason,
        "steps": steps,
        "m4": {
            "buckets_g3_ms": list(G3_BUCKETS_MS),
            "baseline_p99_ms": (
                baseline_p99_ms
                if baseline_p99_ms is not None
                else (steps[0]["p99_ms"] if steps else None)
            ),
            "threshold_ms": m4_threshold_ms,
            "curve": m4_curve,
        },
        "X": best["achieved_rps"] if best else None,
        "X_sd": best["achieved_sd"] if best else None,
        "X_step": best["step"] if best else None,
        "X_target_rps": best["target_rps"] if best else None,
        "X_p50_ms": best["p50_ms"] if best else None,
        "X_p95_ms": best["p95_ms"] if best else None,
        "X_p99_ms": best["p99_ms"] if best else None,
        "X_non2xx_share": best["non2xx_share"] if best else None,
        "X_held": bool(held),
        "peak_achieved_rps": peak["achieved_rps"] if peak else None,
        "peak_step": peak["step"] if peak else None,
        "last_step_held": bool(last and last["achieved_rps"] >= 0.9 * last["target_rps"]),
        "start_wall": start_wall,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(start_wall)),
    }
    if out:
        save(out, col, summary)
    return summary


def save(out, col, summary):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    with out.with_suffix(".csv").open("w", encoding="utf-8", newline="") as f:
        f.write(
            "t_s,step,target_rps,sent_rps,achieved_rps,c2xx,non2xx,connerr,"
            "p50_ms,p95_ms,p99_ms\n"
        )
        for sec in sorted(col.rows):
            r = col.rows[sec]
            s = step_of(sec)
            p50, p95, p99 = (pct(r["lat"], p) for p in (50, 95, 99))
            f.write(
                f"{sec},{s},{step_rate(s):.0f},{r['sent']},{r['c2xx']},{r['c2xx']},"
                f"{r['non2xx']},{r['connerr']},"
                f"{fmt(p50)},{fmt(p95)},{fmt(p99)}\n"
            )


def fmt(v):
    return "" if v is None else f"{v:.3f}"


def step_of(sec):
    return -1 if sec < WARMUP_S else int((sec - WARMUP_S) // STEP_S)


def default_base():
    """Адреса стенду з .env; 127.0.0.1 замість localhost через IPv4/IPv6."""
    env = Path(__file__).resolve().parent.parent / ".env"
    port = "18080"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("LB_PORT="):
                port = line.split("=", 1)[1].strip()
    return "http://127.0.0.1:" + port


if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--base", default=default_base())
    ap.add_argument("--path", default="/shifts/{id}")
    ap.add_argument("--ids", default=str(Path(__file__).with_name("ids.json")))
    ap.add_argument("--out", help="префікс файлів результату без розширення")
    ap.add_argument("--procs", type=int, default=None)
    ap.add_argument(
        "--max-rate",
        type=float,
        default=None,
        help="межа генератора G: прогін завершується після сходинки з такою заданою",
    )
    ap.add_argument("--max-steps", type=int, default=MAX_STEPS)
    ap.add_argument(
        "--conns",
        type=int,
        default=CONNS,
        help="максимум keep-alive зʼєднань генератора",
    )
    ap.add_argument(
        "--baseline-p99-ms",
        type=float,
        default=None,
        help="еталонний p99 (мс) з першої сходинки прогону на 1 екземплярі для порога М4",
    )
    ap.add_argument("--label")
    a = ap.parse_args()
    ids_file = Path(a.ids)
    ids = json.loads(ids_file.read_text()) if ("{id}" in a.path and ids_file.exists()) else []
    s = run(
        a.base,
        a.path,
        ids,
        a.out,
        a.procs,
        a.max_rate,
        a.max_steps,
        a.label,
        a.conns,
        a.baseline_p99_ms,
    )
    print(json.dumps({k: v for k, v in s.items() if k != "steps"}, indent=2, ensure_ascii=False))