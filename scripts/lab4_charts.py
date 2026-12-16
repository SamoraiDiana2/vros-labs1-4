"""Діаграми ЛР4 (варіант 21): X(W) з кривою закону (крок 6), черга і завершення за секунду
під прогоном з падіннями і сценарієм Ф1 (крок 9), дублі (кроки 3-4), закон Літтла (крок 7),
вимога Д3 (subquery проти advisory_lock) і очікування/LISTEN (крок 10).

Параметри варіанта 21: ресурс /shifts, пул 5, кластер k3d, R=3, CPU 500m/1, 768 MiB,
цільове CPU 50%, рівень стрибка 2,5·X(1), q_lo/q_hi = 0,01/0,99, T_poll = 50 мс, L = 15 с.

Потрібен matplotlib: pip install -r requirements-dev.txt

    python -m scripts.lab4_charts
"""
import sys as _sys

_sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows: cp1252

import glob
import io
import json
import os
import statistics as st
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys_path = Path(__file__).resolve().parent.parent
if str(sys_path) not in _sys.path:
    _sys.path.insert(0, str(sys_path))

from loadgen.usl import fit, model  # noqa: E402

ROOT = sys_path
LAB4 = ROOT / "results" / "lab4"
OUT = LAB4 / "charts"
WLIST = (1, 2, 3, 4)
BLUE, RED, GREEN, ORANGE, PURPLE = "#4c72b0", "#c44e52", "#55a868", "#dd8452", "#8172b3"

# Параметри варіанта 21 / ЛР4
VAR21_R = 3
VAR21_JUMP_MULT = 2.5
VAR21_Q_LO = 0.01
VAR21_Q_HI = 0.99
VAR21_POLL_MS = 50.0
VAR21_LEASE_S = 15.0


def fmt_ua(val: float, decimals: int = 2) -> str:
    return f"{val:.{decimals}f}".replace(".", ",")


def load(name):
    p = LAB4 / f"{name}.json"
    if p.exists():
        return json.load(io.open(p, encoding="utf-8"))
    p_v1 = LAB4 / "v1" / f"{name}.json"
    return json.load(io.open(p_v1, encoding="utf-8")) if p_v1.exists() else None


def save(fig, name):
    OUT.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT / f"{name}.png", dpi=140)
    fig.savefig(OUT / f"{name}.svg")
    plt.close(fig)
    print(f"-> results/lab4/charts/{name}.png", flush=True)


def series(prom_dump, name):
    s = (prom_dump or {}).get("series", {}).get(name) or []
    if not s:
        return [], []
    vals = s[0]["values"]
    return [t for t, _ in vals], [v for _, v in vals]


# ---------------------------------------------------------------- крок 6: X(W) та рівень стрибка 2,5·X(1)

def chart_x_w(tag="_long"):
    """X(W) за середніми кількох прогонів; вуса — розкид МІЖ прогонами.

    Додатково позначає орієнтир рівня стрибка варіанта 21 (2,5 · X(1)) та R = 3.
    """
    acc = {}
    seen = set()
    for d in (LAB4, LAB4 / "v1"):
        if not d.exists():
            continue
        for fpath in sorted(glob.glob(str(d / "step6*_W*.json"))):
            n = os.path.basename(fpath)[:-5]
            if n.endswith("_gen"):
                continue
            r = json.load(io.open(fpath, encoding="utf-8"))
            X = r.get("X") or {}
            if not X or not r.get("pre_queued"):
                continue
            if r["pre_queued"] < 1000 or X["window_s"] < 30:
                continue
            key = (r["workers"], r["pre_queued"], round(X["X_rps"], 4))
            if key in seen:
                continue
            seen.add(key)
            acc.setdefault(r["workers"], []).append(X["X_rps"])
    if 1 not in acc:
        return

    pts = {w: st.fmean(v) for w, v in acc.items()}
    sds = {w: (st.stdev(v) if len(v) > 1 else 0.0) for w, v in acc.items()}
    counts = {w: len(v) for w, v in acc.items()}
    f = fit(pts)

    fig, ax = plt.subplots(figsize=(7.6, 4.6))
    ws = sorted(pts)
    ax.errorbar(
        ws,
        [pts[w] for w in ws],
        yerr=[sds[w] for w in ws],
        fmt="o",
        color=BLUE,
        capsize=5,
        markersize=7,
        label="середнє X(W) ± розкид між прогонами",
    )

    top = max(max(ws) + 1.0, float(VAR21_R) + 0.8, (f.get("N_star") or 0) + 0.8)
    grid = [1.0 + 0.05 * k for k in range(int((top - 1.0) / 0.05) + 1)]
    ax.plot(
        grid,
        [model(w, f["lambda"], f["sigma"], f["kappa"]) for w in grid],
        color=RED,
        label=f"закон: σ = {fmt_ua(f['sigma'], 4)}, κ = {fmt_ua(f['kappa'], 4)}",
    )
    ax.plot(
        grid,
        [f["lambda"] * w for w in grid],
        color="#999999",
        linestyle=":",
        label="лінійне зростання λ·W",
    )

    jump_target = VAR21_JUMP_MULT * pts[1]
    ax.axhline(
        jump_target,
        color=ORANGE,
        linestyle="-.",
        label=f"рівень стрибка 2,5·X(1) = {fmt_ua(jump_target, 1)} зап/с",
    )
    ax.axvline(
        VAR21_R,
        color=PURPLE,
        linestyle=":",
        alpha=0.8,
        label=f"варіант 21: R = {VAR21_R} репліки",
    )

    if f.get("N_star") and f["N_star"] <= top:
        ax.axvline(
            f["N_star"],
            color=GREEN,
            linestyle="--",
            label=f"W* = {fmt_ua(f['N_star'], 2)}",
        )

    for w in ws:
        ax.annotate(
            fmt_ua(pts[w], 1),
            (w, pts[w]),
            textcoords="offset points",
            xytext=(8, 6),
            fontsize=9,
        )

    ax.set_title(
        "Пропускна здатність пулу воркерів X(W) — варіант 21 (/shifts, L=15 с, T_poll=50 мс)\n"
        "непорожня черга, вікно 30 с; "
        + ", ".join(f"W={w}: {counts[w]} прог." for w in sorted(counts))
    )
    ax.set_xlabel("кількість воркерів W")
    ax.set_ylabel("задач за секунду")
    ax.set_xlim(0.8, top)
    y_max = max(max(pts.values()) * 1.35, jump_target * 1.18)
    ax.set_ylim(0, y_max)
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8.5, loc="best")
    fig.tight_layout()
    save(fig, "x_w")


# ---------------------------------------------------------------- крок 9 та сценарій відмови Ф1

def chart_step9(name="step9_poison_lo"):
    """Черга, активні задачі та завершення за секунду під прогоном з падіннями й подіями Ф1."""
    d = load(name)
    if not d:
        return
    t0 = d["run_start_wall"]
    pr = d.get("prom")
    fig, ax = plt.subplots(figsize=(8.8, 4.8))

    for metric, color, label in (
        ("tasks_queued", BLUE, "tasks_queued"),
        ("tasks_running", GREEN, "tasks_running"),
    ):
        ts, vs = series(pr, metric)
        if ts:
            ax.plot([t - t0 for t in ts], vs, color=color, label=label)

    per = d.get("per_second_done_db") or d.get("per_second_done") or []
    if per:
        ax.plot(
            [r["t_s"] for r in per],
            [r["done"] for r in per],
            color=ORANGE,
            alpha=0.6,
            linewidth=1.1,
            label="завершено задач за секунду",
        )

    if d.get("poison_at_wall"):
        ax.axvline(
            d["poison_at_wall"] - t0,
            color=RED,
            linestyle="--",
            label="сценарій Ф3: отруєні задачі (seed = 0)",
        )

    f1 = d.get("f1") or {}
    kill_wall = f1.get("pod_deleted_at_wall") or d.get("f1_kill_at_wall")
    if kill_wall:
        rel_kill = kill_wall - t0
        ax.axvline(
            rel_kill,
            color=PURPLE,
            linestyle="-.",
            linewidth=1.5,
            label="Ф1: kubectl delete pod --grace-period=0 --force",
        )
        requeue_wall = f1.get("requeued_at_wall") or (kill_wall + VAR21_LEASE_S)
        ax.axvspan(
            rel_kill,
            requeue_wall - t0,
            color=PURPLE,
            alpha=0.10,
            label=f"вікно повернення в чергу (L = {VAR21_LEASE_S:g} с)",
        )

    rate = d.get("rate")
    rate_str = f", λ = {fmt_ua(rate, 1)} задач/с" if isinstance(rate, (int, float)) else ""
    q_lo = d.get("q_lo", VAR21_Q_LO)
    q_hi = d.get("q_hi", VAR21_Q_HI)
    poll_ms = d.get("poll_ms", VAR21_POLL_MS)
    lease_s = d.get("lease_s", VAR21_LEASE_S)

    ax.set_title(
        f"Крок 9 / Ф1 (варіант 21): черга і завершення задач\n"
        f"W = {d.get('workers', VAR21_R)}{rate_str}, q_lo/q_hi = {fmt_ua(q_lo, 2)}/{fmt_ua(q_hi, 2)}, "
        f"T_poll = {poll_ms:g} мс, L = {lease_s:g} с"
    )
    ax.set_xlabel("секунда прогону")
    ax.set_ylabel("задач")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=8.5, loc="best")
    fig.tight_layout()
    save(fig, "step9_queue" if name == "step9_poison_lo" else f"{name}_queue")


def chart_f1_summary():
    """Візуалізація сценарію Ф1: час повернення в чергу, attempts та кількість результатів по задачах."""
    d = load("step9_f1") or load("f1_scenario") or load("step9_poison")
    if not d:
        return
    f1 = d.get("f1") or {}
    affected = f1.get("tasks") or []
    if not affected:
        return

    labels = [f"task #{t.get('task_id', i + 1)} (rec={t.get('record_id', '?')})" for i, t in enumerate(affected)]
    recovery_s = [float(t.get("requeue_delay_s", VAR21_LEASE_S)) for t in affected]
    attempts = [int(t.get("attempts", 1)) for t in affected]
    results_cnt = [int(t.get("results_count", 1)) for t in affected]

    fig, axes = plt.subplots(1, 2, figsize=(10.2, 4.2))

    bars = axes[0].bar(labels, recovery_s, color=PURPLE)
    axes[0].axhline(
        VAR21_LEASE_S,
        color=RED,
        linestyle="--",
        label=f"оренда L = {VAR21_LEASE_S:g} с",
    )
    for b, val in zip(bars, recovery_s):
        axes[0].text(
            b.get_x() + b.get_width() / 2,
            val,
            f"{fmt_ua(val, 2)} с",
            ha="center",
            va="bottom",
            fontsize=8.5,
        )
    axes[0].set_title("Ф1: час від видалення пода до повернення в чергу")
    axes[0].set_ylabel("секунд")
    axes[0].tick_params(axis="x", rotation=18)
    axes[0].grid(alpha=0.25, axis="y")
    axes[0].legend(fontsize=8.5)

    x = range(len(labels))
    w_bar = 0.36
    b_att = axes[1].bar([i - w_bar / 2 for i in x], attempts, width=w_bar, color=BLUE, label="attempts")
    b_res = axes[1].bar([i + w_bar / 2 for i in x], results_cnt, width=w_bar, color=GREEN, label="результатів у БД")
    for b in b_att:
        h = b.get_height()
        axes[1].text(b.get_x() + b.get_width() / 2, h, f"{int(h)}", ha="center", va="bottom", fontsize=8.5)
    for b in b_res:
        h = b.get_height()
        axes[1].text(b.get_x() + b.get_width() / 2, h, f"{int(h)}", ha="center", va="bottom", fontsize=8.5)

    axes[1].set_xticks(list(x))
    axes[1].set_xticklabels(labels, rotation=18)
    axes[1].set_title("Ф1: спроби (attempts) та кількість результатів")
    axes[1].set_ylabel("кількість")
    axes[1].grid(alpha=0.25, axis="y")
    axes[1].legend(fontsize=8.5)

    fig.suptitle("Сценарій відмови Ф1 (варіант 21, --grace-period=0 --force)")
    fig.tight_layout()
    save(fig, "f1_recovery")


# ---------------------------------------------------------------- кроки 3 і 4: дублі

def chart_duplicates():
    labels, vals, colors = [], [], []
    for poll in (50, 1):
        d = load(f"step3_poll{poll}")
        if d:
            suffix = " (варіант 21)" if poll == 50 else ""
            labels.append(f"наївне\nT_poll = {poll} мс{suffix}")
            vals.append(100 * d["D_by_results"])
            colors.append(RED)
    for mode, name in (
        ("skip_locked", "FOR UPDATE\nSKIP LOCKED"),
        ("for_update", "FOR UPDATE\nбез SKIP LOCKED"),
    ):
        d = load(f"step4_{mode}")
        if d:
            labels.append(f"{name}\nT_poll = 1 мс")
            vals.append(100 * d["D_by_results"])
            colors.append(GREEN)
    if not vals:
        return

    fig, ax = plt.subplots(figsize=(7.8, 4.4))
    bars = ax.bar(labels, vals, color=colors)
    for b, v in zip(bars, vals):
        ax.text(
            b.get_x() + b.get_width() / 2,
            v + max(vals) * 0.02,
            f"{fmt_ua(v, 2)} %",
            ha="center",
            fontsize=9,
        )
    ax.set_title("Частка дублів D за режимом захоплення, W = 4, 300 задач")
    ax.set_ylabel("D, %")
    ax.set_ylim(0, max(vals) * 1.25 if max(vals) else 1)
    ax.grid(alpha=0.25, axis="y")
    fig.tight_layout()
    save(fig, "duplicates")


# ---------------------------------------------------------------- крок 7: закон Літтла

def chart_little():
    d = load("step7")
    if not d:
        return
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 4.0))
    for ax, (tag, title) in zip(axes, (("low", "λ = 0,7 · X(R)"), ("high", "λ = 1,3 · X(R)"))):
        r = d.get(tag)
        if not r:
            continue
        vals = r.get("L_q_series") or []
        ax.plot(range(len(vals)), vals, color=BLUE, marker="o", markersize=3, label="tasks_queued")
        if r.get("L_q_mean") is not None:
            ax.axhline(
                r["L_q_mean"],
                color=GREEN,
                linestyle="--",
                label=f"середнє L_q = {fmt_ua(r['L_q_mean'], 2)}",
            )
        if r.get("little_lambda_Wq") is not None:
            ax.axhline(
                r["little_lambda_Wq"],
                color=RED,
                linestyle=":",
                label=f"λ · W_q = {fmt_ua(r['little_lambda_Wq'], 2)}",
            )
        ax.set_title(title)
        ax.set_xlabel("знімок у вікні (крок 5 с)")
        ax.set_ylabel("задач у черзі")
        ax.grid(alpha=0.25)
        ax.legend(fontsize=8)
    fig.suptitle(f"Крок 7 (варіант 21, R = {VAR21_R}): довжина черги і перевірка L_q = λ · W_q")
    fig.tight_layout()
    save(fig, "little")


# ---------------------------------------------------------------- вимога Д3 (subquery vs advisory_lock)

def chart_d3():
    """Порівняння режимів Д3 (subquery та advisory_lock): X(R), p99 захоплення і повернення після SIGTERM."""
    d = load("step10_d3") or load("d3_comparison")
    if not d:
        return
    modes = [m for m in ("subquery", "advisory_lock") if m in d]
    if not modes:
        return

    mode_labels = {
        "subquery": "підзапит (NOT EXISTS)",
        "advisory_lock": "pg_advisory_xact_lock",
    }
    x_labels = [mode_labels.get(m, m) for m in modes]

    xr_vals = [float((d[m].get("X") or {}).get("X_rps", d[m].get("X_R", 0.0))) for m in modes]
    p99_ms = [float(d[m].get("claim_p99_ms", 1000.0 * d[m].get("claim_p99_s", 0.0))) for m in modes]
    sigterm_requeued = [int(d[m].get("requeued_after_sigterm", 0)) for m in modes]

    fig, axes = plt.subplots(1, 3, figsize=(12.2, 4.2))

    b0 = axes[0].bar(x_labels, xr_vals, color=BLUE)
    for b, v in zip(b0, xr_vals):
        axes[0].text(b.get_x() + b.get_width() / 2, v, fmt_ua(v, 2), ha="center", va="bottom", fontsize=9)
    axes[0].set_title(f"Пропускна здатність X(R={VAR21_R})")
    axes[0].set_ylabel("задач за секунду")
    axes[0].grid(alpha=0.25, axis="y")

    b1 = axes[1].bar(x_labels, p99_ms, color=ORANGE)
    for b, v in zip(b1, p99_ms):
        axes[1].text(b.get_x() + b.get_width() / 2, v, f"{fmt_ua(v, 1)} мс", ha="center", va="bottom", fontsize=9)
    axes[1].set_title("p99 часу захоплення задачі")
    axes[1].set_ylabel("мілісекунд")
    axes[1].grid(alpha=0.25, axis="y")

    b2 = axes[2].bar(x_labels, sigterm_requeued, color=GREEN)
    for b, v in zip(b2, sigterm_requeued):
        axes[2].text(b.get_x() + b.get_width() / 2, v, f"{int(v)}", ha="center", va="bottom", fontsize=9)
    axes[2].set_title("Повернуто в чергу після SIGTERM")
    axes[2].set_ylabel("кількість задач")
    axes[2].grid(alpha=0.25, axis="y")

    fig.suptitle("Вимога Д3 (варіант 21): 1 активна задача на record_id — порівняння механізмів")
    fig.tight_layout()
    save(fig, "d3_record_id")


# ---------------------------------------------------------------- крок 10: опитування (50 мс) проти LISTEN/NOTIFY

def chart_d5():
    d = load("step10")
    if not d:
        return
    poll_key = "poll50" if "poll50" in d else ("poll100" if "poll100" in d else None)
    order = [k for k in (poll_key, "listen") if k and k in d]
    if not order:
        return
    names = {
        "poll50": f"опитування {VAR21_POLL_MS:g} мс",
        "poll100": "опитування 100 мс",
        "listen": "LISTEN/NOTIFY",
    }
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 4.0))
    p50 = [1000 * d[k]["wait"]["p50_s"] for k in order]
    p99 = [1000 * d[k]["wait"]["p99_s"] for k in order]
    x = range(len(order))
    axes[0].bar([i - 0.18 for i in x], p50, width=0.36, color=BLUE, label="p50")
    axes[0].bar([i + 0.18 for i in x], p99, width=0.36, color=RED, label="p99")
    for i, (a, b) in enumerate(zip(p50, p99)):
        axes[0].text(i - 0.18, a, f"{a:.0f}", ha="center", va="bottom", fontsize=9)
        axes[0].text(i + 0.18, b, f"{b:.0f}", ha="center", va="bottom", fontsize=9)
    axes[0].set_xticks(list(x))
    axes[0].set_xticklabels([names[k] for k in order])
    axes[0].set_ylabel("started_at − created_at, мс")
    axes[0].set_title(f"Час очікування задачі, λ = {fmt_ua(d[order[0]]['rate'], 1)} задач/с")
    axes[0].legend(fontsize=9)
    axes[0].grid(alpha=0.25, axis="y")

    q = [d[k]["idle"]["db_queries_per_s"] for k in order]
    bars = axes[1].bar([names[k] for k in order], q, color=GREEN)
    for b, v in zip(bars, q):
        axes[1].text(
            b.get_x() + b.get_width() / 2,
            v,
            fmt_ua(v, 1),
            ha="center",
            va="bottom",
            fontsize=9,
        )
    axes[1].set_ylabel("запитів до бази за секунду")
    axes[1].set_title(f"Запити до бази за порожньої черги, W = {VAR21_R}")
    axes[1].grid(alpha=0.25, axis="y")
    fig.suptitle("Крок 10 (Д5): опитування проти LISTEN/NOTIFY")
    fig.tight_layout()
    save(fig, "d5_listen")


if __name__ == "__main__":
    chart_x_w()
    chart_step9("step9_poison_lo")
    chart_step9("step9_poison")
    chart_step9("step9_f1")
    chart_f1_summary()
    chart_duplicates()
    chart_little()
    chart_d3()
    chart_d5()