"""Таблиці звіту лабораторної роботи 2 (кроки 6, 7, 9, 11) з файлів results/lab2.
Адаптовано під варіант 21 (шкала гістограми Г3 та метрика М4).
"""
import sys as _sys

try:
    _sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows: cp1252
except (AttributeError, ValueError):
    pass

import argparse
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in _sys.path:
    _sys.path.insert(0, str(ROOT))

from loadgen import usl  # noqa: E402
from loadgen.prom import (  # noqa: E402
    G3_BUCKETS_MS,
    m4_from_buckets,
    quantile_from_buckets,
    select_m4_threshold_s,
)

BUCKETS_MS = list(G3_BUCKETS_MS)  # набір Г3 варіанта 21: [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]


def num(v, nd=1):
    return "—" if v is None else f"{v:.{nd}f}".replace(".", ",")


def pct(v, nd=2):
    return "—" if v is None else f"{v * 100:.{nd}f}".replace(".", ",")


def ms(v, nd=1):
    return "—" if v is None else f"{v * 1000:.{nd}f}".replace(".", ",")


def plural(n):
    """1 екземплярі, 2 екземплярах — щоб заголовки таблиць читались."""
    return f"{n} екземплярі" if n == 1 else f"{n} екземплярах"


def load(d, name):
    p = d / f"{name}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def prom_step(run, s):
    for p in run.get("prom_steps", []):
        if p.get("step") == s:
            return p
    return {}


def _bucket_table(series, name="dur_buckets"):
    """{t: [(межа, накопичена кількість)]} з вивантаженого <name>_prom.json."""
    if not series or name not in series.get("series", {}):
        return {}
    table = {}
    for s in series["series"][name]:
        le = float(s["labels"]["le"])
        for t, v in s["values"]:
            table.setdefault(t, []).append((le, v))
    return {t: sorted(v) for t, v in table.items()}


def _window_increments(series, t_start, t_end, name="dur_buckets"):
    """Приріст лічильників бакетів на відрізку [t_start, t_end]."""
    table = _bucket_table(series, name)
    ts = sorted(table)
    if not ts:
        return []
    a = min(ts, key=lambda x: abs(x - t_start))
    b = min(ts, key=lambda x: abs(x - t_end))
    if b <= a:
        return []
    da, db = dict(table[a]), dict(table[b])
    return sorted((le, db.get(le, 0.0) - da.get(le, 0.0)) for le in set(da) | set(db))


def resolve_m4_threshold_s(runs, prom_series, baseline_p99_ms=None):
    """Визначає поріг М4 (у секундах): межу бакета Г3, найближчу до p99 сервера
    на першій сходинці прогону на одному екземплярі (N1); за рівної відстані — більшу межу.
    """
    if baseline_p99_ms is not None:
        return select_m4_threshold_s(baseline_p99_ms), baseline_p99_ms

    ref_n = 1 if 1 in runs else sorted(runs)[0]
    run = runs[ref_n]
    series = prom_series.get(ref_n)

    # 1. Зі збереженого блоку m4 або prom_steps[0]
    if isinstance(run.get("m4"), dict) and run["m4"].get("baseline_p99_ms") is not None:
        p99_ms = float(run["m4"]["baseline_p99_ms"])
        return select_m4_threshold_s(p99_ms), p99_ms

    p0 = prom_step(run, 0)
    srv_q = p0.get("server_p99") or p0.get("p99")
    if isinstance(srv_q, dict) and srv_q.get("value_s") is not None:
        p99_ms = float(srv_q["value_s"]) * 1000.0
        return select_m4_threshold_s(p99_ms), p99_ms

    # 2. З вивантаженого N1_prom.json на вікні першої сходинки (step 0)
    if series and run.get("steps"):
        w0_start, w0_end = run["steps"][0]["window_s"]
        inc = _window_increments(
            series,
            run["start_wall"] + w0_start,
            run["start_wall"] + w0_end,
        )
        est = quantile_from_buckets(inc, 0.99)
        if est and est.get("value_s") is not None:
            p99_ms = float(est["value_s"]) * 1000.0
            return select_m4_threshold_s(p99_ms), p99_ms

    # 3. Запасний варіант: клієнтський p99 на першій сходинці
    if run.get("steps") and run["steps"][0].get("p99_ms") is not None:
        p99_ms = float(run["steps"][0]["p99_ms"])
        return select_m4_threshold_s(p99_ms), p99_ms

    return None, None


def step_m4_metrics(run, series, m, threshold_s):
    """Повертає словник з результатами М4 для сходинки m."""
    s = m["step"]
    p = prom_step(run, s)
    threshold_ms = int(round(threshold_s * 1000.0))

    # 1. Готові дані у prom_steps
    if (
        p.get("m4_share") is not None
        and math.isclose(p.get("m4_threshold_s", threshold_s), threshold_s, rel_tol=1e-6)
    ):
        return {
            "within_threshold": p.get("m4_within_threshold"),
            "total": p.get("m4_total"),
            "share": float(p["m4_share"]),
        }
    if isinstance(p.get("m4"), dict) and p["m4"].get("share") is not None:
        return {
            "within_threshold": p["m4"].get("within_threshold"),
            "total": p["m4"].get("total"),
            "share": float(p["m4"]["share"]),
        }
    if p.get("dur_buckets"):
        res = m4_from_buckets(p["dur_buckets"], threshold_s)
        if res and res["share"] is not None:
            return res

    # 2. З <d>/N{n}_prom.json за приростами бакетів гістограми Г3
    if series:
        w_start, w_end = m["window_s"]
        inc = _window_increments(
            series,
            run["start_wall"] + w_start,
            run["start_wall"] + w_end,
        )
        if inc:
            res = m4_from_buckets(inc, threshold_s)
            if res and res["share"] is not None:
                return res

    # 3. Запасний варіант: клієнтські бакети Г3 з step.py
    if m.get("g3_buckets_le") and m.get("g3_total"):
        g3 = m["g3_buckets_le"]
        within = g3.get(threshold_ms, g3.get(str(threshold_ms)))
        total = m["g3_total"]
        if within is not None and total > 0:
            return {
                "within_threshold": within,
                "total": total,
                "share": float(within) / float(total),
            }

    return {}


def server_p99_cell(p):
    """Оцінка p99 сервера з бакетом і похибкою; «> b(k)» за останньою скінченною межею."""
    est = (p or {}).get("server_p99")
    if not est:
        return "—", "—", "—"
    if est.get("beyond_last"):
        return (
            f"> {est['bucket'][0] * 1000:.0f}".replace(".", ","),
            f"({est['bucket'][0] * 1000:.0f}; ∞)".replace(".", ","),
            "не обмежена",
        )
    lo, hi = (x * 1000 for x in est["bucket"])
    return (
        ms(est["value_s"]),
        f"({lo:.0f}; {hi:.0f}]".replace(".", ","),
        f"{est['max_error_s'] * 1000:.0f}".replace(".", ","),
    )


def table_steps(run, title):
    """Усі сходинки одного прогону."""
    out = [
        f"**{title}**",
        "",
        "| Сходинка | Задана, rps | Надіслана, rps | Досягнута, rps | Розкид, rps | "
        "p50 клієнта, мс | p95 клієнта, мс | p99 клієнта, мс | Не-2xx, % |",
        "|" + "---|" * 9,
    ]
    for m in run["steps"]:
        out.append(
            f"| {m['step']} | {m['target_rps']:.0f} | {num(m['sent_rps'])} | "
            f"{num(m['achieved_rps'])} | {num(m['achieved_sd'])} | "
            f"{num(m['p50_ms'])} | {num(m['p95_ms'])} | {num(m['p99_ms'])} | "
            f"{pct(m['non2xx_share'])} |"
        )
    out.append("")
    out.append(
        f"Зупинка прогону: `{run['stop_reason']}`. "
        f"X = {num(run['X'])} rps (сходинка {run['X_step']}, "
        f"задано {run['X_target_rps']:.0f} rps)."
    )
    return "\n".join(out) + "\n"


def table_step7(runs, g):
    """Крок 7: зведення по кількості екземплярів."""
    out = [
        "| N | X(N), rps | Розкид, rps | Сходинка (задана, rps) | p99 клієнта, мс | "
        "p99 сервера, мс | Не-2xx, % | CPU на екземпляр, ядер | В обробці на екземпляр | "
        "Обмежено генератором |",
        "|" + "---|" * 10,
    ]
    for n, run in sorted(runs.items()):
        p = prom_step(run, run["X_step"])
        sp99, _, _ = server_p99_cell(p)
        limited = (g and run["X"] >= 0.9 * g) or run["last_step_held"]
        out.append(
            f"| {n} | {num(run['X'])} | {num(run['X_sd'])} | "
            f"{run['X_step']} ({run['X_target_rps']:.0f}) | {num(run['X_p99_ms'])} | {sp99} | "
            f"{pct(run['X_non2xx_share'])} | {num(p.get('cpu_cores_per_instance'), 3)} | "
            f"{num(p.get('in_flight_per_instance'))} | {'так' if limited else 'ні'} |"
        )
    return "\n".join(out) + "\n"


def table_step9(run):
    """Крок 9: p99 клієнта проти p99 сервера на кожній сходинці прогону на одному екземплярі."""
    out = [
        "| Сходинка | Задана, rps | p99 клієнта, мс | p99 сервера, мс | Бакет, мс | "
        "Макс. похибка, мс | Різниця клієнт − сервер, мс |",
        "|" + "---|" * 7,
    ]
    for m in run["steps"]:
        p = prom_step(run, m["step"])
        val, bucket, err = server_p99_cell(p)
        est = (p or {}).get("server_p99") or {}
        diff = "—"
        if m["p99_ms"] is not None and est.get("value_s") is not None:
            diff = num(m["p99_ms"] - est["value_s"] * 1000)
        out.append(
            f"| {m['step']} | {m['target_rps']:.0f} | {num(m['p99_ms'])} | {val} | "
            f"{bucket} | {err} | {diff} |"
        )
    return "\n".join(out) + "\n"


def table_m4(runs, prom_series, baseline_p99_ms=None):
    """Крок 11 / метрика М4 (варіант 21): частка запитів із тривалістю обробки,
    не більшою за поріг бакета Г3, залежно від заданої інтенсивності.
    """
    threshold_s, ref_p99_ms = resolve_m4_threshold_s(
        runs, prom_series, baseline_p99_ms=baseline_p99_ms
    )
    if threshold_s is None:
        return "Не вдалося визначити поріг бакета Г3 для метрики М4.\n"

    threshold_ms = int(round(threshold_s * 1000.0))
    header = []
    if ref_p99_ms is not None:
        header.append(
            f"Еталонний `p99` сервера на першій сходинці (крок 0, N = 1): **{num(ref_p99_ms, 2)} мс**. "
            f"Обраний поріг зі шкали бакетів Г3 (`{BUCKETS_MS}` мс): "
            f"**`le = {threshold_ms} мс`** (`{threshold_s:g} с`)."
        )
    else:
        header.append(
            f"Обраний поріг зі шкали бакетів Г3 (`{BUCKETS_MS}` мс): "
            f"**`le = {threshold_ms} мс`** (`{threshold_s:g} с`)."
        )
    header.append("")

    out = header + [
        f"| N | Сходинка | Задана, rps | Досягнута, rps | Запитів ≤ {threshold_ms} мс | "
        f"Усього запитів | Частка М4 (≤ {threshold_ms} мс), % | p99 сервера, мс |",
        "|" + "---|" * 8,
    ]
    for n, run in sorted(runs.items()):
        series = prom_series.get(n)
        for m in run["steps"]:
            p = prom_step(run, m["step"])
            sp99, _, _ = server_p99_cell(p)
            m4 = step_m4_metrics(run, series, m, threshold_s)
            within = m4.get("within_threshold")
            total = m4.get("total")
            share = m4.get("share")
            within_str = f"{within:.0f}" if within is not None else "—"
            total_str = f"{total:.0f}" if total is not None else "—"
            out.append(
                f"| {n} | {m['step']} | {m['target_rps']:.0f} | {num(m['achieved_rps'])} | "
                f"{within_str} | {total_str} | {pct(share)} | {sp99} |"
            )
    return "\n".join(out) + "\n"


def table_docker_stats(run, n):
    """Крок 11: docker stats у вікні сходинки, на якій досягнуто X(N)."""
    from loadgen import step as stepmod

    begin, end = stepmod.step_window(run["X_step"])
    w0 = run["start_wall"] + begin + stepmod.TRANSIENT_S
    w1 = run["start_wall"] + end
    rows = {}
    for sample in run.get("docker_stats", []):
        if not (w0 <= sample["t"] <= w1):
            continue
        for r in sample["rows"]:
            if "Name" not in r:
                continue
            cpu = float(r["CPUPerc"].rstrip("%").replace(",", ".") or 0)
            mem = r["MemUsage"].split("/")[0].strip()
            rows.setdefault(r["Name"], {"cpu": [], "mem": []})
            rows[r["Name"]]["cpu"].append(cpu)
            rows[r["Name"]]["mem"].append(mem)
    out = [
        f"Вікно сходинки {run['X_step']} прогону на {plural(n)} "
        f"(задано {run['X_target_rps']:.0f} rps), "
        f"{len([s for s in run.get('docker_stats', []) if w0 <= s['t'] <= w1])} знімків.",
        "",
        "| Контейнер | CPU, % (середнє) | CPU, % (максимум) | Памʼять (останній знімок) |",
        "|---|---|---|---|",
    ]
    for name in sorted(rows):
        c = rows[name]["cpu"]
        out.append(
            f"| `{name}` | {num(sum(c) / len(c))} | {num(max(c))} | "
            f"{rows[name]['mem'][-1]} |"
        )
    return "\n".join(out) + "\n"


def table_host_stats(run, n):
    """Крок 11: CPU хоста і процесів генератора у вікні сходинки X(N)."""
    from loadgen import step as stepmod

    begin, end = stepmod.step_window(run["X_step"])
    w0 = run["start_wall"] + begin + stepmod.TRANSIENT_S
    w1 = run["start_wall"] + end
    win = [h for h in run.get("host_stats", []) if w0 <= h["t"] <= w1]
    if not win:
        return "Знімків CPU хоста у вікні немає.\n"
    cpu = [h["host_cpu_pct"] for h in win]
    gen = win[-1]["python_cpu_s"] - win[0]["python_cpu_s"]
    span = win[-1]["t"] - win[0]["t"]
    rows = [
        "| Величина | Значення |",
        "|---|---|",
        f"| CPU хоста, % (середнє за вікно) | {num(sum(cpu) / len(cpu))} |",
        f"| CPU хоста, % (максимум) | {num(max(cpu))} |",
    ]
    if span > 0:
        rows.append(f"| CPU процесів генератора, ядер | {num(gen / span, 2)} |")
    mem = [h.get("python_mem_bytes", 0) for h in win]
    if any(mem):
        rows.append(f"| Памʼять процесів генератора, МБ | {num(max(mem) / 1048576)} |")
    rows.append(f"| Знімків у вікні | {len(win)} |")
    return "\n".join(rows) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", default="results/lab2")
    ap.add_argument("--out", default="results/lab2/tables.md")
    ap.add_argument("--exclude", default="", help="точки, обмежені генератором")
    ap.add_argument(
        "--baseline-p99-ms",
        type=float,
        default=None,
        help="явний p99 сервера (мс) на першій сходинці N1 для вибору порога М4",
    )
    a = ap.parse_args()
    d = Path(a.dir)

    noop = load(d, "noop")
    g = noop["X"] if noop else None
    runs = {}
    prom_series = {}
    for n in (1, 2, 3, 4):
        r = load(d, f"N{n}")
        if r:
            runs[n] = r
            prom_series[n] = load(d, f"N{n}_prom")

    parts = ["# Таблиці лабораторної роботи 2 (варіант 21)", ""]
    if g:
        parts += [
            "## Крок 6. Межа генератора G",
            "",
            f"Прогін проти `/noop` балансувальника через той самий порт: "
            f"**G = {num(g)} rps** (сходинка {noop['X_step']}, "
            f"задано {noop['X_target_rps']:.0f} rps, розкид {num(noop['X_sd'])} rps).",
            "",
            table_steps(noop, "Сходинки прогону проти /noop"),
        ]
    if runs:
        parts += [
            "## Крок 7. Пропускна здатність на 1, 2, 3 і 4 екземплярах",
            "",
            table_step7(runs, g),
        ]
        for n, run in sorted(runs.items()):
            parts.append(table_steps(run, f"Сходинки прогону на {plural(n)}"))
    if 1 in runs:
        parts += [
            "## Крок 9. p99 клієнта проти p99 сервера (один екземпляр)",
            "",
            table_step9(runs[1]),
        ]
    if runs:
        drop = {int(x) for x in a.exclude.split(",") if x.strip()}
        pts = {n: r["X"] for n, r in runs.items() if n == 1 or n not in drop}
        if 1 in pts:
            res = usl.fit(pts)
            parts += [
                "## Крок 10. Універсальний закон масштабованості",
                "",
                "```",
                usl.report(res),
                "```",
                "",
            ]
        parts += [
            "## Крок 11 / метрика М4. Частка запитів у межах порога гістограми Г3",
            "",
            table_m4(runs, prom_series, baseline_p99_ms=a.baseline_p99_ms),
        ]
        if 4 in runs:
            parts += [
                "### docker stats на сходинці X(4)",
                "",
                table_docker_stats(runs[4], 4),
                "### CPU хоста і генератора на сходинці X(4)",
                "",
                table_host_stats(runs[4], 4),
            ]

    text = "\n".join(parts)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(text, encoding="utf-8")
    print(text)
    print(f"\n-> {a.out}")


if __name__ == "__main__":
    main()