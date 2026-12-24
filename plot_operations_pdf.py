#!/usr/bin/env python3
"""Visualize an operation log (operations.jsonl / .json) as a PDF report.

Generic: any JSONL file (one JSON object per line) or a JSON file holding a
list of objects works. Common fields are auto-detected; missing ones are
skipped gracefully.

Recognised fields (all optional except that each record should be an object):
  step, action/name/operation, outcome/status/result, kind, stage_id/stage/group,
  run_dir/run/workspace, reason/note/description, error/message, started_at,
  timestamp/ended_at/finished_at/time, duration/duration_s/elapsed_s.

Examples:
  python plot_operations_pdf.py work_tm2_continuum/operations.jsonl
  python plot_operations_pdf.py a.jsonl b.jsonl -o report.pdf --title "My run"
  python plot_operations_pdf.py ops.jsonl --lang en
"""

import argparse
import json
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.patches import FancyBboxPatch

# ---------------------------------------------------------------------------
# Styling / labels
# ---------------------------------------------------------------------------

COLORS = {
    "succeeded": "#2E8B57",
    "failed": "#C44E52",
    "other": "#DD8452",
}
ACCENT = "#2C5F8A"
DARK = "#1F2D3D"
GRAY = "#5D6D7E"
GRID = "#D5DBE1"

TEXT = {
    "zh": {
        "succeeded": "成功",
        "failed": "失败",
        "other": "其他",
        "total": "操作总数",
        "success_rate": "成功率",
        "runs": "运行次数",
        "span": "时间跨度",
        "duration": "累计耗时",
        "outcomes": "结果分布",
        "by_stage": "各阶段操作数（按结果堆叠）",
        "top_actions": "操作类型 Top {n}",
        "timeline": "时间线",
        "timeline_sub": "每行一个阶段的操作耗时（甘特图）；下方为步骤-时间推进",
        "step_progress": "步骤推进（按结果着色）",
        "runs_title": "运行与耗时",
        "runs_sub": "各运行目录的操作数量与时间跨度，以及最耗时的操作",
        "run_counts": "各运行的操作数",
        "run_spans": "各运行的时间跨度",
        "longest": "最耗时的操作 Top {n}",
        "failures": "失败记录",
        "failures_sub": "共 {n} 条失败记录",
        "no_failures": "没有失败记录。",
        "details": "完整操作明细",
        "no_time": "日志中缺少可解析的时间戳，无法绘制时间线。",
        "no_dur": "日志中缺少耗时信息。",
        "no_runs": "日志中缺少运行目录信息。",
        "step": "步骤",
        "time": "时间",
        "run": "运行",
        "stage": "阶段",
        "action": "操作",
        "outcome": "结果",
        "dur_s": "耗时(s)",
        "reason": "原因/说明",
        "error": "错误",
        "page": "第 {p} 页 / 共 {t} 页",
        "none": "(无)",
        "time_local": "时间以本地时区显示（{tz}）",
        "col_counts": "操作数",
        "no_records": "未读取到任何记录。",
    },
    "en": {
        "succeeded": "succeeded",
        "failed": "failed",
        "other": "other",
        "total": "Operations",
        "success_rate": "Success rate",
        "runs": "Runs",
        "span": "Time span",
        "duration": "Logged duration",
        "outcomes": "Outcome distribution",
        "by_stage": "Operations by stage (stacked by outcome)",
        "top_actions": "Top {n} actions",
        "timeline": "Timeline",
        "timeline_sub": "One row per stage (Gantt); below: step progression over time",
        "step_progress": "Step progression (colored by outcome)",
        "runs_title": "Runs & durations",
        "runs_sub": "Operations and time span per run, and the slowest operations",
        "run_counts": "Operations per run",
        "run_spans": "Time span per run",
        "longest": "Top {n} slowest operations",
        "failures": "Failures",
        "failures_sub": "{n} failed records",
        "no_failures": "No failed records.",
        "details": "Full operation log",
        "no_time": "No parseable timestamps in the log; timeline skipped.",
        "no_dur": "No duration information in the log.",
        "no_runs": "No run directory information in the log.",
        "step": "Step",
        "time": "Time",
        "run": "Run",
        "stage": "Stage",
        "action": "Action",
        "outcome": "Outcome",
        "dur_s": "Dur(s)",
        "reason": "Reason / note",
        "error": "Error",
        "page": "Page {p} / {t}",
        "none": "(none)",
        "time_local": "Times shown in local timezone ({tz})",
        "col_counts": "count",
        "no_records": "No records found.",
    },
}


def setup_fonts(lang):
    """Pick a CJK-capable font if needed; return True if CJK glyphs available."""
    from matplotlib import font_manager

    preferred = [
        "Noto Sans CJK SC",
        "Noto Sans CJK JP",
        "Noto Sans CJK TC",
        "Source Han Sans SC",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
        "Microsoft YaHei",
        "SimHei",
        "PingFang SC",
        "Droid Sans Fallback",
        "Arial Unicode MS",
    ]
    # Map font name -> file, preferring standalone .ttf files because matplotlib's
    # Type-42 PDF subsetting cannot embed individual faces from .ttc collections.
    name_to_files = defaultdict(list)
    for f in font_manager.fontManager.ttflist:
        name_to_files[f.name].append(f.fname)
    ordered = []
    for n in preferred:
        if n in name_to_files:
            ordered.extend((n, fn) for fn in name_to_files[n])
    ordered.sort(key=lambda item: item[1].lower().endswith(".ttc"))
    chosen = ordered[0] if ordered else None
    if chosen:
        matplotlib.rcParams["font.family"] = [chosen[0], "DejaVu Sans"]
        matplotlib.rcParams["pdf.fonttype"] = 3 if chosen[1].lower().endswith(".ttc") else 42
    else:
        matplotlib.rcParams["pdf.fonttype"] = 42
    matplotlib.rcParams["axes.unicode_minus"] = False
    return chosen is not None or lang == "en"


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

SUCCESS = {"succeeded", "success", "ok", "passed", "done", "completed", "complete"}
FAILURE = {"failed", "failure", "fail", "error", "errored"}


def parse_time(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_duration(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def first_present(record, keys):
    for k in keys:
        if k in record and record[k] not in (None, ""):
            return record[k]
    return None


def _abs_duration(end, start):
    if end is None:
        return None
    anchor = start if start is not None else end
    if anchor is None:
        return None
    if start is not None:
        return (end - start).total_seconds()
    return 0.0


def load_records(paths):
    records = []
    for path in paths:
        p = Path(path)
        if not p.exists():
            print(f"warning: input not found: {p}", file=sys.stderr)
            continue
        text = p.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        items = []
        if text.startswith("["):
            try:
                data = json.loads(text)
                if isinstance(data, list):
                    items = data
            except json.JSONDecodeError:
                pass
        if not items:
            for lineno, line in enumerate(text.splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    print(f"warning: {p}:{lineno}: skipped malformed line ({exc})", file=sys.stderr)
        records.extend(x for x in items if isinstance(x, dict))
    return records


def normalize(records):
    out = []
    local_tz = datetime.now().astimezone().tzinfo
    for idx, r in enumerate(records, 1):
        step_raw = r.get("step", idx)
        try:
            step = int(step_raw)
        except (TypeError, ValueError):
            step = idx
        action = first_present(r, ("action", "name", "operation", "title", "task"))
        action = str(action).strip() if action is not None else "(unnamed)"

        raw_outcome = first_present(r, ("outcome", "status", "result", "state"))
        o = str(raw_outcome).strip().lower() if raw_outcome is not None else "unknown"
        if o in SUCCESS:
            outcome = "succeeded"
        elif o in FAILURE:
            outcome = "failed"
        else:
            outcome = "other"

        start = parse_time(first_present(r, ("started_at", "start_time", "start")))
        end = parse_time(
            first_present(r, ("timestamp", "ended_at", "finished_at", "end_time", "end", "time"))
        )
        duration = parse_duration(
            first_present(r, ("duration", "duration_s", "duration_seconds", "elapsed_s", "elapsed"))
        )
        if duration is None and start is not None and end is not None:
            duration = (end - start).total_seconds()
        if duration is None and start is None and end is not None:
            start = end

        run = first_present(r, ("run_dir", "run", "workspace", "work_dir"))
        if run is not None:
            run = Path(str(run)).name or str(run)

        kind = first_present(r, ("kind", "type", "category"))
        group = first_present(r, ("stage_id", "stage", "group", "phase", "step_group"))
        reason = first_present(r, ("reason", "note", "description", "message", "summary"))
        error = first_present(r, ("error", "exception"))

        out.append(
            {
                "step": step,
                "action": action,
                "outcome": outcome,
                "outcome_raw": str(raw_outcome) if raw_outcome is not None else "",
                "kind": str(kind) if kind is not None else "",
                "stage": str(group) if group is not None else None,
                "run": str(run) if run is not None else None,
                "reason": str(reason) if reason is not None else "",
                "error": str(error) if error is not None else "",
                "start": start.astimezone(local_tz) if start else None,
                "end": end.astimezone(local_tz) if end else None,
                "duration": duration,
            }
        )
    out.sort(key=lambda x: (x["step"], x["end"] or datetime.min.replace(tzinfo=timezone.utc)))
    return out


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def esc(text):
    """Escape text for matplotlib (avoid mathtext errors)."""
    return str(text).replace("$", r"\$").replace("\n", " ")


def truncate(text, max_chars):
    s = esc(text)
    return s if len(s) <= max_chars else s[: max_chars - 1] + "…"


def disp_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def wrap_text(text, width):
    """Wrap text by display width (CJK aware). Returns list of lines."""
    text = " ".join(str(text).split())
    if not text:
        return [""]
    lines, cur, cur_w = [], "", 0
    for ch in text:
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cur_w + w > width and cur:
            lines.append(cur)
            cur, cur_w = ch, w
        else:
            cur += ch
            cur_w += w
    if cur:
        lines.append(cur)
    return lines


def wrap_cell(text, width, max_lines):
    s = " ".join(str(text).split())
    if not s:
        return [""]
    lines = wrap_text(s, max(width, 4))
    if len(lines) <= max_lines:
        return lines
    lines = lines[:max_lines]
    last = lines[-1]
    if disp_width(last) > width - 1:
        last = last[:-1]
    lines[-1] = last + "…"
    return lines


def fmt_dur(seconds):
    if seconds is None:
        return "–"
    s = float(seconds)
    if s < 60:
        return f"{s:.1f}s"
    if s < 3600:
        return f"{s/60:.1f}m"
    return f"{s/3600:.2f}h"


def fmt_time(dt, with_date=True):
    if dt is None:
        return "–"
    return dt.strftime("%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S")


def plot_dt(dt):
    """Datetimes are stored in local tz; drop tzinfo so matplotlib plots wall-clock time."""
    if dt is None:
        return None
    return dt.replace(tzinfo=None)


def plot_num(dt):
    return matplotlib.dates.date2num(plot_dt(dt))


# ---------------------------------------------------------------------------
# Drawing helpers
# ---------------------------------------------------------------------------


class Report:
    def __init__(self, pdf, labels, cjk, title, subtitle_note):
        self.pdf = pdf
        self.L = labels
        self.cjk = cjk
        self.title = title
        self.subtitle_note = subtitle_note
        self.page = 0
        self.total_pages = None  # filled at the end if needed

    def new_page(self, title, subtitle=None):
        self.page += 1
        fig = plt.figure(figsize=(11.69, 8.27), facecolor="white")
        fig.text(0.035, 0.965, esc(title), fontsize=15, fontweight="bold", color=DARK, va="top")
        if subtitle:
            fig.text(0.035, 0.928, esc(subtitle), fontsize=8.5, color=GRAY, va="top")
        fig.text(0.965, 0.965, esc(self.title), fontsize=8, color=GRAY, ha="right", va="top")
        fig.text(0.5, 0.018, esc(self.subtitle_note), fontsize=7, color=GRAY, ha="center")
        self._footer(fig)
        return fig

    def _footer(self, fig):
        fig.text(0.035, 0.018, f"{self.page}", fontsize=8, color=GRAY)

    def close(self, fig):
        fig.text(0.965, 0.018, "", fontsize=8, color=GRAY, ha="right")
        self.pdf.savefig(fig)
        plt.close(fig)


def style_axes(ax, title=None, xlabel=None, ylabel=None):
    ax.set_facecolor("white")
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color(GRID)
    ax.tick_params(colors=GRAY, labelsize=8)
    if title:
        ax.set_title(esc(title), fontsize=10.5, color=DARK, loc="left", pad=8)
    if xlabel:
        ax.set_xlabel(esc(xlabel), fontsize=8.5, color=GRAY)
    if ylabel:
        ax.set_ylabel(esc(ylabel), fontsize=8.5, color=GRAY)
    ax.grid(axis="x", color=GRID, linewidth=0.6, alpha=0.8)
    ax.set_axisbelow(True)


def kpi_cards(ax, cards):
    ax.set_xlim(0, len(cards))
    ax.set_ylim(0, 1)
    ax.axis("off")
    for i, (label, value, sub, color) in enumerate(cards):
        box = FancyBboxPatch(
            (i + 0.04, 0.06),
            0.92,
            0.88,
            boxstyle="round,pad=0.01,rounding_size=0.04",
            facecolor="#F6F8FA",
            edgecolor=color,
            linewidth=1.4,
        )
        ax.add_patch(box)
        ax.text(i + 0.5, 0.62, esc(value), ha="center", va="center", fontsize=19, fontweight="bold", color=color)
        ax.text(i + 0.5, 0.36, esc(label), ha="center", va="center", fontsize=8.5, color=DARK)
        if sub:
            ax.text(i + 0.5, 0.2, esc(sub), ha="center", va="center", fontsize=7.5, color=GRAY)


def stacked_barh(ax, labels, counts_by_outcome, L, title, xlabel=None):
    """labels: list bottom->top; counts_by_outcome: {outcome: list aligned}."""
    y = np.arange(len(labels))
    left = np.zeros(len(labels))
    for outcome in ("succeeded", "failed", "other"):
        vals = np.array(counts_by_outcome.get(outcome, [0] * len(labels)), dtype=float)
        if vals.sum() == 0:
            continue
        ax.barh(y, vals, left=left, color=COLORS[outcome], label=L[outcome], height=0.72, edgecolor="white", linewidth=0.5)
        for yi, (lx, v) in enumerate(zip(left, vals)):
            if v >= max(1, 0.03 * max(1, vals.max())) and v > 0:
                ax.text(lx + v / 2, yi, f"{int(v)}", ha="center", va="center", fontsize=6.5, color="white")
        left += vals
    ax.set_yticks(y)
    ax.set_yticklabels([truncate(x, 28) for x in labels], fontsize=7.5)
    style_axes(ax, title=title, xlabel=xlabel or L["col_counts"])
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.grid(axis="y", visible=False)
    if (left > 0).any():
        ax.set_xlim(0, left.max() * 1.12)
    ax.legend(loc="lower right", fontsize=7, frameon=False)


def draw_table(ax, columns, rows):
    """Draw a wrapped table filling ax. Columns: list of (header, width_frac, max_lines).
    rows: list of list of strings. Returns number of overflow rows (0 if all fit)."""
    if not rows:
        ax.axis("off")
        return 0
    total_units = 205.0
    cols = [(h, max(4, int(w * total_units) - 2), m) for h, w, m in columns]
    widths = [w for _, w, _ in columns]
    x_edges = np.concatenate([[0.0], np.cumsum(widths)]) / sum(widths)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    line_h = 0.0195
    pad = 0.003
    top = 0.985
    header_h = 0.028

    # header
    ax.add_patch(plt.Rectangle((0, top - header_h), 1, header_h, facecolor=ACCENT, edgecolor="none"))
    for i, (hdr, ch_w, _) in enumerate(cols):
        ax.text(
            (x_edges[i] + x_edges[i + 1]) / 2,
            top - header_h / 2,
            esc(hdr),
            ha="center",
            va="center",
            fontsize=7.5,
            fontweight="bold",
            color="white",
        )

    y = top - header_h
    drawn = 0
    for ri, row in enumerate(rows):
        wrapped = [
            wrap_cell(row[i] if i < len(row) else "", cols[i][1], cols[i][2]) for i in range(len(cols))
        ]
        n_lines = max(len(w) for w in wrapped)
        row_h = n_lines * line_h + 2.5 * pad
        if y - row_h < 0.0:
            break
        if ri % 2 == 0:
            ax.add_patch(plt.Rectangle((0, y - row_h), 1, row_h, facecolor="#F3F6F9", edgecolor="none"))
        for ci, lines in enumerate(wrapped):
            x = x_edges[ci] + 0.004
            for li, line in enumerate(lines):
                ax.text(
                    x,
                    y - pad - (li + 0.5) * line_h,
                    esc(line),
                    fontsize=6.6,
                    va="center",
                    ha="left",
                    color=DARK,
                )
        ax.plot([0, 1], [y - row_h, y - row_h], color=GRID, linewidth=0.4)
        y -= row_h
        drawn += 1
    return len(rows) - drawn


def paginate_table(report, rows, columns, title, subtitle=None):
    """Render table, automatically paginating when rows overflow a page."""
    remaining = rows
    page_idx = 0
    while remaining:
        fig = report.new_page(f"{title}" + (" (续)" if page_idx and report.cjk else (" (cont.)" if page_idx else "")), subtitle if page_idx == 0 else None)
        ax = fig.add_axes([0.035, 0.045, 0.93, 0.86])
        left = draw_table(ax, columns, remaining)
        report.close(fig)
        page_idx += 1
        if left == 0:
            break
        consumed = len(remaining) - left
        if consumed <= 0:
            break
        remaining = remaining[consumed:]


# ---------------------------------------------------------------------------
# Report pages
# ---------------------------------------------------------------------------


def page_overview(rep, recs, stats, L):
    n = len(recs)
    fig = rep.new_page(
        f"{'运行记录总览' if rep.cjk else 'Operations overview'} — {rep.title}",
        rep.subtitle_note,
    )
    gs = fig.add_gridspec(3, 2, left=0.105, right=0.965, top=0.885, bottom=0.06, height_ratios=[0.72, 1.0, 1.05], hspace=0.42, wspace=0.3)

    # KPI cards
    ax_kpi = fig.add_subplot(gs[0, :])
    span = stats["span"]
    span_txt = f"{fmt_dur(span)}" if span is not None else "–"
    if stats["t0"] and stats["t1"]:
        span_txt = f"{fmt_dur(span)}\n{stats['t0'].strftime('%m-%d %H:%M')} → {stats['t1'].strftime('%m-%d %H:%M')}"
    rate = stats["succeeded"] / n * 100 if n else 0.0
    cards = [
        (L["total"], f"{n}", f"{stats['steps']}", ACCENT),
        (L["succeeded"], f"{stats['succeeded']}", f"{rate:.1f}%", COLORS["succeeded"]),
        (L["failed"], f"{stats['failed']}", f"{stats['failed']/n*100:.1f}%" if n else "", COLORS["failed"]),
        (L["runs"], f"{stats['n_runs']}", "", "#7D3C98"),
        (L["span"], span_txt.splitlines()[0], span_txt.splitlines()[1] if "\n" in span_txt else "", "#B9770E"),
        (L["duration"], fmt_dur(stats["total_duration"]), "", "#117A65"),
    ]
    kpi_cards(ax_kpi, cards)

    # Outcome donut
    ax = fig.add_subplot(gs[1, 0])
    counts = [stats["succeeded"], stats["failed"], stats["other"]]
    labels = [f"{L[o]}  {c} ({c/n*100:.1f}%)" if n else L[o] for o, c in zip(("succeeded", "failed", "other"), counts)]
    nonzero = [(c, l, COLORS[o]) for c, l, o in zip(counts, labels, ("succeeded", "failed", "other")) if c > 0]
    if nonzero:
        vals = [x[0] for x in nonzero]
        wedges, _ = ax.pie(
            vals,
            colors=[x[2] for x in nonzero],
            startangle=90,
            counterclock=False,
            wedgeprops=dict(width=0.36, edgecolor="white", linewidth=1.5),
        )
        ax.text(0, 0.06, f"{n}", ha="center", va="center", fontsize=22, fontweight="bold", color=DARK)
        ax.text(0, -0.18, L["total"], ha="center", va="center", fontsize=8, color=GRAY)
        ax.legend(wedges, [x[1] for x in nonzero], loc="center left", bbox_to_anchor=(0.98, 0.5), frameon=False, fontsize=8.5)
    ax.set_title(esc(L["outcomes"]), fontsize=10.5, color=DARK, loc="left", pad=8)

    # Stages stacked bar
    ax = fig.add_subplot(gs[1, 1])
    stage_rows = stats["stage_rows"][:10]
    if stage_rows:
        labels_s = [s[0] for s in stage_rows][::-1]
        cb = {o: [s[1].get(o, 0) for s in stage_rows][::-1] for o in ("succeeded", "failed", "other")}
        stacked_barh(ax, labels_s, cb, L, L["by_stage"])
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["none"], ha="center", va="center", color=GRAY)

    # Top actions
    ax = fig.add_subplot(gs[2, 0])
    act_rows = stats["action_rows"][:10]
    if act_rows:
        labels_a = [s[0] for s in act_rows][::-1]
        cb = {o: [s[1].get(o, 0) for s in act_rows][::-1] for o in ("succeeded", "failed", "other")}
        stacked_barh(ax, labels_a, cb, L, L["top_actions"].format(n=min(10, len(act_rows))))
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["none"], ha="center", va="center", color=GRAY)

    # Top runs
    ax = fig.add_subplot(gs[2, 1])
    run_rows = stats["run_rows"][:10]
    if run_rows:
        labels_r = [s[0] for s in run_rows][::-1]
        cb = {o: [s[1].get(o, 0) for s in run_rows][::-1] for o in ("succeeded", "failed", "other")}
        stacked_barh(ax, labels_r, cb, L, L["run_counts"])
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["no_runs"], ha="center", va="center", color=GRAY)

    rep.close(fig)


def page_timeline(rep, recs, stats, L):
    if not stats["has_time"]:
        fig = rep.new_page(L["timeline"], L["no_time"])
        rep.close(fig)
        return
    fig = rep.new_page(L["timeline"], L["timeline_sub"])
    gs = fig.add_gridspec(2, 1, left=0.135, right=0.965, top=0.88, bottom=0.07, height_ratios=[1.15, 1.0], hspace=0.45)

    # Gantt per stage
    ax = fig.add_subplot(gs[0])
    timed = [r for r in recs if r["start"] or r["end"]]
    stages = stats["stage_order"]
    ypos = {s: i for i, s in enumerate(stages)}
    for r in timed:
        if r["stage"] not in ypos:
            continue
        y = ypos[r["stage"]]
        color = COLORS[r["outcome"]]
        dur = r["duration"] or 0.0
        start = r["start"] or r["end"]
        end = r["end"] or start
        if dur > 0 and start is not None:
            ax.barh(y, dur / 86400.0, left=plot_num(start), height=0.62, color=color, alpha=0.78, edgecolor="none")
        else:
            ax.plot([plot_num(start)], [y], marker="o", markersize=3.2, color=color, linestyle="none")
        if r["outcome"] == "failed":
            ax.plot([plot_num(end)], [y], marker="X", markersize=7, color="#7B0000", linestyle="none", markeredgecolor="white", markeredgewidth=0.6)
    x0, x1 = plot_num(stats["t0"]), plot_num(stats["t1"])
    pad = max((x1 - x0) * 0.02, 0.002)
    ax.set_xlim(x0 - pad, x1 + pad)
    ax.set_yticks(range(len(stages)))
    ax.set_yticklabels([truncate(s, 22) for s in stages], fontsize=8)
    ax.invert_yaxis()
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%m-%d %H:%M"))
    for lbl in ax.get_xticklabels():
        lbl.set_rotation(20)
        lbl.set_ha("right")
    ax.set_facecolor("white")
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("left", "bottom"):
        ax.spines[spine].set_color(GRID)
    ax.grid(axis="x", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.tick_params(colors=GRAY, labelsize=8)
    ax.set_title(esc(("各阶段操作耗时（甘特图）" if rep.cjk else "Operation durations by stage (Gantt)")), fontsize=10.5, color=DARK, loc="left", pad=8)

    # legend
    from matplotlib.lines import Line2D
    present = [o for o in ("succeeded", "failed", "other") if any(r["outcome"] == o for r in recs)]
    handles = [Line2D([0], [0], color=COLORS[o], lw=6, label=L[o]) for o in present]
    if "failed" in present:
        handles.append(Line2D([0], [0], marker="X", color="none", markerfacecolor="#7B0000", markersize=7, label="X = " + L["failed"]))
    ax.legend(handles=handles, loc="lower right", bbox_to_anchor=(1.0, 1.02), fontsize=7, frameon=False, ncol=len(handles))

    # Step progression
    ax2 = fig.add_subplot(gs[1])
    steps = [r["step"] for r in timed]
    times = [plot_num(r["end"] or r["start"]) for r in timed]
    outcomes = [r["outcome"] for r in timed]
    for o in ("other", "succeeded", "failed"):
        xs = [t for t, oo in zip(times, outcomes) if oo == o]
        ys = [s for s, oo in zip(steps, outcomes) if oo == o]
        if xs:
            size = 26 if o == "failed" else 14
            marker = "X" if o == "failed" else "o"
            ax2.scatter(xs, ys, s=size, color=COLORS[o], marker=marker, label=L[o], alpha=0.9, edgecolors="none", zorder=3 if o == "failed" else 2)
    ax2.set_xlim(x0 - pad, x1 + pad)
    ax2.xaxis_date()
    ax2.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%m-%d %H:%M"))
    for lbl in ax2.get_xticklabels():
        lbl.set_rotation(20)
        lbl.set_ha("right")
    style_axes(ax2, title=L["step_progress"], xlabel=L["time"], ylabel=L["step"])
    ax2.grid(axis="x", color=GRID, linewidth=0.6)
    ax2.legend(loc="lower right", fontsize=7, frameon=False)
    rep.close(fig)


def page_runs(rep, recs, stats, L):
    fig = rep.new_page(L["runs_title"], L["runs_sub"])
    gs = fig.add_gridspec(1, 2, left=0.115, right=0.94, top=0.87, bottom=0.6, height_ratios=[1.0], wspace=0.42)

    # Runs counts
    ax = fig.add_subplot(gs[0, 0])  # noqa: run chart left
    run_rows = stats["run_rows_all"]
    if run_rows:
        run_rows = run_rows[:15]
        labels_r = [s[0] for s in run_rows][::-1]
        cb = {o: [s[1].get(o, 0) for s in run_rows][::-1] for o in ("succeeded", "failed", "other")}
        title_r = L["run_counts"] + (" (Top 15)" if len(stats["run_rows_all"]) > 15 else "")
        stacked_barh(ax, labels_r, cb, L, title_r)
        plt.setp(ax.get_yticklabels(), fontsize=7.5)
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["no_runs"], ha="center", va="center", color=GRAY)

    # Run spans
    ax = fig.add_subplot(gs[0, 1])  # noqa: run spans right
    if stats["run_spans"]:
        spans = sorted(
            stats["run_spans"].items(), key=lambda kv: (kv[1][1] - kv[1][0]).total_seconds(), reverse=True
        )[:15]
        spans = spans[::-1]
        for i, (name, (t0, t1, cnt)) in enumerate(spans):
            start = plot_num(t0)
            width = max((t1 - t0).total_seconds() / 86400.0, 1e-5)
            ax.barh(i, width, left=start, height=0.65, color=ACCENT, alpha=0.8)
            ax.text(start + width, i, f"  {fmt_dur((t1-t0).total_seconds())}", va="center", ha="left", fontsize=6.8, color=GRAY)
        ax.set_yticks(range(len(spans)))
        ax.set_yticklabels([truncate(n, 20) for n, _ in spans], fontsize=7.5)
        ax.invert_yaxis()
        x0, x1 = plot_num(stats["t0"]), plot_num(stats["t1"])
        pad = max((x1 - x0) * 0.02, 0.002)
        ax.set_xlim(x0 - pad, x1 + pad * 8)
        ax.xaxis_date()
        ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%m-%d %H:%M"))
        for lbl in ax.get_xticklabels():
            lbl.set_rotation(20)
            lbl.set_ha("right")
        style_axes(ax, title=L["run_spans"] + (" (Top 15)" if len(stats["run_spans"]) > 15 else ""), xlabel=L["time"])
    elif not stats["has_time"]:
        ax.axis("off")
        ax.text(0.5, 0.5, L["no_time"], ha="center", va="center", color=GRAY)
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["no_runs"], ha="center", va="center", color=GRAY)

    # Slowest operations
    ax = fig.add_axes([0.3, 0.075, 0.62, 0.375])
    slow = stats["slowest"]
    if slow:
        labels_s = [f"{r['step']}: {r['action']}" + (f" [{r['stage']}]" if r["stage"] else "") for r in slow][::-1]
        vals = [max(r["duration"], 0.001) for r in slow][::-1]
        colors = [COLORS[r["outcome"]] for r in slow][::-1]
        y = np.arange(len(labels_s))
        ax.barh(y, vals, color=colors, height=0.72, edgecolor="white", linewidth=0.5)
        ax.set_xscale("log")
        ax.set_yticks(y)
        ax.set_yticklabels([truncate(x, 42) for x in labels_s], fontsize=6.8)
        for yi, v in zip(y, vals):
            ax.text(v * 1.08, yi, fmt_dur(v), va="center", ha="left", fontsize=6.8, color=GRAY)
        style_axes(ax, title=L["longest"].format(n=len(slow)), xlabel=L["dur_s"])
        ax.set_xlim(0.01, max(vals) * 5)
        ax.set_ylim(-0.7, len(labels_s) - 0.3)
    else:
        ax.axis("off")
        ax.text(0.5, 0.5, L["no_dur"], ha="center", va="center", color=GRAY)
    rep.close(fig)


def page_failures(rep, recs, stats, L):
    failed = [r for r in recs if r["outcome"] == "failed"]
    other = [r for r in recs if r["outcome"] == "other"]
    subtitle = L["failures_sub"].format(n=len(failed))
    if other:
        subtitle += f"  (+{len(other)} {L['other']})"
    fig = rep.new_page(L["failures"], subtitle)
    ax = fig.add_axes([0.035, 0.05, 0.93, 0.85])
    rows = []
    for r in failed + ([x for x in other if not x["outcome_raw"]] if not failed else []):
        msg = r["error"]
        if not msg and r["outcome"] == "other":
            msg = r["outcome_raw"] or r["reason"]
        rows.append(
            [
                str(r["step"]),
                fmt_time(r["end"]),
                r["run"] or L["none"],
                r["stage"] or L["none"],
                r["action"],
                msg or r["reason"],
            ]
        )
    if rows:
        cols = [
            (L["step"], 0.045, 1),
            (L["time"], 0.12, 1),
            (L["run"], 0.11, 1),
            (L["stage"], 0.11, 1),
            (L["action"], 0.2, 2),
            (L["error"], 0.415, 4),
        ]
        left = draw_table(ax, cols, rows[:28])
        if left > 0:
            ax.text(0.98, 0.005, f"+{left} …", ha="right", va="bottom", fontsize=7, color=GRAY)
    else:
        ax.axis("off")
        ax.text(0.5, 0.55, L["no_failures"], ha="center", va="center", fontsize=12, color=GRAY)
    rep.close(fig)


def page_details(rep, recs, stats, L):
    cols = [
        (L["step"], 0.045, 1),
        (L["time"], 0.115, 1),
        (L["run"], 0.105, 1),
        (L["stage"], 0.105, 1),
        (L["action"], 0.19, 2),
        (L["outcome"], 0.075, 1),
        (L["dur_s"], 0.06, 1),
        (L["reason"], 0.305, 2),
    ]
    rows = []
    for r in recs:
        rows.append(
            [
                str(r["step"]),
                fmt_time(r["end"]),
                r["run"] or "–",
                r["stage"] or "–",
                r["action"],
                L.get(r["outcome"], r["outcome"]),
                f"{r['duration']:.1f}" if r["duration"] is not None else "–",
                r["reason"] or r["error"] or "",
            ]
        )
    paginate_table(rep, rows, cols, L["details"])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(description="Render an operation log (JSONL/JSON) into a PDF report.")
    parser.add_argument("inputs", nargs="*", default=["operations.jsonl"], help="Input operation log file(s) (.jsonl or .json)")
    parser.add_argument("-o", "--output", help="Output PDF path (default: <input>_report.pdf)")
    parser.add_argument("--title", help="Report title (default: input file stem)")
    parser.add_argument("--lang", choices=("zh", "en"), default="zh", help="Label language")
    args = parser.parse_args(argv)

    inputs = [Path(p) for p in args.inputs]
    records = load_records(inputs)
    if not records:
        print("error: " + TEXT[args.lang]["no_records"], file=sys.stderr)
        return 1
    cjk = setup_fonts(args.lang)
    if not cjk:
        args.lang = "en"
    L = TEXT[args.lang]
    recs = normalize(records)

    # Stats
    outcomes = Counter(r["outcome"] for r in recs)
    times = [t for r in recs for t in (r["start"], r["end"]) if t]
    t0 = min(times) if times else None
    t1 = max(times) if times else None
    durs = [r["duration"] for r in recs if r["duration"] is not None]
    local_tz = datetime.now().astimezone().tzinfo

    def group_rows(key_field):
        groups = {}
        order = []
        for r in recs:
            key = r[key_field] or L["none"]
            if key not in groups:
                groups[key] = Counter()
                order.append(key)
            groups[key][r["outcome"]] += 1
        out = [(k, c, sum(c.values())) for k, c in groups.items()]
        return out

    stage_groups = group_rows("stage")
    action_groups = group_rows("action")
    run_groups = group_rows("run")

    stage_order = sorted(
        [k for k, _, _ in stage_groups if k != L["none"]],
        key=lambda s: min((r["end"] or r["start"]) for r in recs if (r["stage"] or "") == s and (r["end"] or r["start"])),
    ) if any(r["end"] or r["start"] for r in recs) else [k for k, _, _ in stage_groups]
    if any((r["stage"] or L["none"]) == L["none"] for r in recs):
        stage_order.append(L["none"])

    run_spans = {}
    for name in {r["run"] for r in recs if r["run"]}:
        ts = [t for r in recs if r["run"] == name for t in (r["start"], r["end"]) if t]
        if ts:
            run_spans[name] = (min(ts), max(ts), sum(1 for r in recs if r["run"] == name))

    slowest = sorted([r for r in recs if r["duration"] is not None], key=lambda r: r["duration"], reverse=True)[:15]

    def _run_sort_key(item):
        name = item[0]
        ts = [t for r in recs if r["run"] == name for t in (r["end"], r["start"]) if t]
        return (0, min(ts)) if ts else (1, datetime.max.replace(tzinfo=timezone.utc))

    stats = {
        "n": len(recs),
        "succeeded": outcomes.get("succeeded", 0),
        "failed": outcomes.get("failed", 0),
        "other": outcomes.get("other", 0),
        "steps": f"{L['step']} {min(r['step'] for r in recs)}–{max(r['step'] for r in recs)}",
        "n_runs": len({r["run"] for r in recs if r["run"]}),
        "t0": t0,
        "t1": t1,
        "span": (t1 - t0).total_seconds() if t0 and t1 else None,
        "total_duration": sum(d for d in durs if d >= 0) if durs else None,
        "has_time": t0 is not None,
        "stage_rows": sorted(stage_groups, key=lambda x: x[2], reverse=True),
        "action_rows": sorted(action_groups, key=lambda x: x[2], reverse=True),
        "run_rows": sorted(run_groups, key=lambda x: x[2], reverse=True),
        "run_rows_all": sorted(run_groups, key=_run_sort_key),
        "run_spans": run_spans,
        "slowest": slowest,
        "stage_order": stage_order,
    }

    if args.output:
        out_path = Path(args.output)
    else:
        base = inputs[0].with_suffix("") if inputs else Path("operations")
        out_path = base.parent / f"{base.name}_report.pdf"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    title = args.title or (inputs[0].stem if inputs else "operations")
    subtitle_note = L["time_local"].format(tz=str(local_tz or "UTC"))
    if t0 and t1:
        subtitle_note = f"{fmt_time(t0)} → {fmt_time(t1)}  |  " + subtitle_note

    with PdfPages(out_path) as pdf:
        rep = Report(pdf, L, cjk, title, subtitle_note)
        page_overview(rep, recs, stats, L)
        page_timeline(rep, recs, stats, L)
        page_runs(rep, recs, stats, L)
        page_failures(rep, recs, stats, L)
        page_details(rep, recs, stats, L)
        d = pdf.infodict()
        d["Title"] = f"{title} operation report"
        d["Creator"] = "plot_operations_pdf.py"

    print(f"wrote {out_path} ({rep.page} pages, {len(recs)} records)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
