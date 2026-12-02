"""Діаграми звіту лабораторної роботи 2 (кроки 8, 10, 11) за файлами results/lab2.
Адаптовано під варіант 21 (шкала гістограми Г3 та метрика М4).

Потрібен matplotlib: pip install -r requirements-dev.txt
"""
import sys as _sys

try:
    _sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows: cp1252
except (AttributeError, ValueError):
    pass

import argparse
import csv
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys_path = Path(__file__).resolve().parent.parent
if str(sys_path) not in _sys.path:
    _sys.path.insert(0, str(sys_path))

from loadgen import step, usl  # noqa: E402
from loadgen.prom import (  # noqa: E402
    G3_BUCKETS_MS,
    m4_from_buckets,
    quantile_from_buckets,
    select_m4_threshold_s,
)

WINDOW = 15.0   # вікно p99 сервера, с
EVERY = 5.0     # оновлення p99 сервера, с


# ---------------------------------------------------------------- читання даних


def load_run(d, name):
    run = json.loads((d / f"{name}.json").read_text(encoding="utf-8"))
    rows = []
    with (d / f"{name}.csv").open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append(
                {k: (float(v) if v not in ("", None) else None) for k, v in r.items()}
            )
    prom_file = d / f"{name}_prom.json"
    series = json.loads(prom_file.read_text(encoding="utf-8")) if prom_file.exists() else None
    return run, rows, series


def series_by_instance(series, name):
    """[(імʼя екземпляра, [(t_rel, value)])] для ряду з мітками на екземпляр."""
    if not series or name not in series["series"]:
        return []
    out = []
    for s in series["series"][name]:
        label = s["labels"].get("instance", "?")
        vals = s["values"]
        if max((v for _, v in vals), default=0.0) <= 0.0:
            continue
        out.append((label, vals))
    return sorted(out)


def bucket_table(series, name):
    """{t: [(межа, накопичена кількість)]} з ряду bucket."""
    if not series or name not in series["series"]:
        return {}
    table = {}
    for s in series["series"][name]:
        le = float(s["labels"]["le"])
        for t, v in s["values"]:
            table.setdefault(t, []).append((le, v))
    return {t: sorted(v) for t, v in table.items()}


def window_bucket_increments(series, name, t_start, t_end):
    """Приріст лічильників бакетів на відрізку [t_start, t_end] за серією dur_buckets."""
    table = bucket_table(series, name)
    ts = sorted(table)
    if not ts:
        return []
    a = min(ts, key=lambda x: abs(x - t_start))
    b = min(ts, key=lambda x: abs(x - t_end))
    if b <= a:
        return []
    da, db = dict(table[a]), dict(table[b])
    return sorted((le, db.get(le, 0.0) - da.get(le, 0.0)) for le in set(da) | set(db))


def sliding_server_p99(series, name, start_wall, q=0.99):
    """p99 сервера на вікні WINDOW з оновленням EVERY, за приростами бакетів."""
    table = bucket_table(series, name)
    ts = sorted(table)
    if not ts:
        return [], []
    xs, ys = [], []
    t = ts[0] + WINDOW
    while t <= ts[-1]:
        a = min(ts, key=lambda x: abs(x - (t - WINDOW)))
        b = min(ts, key=lambda x: abs(x - t))
        da, db = dict(table[a]), dict(table[b])
        inc = sorted((le, db.get(le, 0.0) - da.get(le, 0.0)) for le in set(da) | set(db))
        est = quantile_from_buckets(inc, q)
        if est:
            xs.append(b - start_wall)
            ys.append(est["value_s"] * 1000.0)
        t += EVERY
    return xs, ys


def step_bands(ax, run):
    """Межі сходинок на часовій осі."""
    for s in range(-1, len(run["steps"])):
        begin, _ = step.step_window(s)
        ax.axvline(begin, color="0.85", lw=0.8, zorder=0)


# ---------------------------------------------------------------- діаграми кроку 8


def chart_rates(d, name, run, rows, out):
    fig, ax = plt.subplots(figsize=(9, 3.6))
    t = [r["t_s"] for r in rows]
    ax.plot(t, [r["target_rps"] for r in rows], label="задана", color="tab:gray", ls="--")
    ax.plot(t, [r["achieved_rps"] for r in rows], label="досягнута", color="tab:blue")
    ax.plot(t, [r["sent_rps"] for r in rows], label="надіслана", color="tab:orange", lw=0.8)
    step_bands(ax, run)
    ax.set_xlabel("час прогону, с")
    ax.set_ylabel("запитів за секунду")
    ax.set_title(f"{name}: задана і досягнута інтенсивність")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(alpha=0.3)
    save(fig, out)


def chart_p99(d, name, run, rows, series, out):
    fig, ax = plt.subplots(figsize=(9, 3.6))
    t = [r["t_s"] for r in rows]
    ax.plot(t, [r["p99_ms"] for r in rows], label="p99 клієнта", color="tab:red")
    xs, ys = sliding_server_p99(series, "dur_buckets", run["start_wall"])
    if xs:
        ax.plot(xs, ys, label="p99 сервера, вікно 15 с кожні 5 с", color="tab:green")
    step_bands(ax, run)
    ax.set_yscale("log")
    ax.set_xlabel("час прогону, с")
    ax.set_ylabel("мс (логарифмічна шкала)")
    ax.set_title(f"{name}: p99 клієнта і p99 сервера")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(alpha=0.3, which="both")
    save(fig, out)


def chart_instances(d, name, run, series, out):
    fig, axes = plt.subplots(3, 1, figsize=(9, 8), sharex=True)
    specs = [
        ("rps", "запитів за секунду", "кількість запитів за секунду"),
        ("cpu", "ядер", "використання CPU"),
        ("in_flight", "запитів", "кількість запитів в обробці"),
    ]
    t0 = run["start_wall"]
    for ax, (key, ylabel, title) in zip(axes, specs):
        for label, vals in series_by_instance(series, key):
            ax.plot([t - t0 for t, _ in vals], [v for _, v in vals], lw=1.0, label=label)
        ax.set_ylabel(ylabel)
        ax.set_title(f"{name}: {title} на кожному екземплярі", fontsize=10)
        ax.grid(alpha=0.3)
        ax.legend(fontsize=7, ncol=2)
    axes[-1].set_xlabel("час прогону, с")
    save(fig, out)


# ---------------------------------------------------------------- діаграма кроку 10


def chart_usl(points, excluded, res, out):
    fig, ax = plt.subplots(figsize=(7, 4.4))
    ns = sorted(points)
    ax.errorbar(
        ns,
        [points[n][0] for n in ns],
        yerr=[points[n][1] for n in ns],
        fmt="o",
        color="tab:blue",
        capsize=4,
        label="виміряна X(N) з розкидом",
    )
    for n in excluded:
        if n in points:
            ax.annotate(
                "обмежено\nгенератором",
                (n, points[n][0]),
                textcoords="offset points",
                xytext=(6, -22),
                fontsize=7,
                color="tab:red",
            )
    grid = [1 + i * 0.05 for i in range(int((max(ns) - 1) / 0.05) + 1)]
    lam, sg, kp = res["lambda"], res["sigma"], res["kappa"]
    ax.plot(
        grid,
        [usl.model(x, lam, sg, kp) for x in grid],
        color="tab:green",
        label=f"закон: sigma = {sg:.4f}, kappa = {kp:.4f}",
    )
    ax.plot(grid, [lam * x for x in grid], color="tab:gray", ls="--", label="λN")
    if res.get("N_star") and res["N_star"] <= max(ns) + 2:
        ax.axvline(
            res["N_star"],
            color="tab:orange",
            ls=":",
            label=f"N* = {res['N_star']:.2f}",
        )
    ax.set_xlabel("кількість екземплярів N")
    ax.set_ylabel("пропускна здатність X(N), rps")
    ax.set_title("Пропускна здатність і універсальний закон масштабованості")
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)
    save(fig, out)


# ---------------------------------------------------------------- діаграма кроку 11 (М4)


def resolve_m4_threshold_s(loaded, baseline_p99_ms=None):
    """Визначає поріг М4 (у секундах): межу бакета Г3, найближчу до p99 сервера
    на першій сходинці прогону на одному екземплярі (N1); за рівної відстані — більшу межу.
    """
    if baseline_p99_ms is not None:
        return select_m4_threshold_s(baseline_p99_ms), baseline_p99_ms

    ref_key = "N1" if "N1" in loaded else sorted(loaded)[0]
    run, _, series = loaded[ref_key]

    # 1. Якщо p99 першої сходинки вже збережено в prom_steps або m4
    if isinstance(run.get("m4"), dict) and run["m4"].get("baseline_p99_ms") is not None:
        p99_ms = float(run["m4"]["baseline_p99_ms"])
        return select_m4_threshold_s(p99_ms), p99_ms

    prom_steps = {p["step"]: p for p in run.get("prom_steps", [])}
    if 0 in prom_steps:
        srv_q = prom_steps[0].get("server_p99") or prom_steps[0].get("p99")
        if isinstance(srv_q, dict) and srv_q.get("value_s") is not None:
            p99_ms = float(srv_q["value_s"]) * 1000.0
            return select_m4_threshold_s(p99_ms), p99_ms

    # 2. Інакше оцінюємо p99 сервера з dur_buckets на вікні першої сходинки (step 0)
    if series and run.get("steps"):
        w0_start, w0_end = run["steps"][0]["window_s"]
        inc = window_bucket_increments(
            series,
            "dur_buckets",
            run["start_wall"] + w0_start,
            run["start_wall"] + w0_end,
        )
        est = quantile_from_buckets(inc, 0.99)
        if est and est.get("value_s") is not None:
            p99_ms = est["value_s"] * 1000.0
            return select_m4_threshold_s(p99_ms), p99_ms

    # 3. Запасний варіант: p99 клієнта на першій сходинці
    if run.get("steps") and run["steps"][0].get("p99_ms") is not None:
        p99_ms = float(run["steps"][0]["p99_ms"])
        return select_m4_threshold_s(p99_ms), p99_ms

    return None, None


def extract_m4_series(run, series, threshold_s):
    """Повертає (xs_target_rps, ys_share_percent) для одного прогону за порогом threshold_s."""
    threshold_ms = int(round(threshold_s * 1000.0))
    prom_steps = {p["step"]: p for p in run.get("prom_steps", [])}
    xs, ys = [], []

    for m in run.get("steps", []):
        s = m["step"]
        target = m["target_rps"]
        share = None

        # 1. Готове значення у prom_steps
        if s in prom_steps:
            ps = prom_steps[s]
            if (
                ps.get("m4_share") is not None
                and math.isclose(ps.get("m4_threshold_s", threshold_s), threshold_s, rel_tol=1e-6)
            ):
                share = float(ps["m4_share"])
            elif isinstance(ps.get("m4"), dict) and ps["m4"].get("share") is not None:
                share = float(ps["m4"]["share"])
            elif ps.get("dur_buckets"):
                res = m4_from_buckets(ps["dur_buckets"], threshold_s)
                if res and res["share"] is not None:
                    share = res["share"]

        # 2. Розрахунок з <name>_prom.json за приростами лічильників бакетів Г3
        if share is None and series:
            w_start, w_end = m["window_s"]
            inc = window_bucket_increments(
                series,
                "dur_buckets",
                run["start_wall"] + w_start,
                run["start_wall"] + w_end,
            )
            if inc:
                res = m4_from_buckets(inc, threshold_s)
                if res and res["share"] is not None:
                    share = res["share"]

        # 3. Запасний варіант: клієнтські бакети Г3 з step.py
        if share is None and m.get("g3_buckets_le") and m.get("g3_total"):
            g3 = m["g3_buckets_le"]
            within = g3.get(threshold_ms, g3.get(str(threshold_ms)))
            if within is not None and m["g3_total"] > 0:
                share = float(within) / float(m["g3_total"])

        if share is not None:
            xs.append(target)
            ys.append(share * 100.0)

    return xs, ys


def chart_m4(loaded, out, baseline_p99_ms=None):
    """Метрика М4 (варіант 21): залежність частки запитів із тривалістю обробки,
    не більшою за поріг бакета Г3, від заданої інтенсивності.
    """
    threshold_s, ref_p99_ms = resolve_m4_threshold_s(loaded, baseline_p99_ms=baseline_p99_ms)
    if threshold_s is None:
        print("пропущено M4: не вдалося визначити поріг бакета Г3")
        return None

    threshold_ms = int(round(threshold_s * 1000.0))
    fig, ax = plt.subplots(figsize=(8.2, 4.4))
    summary_curves = {}

    for name in sorted(loaded, key=lambda k: (len(k), k)):
        run, _, series = loaded[name]
        xs, ys = extract_m4_series(run, series, threshold_s)
        if xs:
            ax.plot(xs, ys, "o-", lw=1.6, markersize=4.5, label=name)
            summary_curves[name] = [
                {"target_rps": x, "m4_share_percent": round(y, 3), "m4_share": round(y / 100.0, 6)}
                for x, y in zip(xs, ys)
            ]

    ax.axhline(99.0, color="0.55", ls="--", lw=0.9, label="рівень 99 %")
    ax.set_xlabel("задана інтенсивність навантаження, rps")
    ax.set_ylabel(f"частка запитів з тривалістю ≤ {threshold_ms} мс, %")
    ax.set_ylim(0, 103)
    subtitle = (
        f"поріг Г3: le = {threshold_ms} мс (еталон p99 на N1, крок 0: {ref_p99_ms:.2f} мс)"
        if ref_p99_ms is not None
        else f"поріг Г3: le = {threshold_ms} мс"
    )
    ax.set_title(f"Метрика М4: частка запитів ≤ порога від інтенсивності\n{subtitle}", fontsize=10)
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    save(fig, out)

    return {
        "metric": "M4",
        "buckets_g3_ms": list(G3_BUCKETS_MS),
        "baseline_p99_ms": round(ref_p99_ms, 3) if ref_p99_ms is not None else None,
        "threshold_ms": threshold_ms,
        "threshold_s": threshold_s,
        "curves": summary_curves,
    }


def save(fig, out):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out.with_suffix(".png"), dpi=140)
    fig.savefig(out.with_suffix(".svg"))
    plt.close(fig)
    print(f"-> {out.with_suffix('.png')}")


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--dir", default="results/lab2")
    ap.add_argument("--runs", default="N1,N2,N3,N4")
    ap.add_argument("--timeline", default="N1,N4", help="прогони для діаграм кроку 8")
    ap.add_argument("--exclude", default="", help="точки, обмежені генератором")
    ap.add_argument(
        "--baseline-p99-ms",
        type=float,
        default=None,
        help="явний p99 сервера (мс) на першій сходинці N1 для вибору порога М4",
    )
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    d = Path(a.dir)
    out = Path(a.out or d / "charts")
    names = [x for x in a.runs.split(",") if x]
    loaded = {}
    for name in names:
        if (d / f"{name}.json").exists():
            loaded[name] = load_run(d, name)
        else:
            print(f"пропущено: немає {d / (name + '.json')}")

    for name in [x for x in a.timeline.split(",") if x in loaded]:
        run, rows, series = loaded[name]
        chart_rates(d, name, run, rows, out / f"{name}_rates")
        chart_p99(d, name, run, rows, series, out / f"{name}_p99")
        if series:
            chart_instances(d, name, run, series, out / f"{name}_instances")

    pts = {}
    for name, (run, _, _) in loaded.items():
        n = run.get("instances") or int(name.lstrip("N"))
        pts[n] = (run["X"], run["X_sd"])
    drop = {int(x) for x in a.exclude.split(",") if x.strip()}
    if pts:
        fitted = {n: v[0] for n, v in pts.items() if n == 1 or n not in drop}
        res = usl.fit(fitted)
        chart_usl(pts, drop, res, out / "usl")
        (out / "usl.json").write_text(
            json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(usl.report(res))

    if loaded:
        m4_res = chart_m4(loaded, out / "m4_share", baseline_p99_ms=a.baseline_p99_ms)
        if m4_res:
            (out / "m4.json").write_text(
                json.dumps(m4_res, indent=2, ensure_ascii=False), encoding="utf-8"
            )


if __name__ == "__main__":
    main()