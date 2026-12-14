"""
Meta Diver - core logic (no Streamlit imports, so it can be tested alone).

Takes a list of Pokemon (a "meta"), runs every one of them against all the
others in a single Node process (single_analyzer.js META mode, which downloads
the latest PvPoke files live), and turns the raw results into the same
breakpoint / bulkpoint entries the IV Deep Diver uses. Also builds the PDF.
"""

import html
import io
import json
import os
import re
import shutil
import subprocess
import tempfile

import ivdiver_core as core
from ivdiver_core import AnalysisError, PROGRESS_RE

MAX_META_SIZE = 60  # N Pokemon means N x (N-1) simulated matchups


# -------------------------------------
# Reading a pasted meta
# -------------------------------------

def _norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def build_lookup(options):
    """
    Map every spelling we accept -> speciesId.
    Accepts the species id ("stunfisk_galarian"), the display name
    ("Stunfisk (Galarian)"), and the natural spoken form ("Galarian Stunfisk",
    "Shadow Machamp").
    """
    lookup = {}

    for sid, name in options:
        lookup.setdefault(_norm(sid), sid)
        lookup.setdefault(_norm(name), sid)

        m = re.match(r"^(.*?)\s*\((.+)\)\s*$", name)
        if m:
            base, tag = m.group(1), m.group(2)
            lookup.setdefault(_norm(f"{tag} {base}"), sid)

    return lookup


_SPLIT_RE = re.compile(r"[\n\r,;|\t•·]+")
_BULLET_RE = re.compile(r"^\s*(?:[-*–—]+|\d+[.)])\s+")


def parse_meta_text(text, lookup):
    """
    Split pasted text (one per line, or separated by commas/semicolons) and
    match each piece against the Pokemon list.
    Returns (species_ids in order without duplicates, unmatched pieces).
    """
    found = []
    unmatched = []

    for piece in _SPLIT_RE.split(text or ""):
        piece = _BULLET_RE.sub("", piece).strip()

        if not piece:
            continue

        sid = lookup.get(_norm(piece))

        if sid:
            if sid not in found:
                found.append(sid)
        else:
            unmatched.append(piece)

    return found, unmatched


# -------------------------------------
# Run the analysis
# -------------------------------------

def run_meta_analysis(species_ids, names, on_progress=None, league=1500):
    """
    Analyze every Pokemon in species_ids against the whole list, mirror matches included.
    on_progress(done, total) is called as matchups complete.
    Returns [{"id", "name", "report", "failures"}, ...] in the input order.
    """
    if len(species_ids) < 2:
        raise AnalysisError("Add at least two Pokémon to build a meta.")

    node = shutil.which("node")

    if not node:
        raise AnalysisError(
            "Node.js isn't installed on this server, so the analysis can't run."
        )

    list_fd, list_path = tempfile.mkstemp(suffix=".json")
    out_fd, out_path = tempfile.mkstemp(suffix=".json")
    os.close(out_fd)

    with os.fdopen(list_fd, "w", encoding="utf-8") as f:
        json.dump(list(species_ids), f)

    stderr_lines = []

    try:
        proc = subprocess.Popen(
            [node, core.ANALYZER, "META", list_path, out_path, str(league)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

        for line in proc.stderr:
            line = line.rstrip()
            stderr_lines.append(line)

            m = PROGRESS_RE.search(line)

            if m and on_progress:
                on_progress(int(m.group(1)), int(m.group(2)))

        proc.wait()

        if proc.returncode != 0:
            detail = next(
                (l for l in reversed(stderr_lines) if l.startswith("ERROR")),
                "\n".join(stderr_lines[-3:]),
            )
            raise AnalysisError(f"The analysis failed. {detail}")

        with open(out_path, encoding="utf-8") as f:
            payload = json.load(f)

    finally:
        for path in (list_path, out_path):
            if os.path.exists(path):
                os.remove(path)

    out = []

    for entry in payload["pokemon"]:
        sid = entry["speciesId"]
        report = core.build_report(entry["results"])

        out.append({
            "id": sid,
            "name": report["pokemon"] or names.get(sid, sid),
            "report": report,
            "failures": entry["failures"],
            "ok": bool(entry["results"]),
        })

    return out


# -------------------------------------
# Rendering (on-screen)
# -------------------------------------

def _note_html(e):
    note = core.mark_note(e)
    return f'<div class="mark-note">{html.escape(note)}</div>' if note else ""


def render_entries(entries):
    """Read-only list of breakpoint / bulkpoint rows."""
    if not entries:
        return '<div class="empty">None</div>'

    rows = []

    for e in entries:
        move = (
            f'<span class="move">{html.escape(e["move"])}</span>'
            if e["move"]
            else ""
        )
        rows.append(
            '<div class="entry"><div>'
            f'<span class="opp">{html.escape(e["opponent"])}</span>{move}'
            f'<div class="detail">{html.escape(e["detail"])}</div>'
            f"{_note_html(e)}</div>"
            f'<div class="chips">{core.render_chips(e)}</div></div>'
        )

    return f'<div class="entries">{"".join(rows)}</div>'


def render_pokemon_block(item):
    report = item["report"]
    bp_title = (
        f'{report["breakpoint_move"]} Breakpoints'
        if report["breakpoint_move"]
        else "Breakpoints"
    )

    return (
        f'<div class="mini-head">{html.escape(bp_title)}'
        f'<span class="count">{len(report["breakpoints"])}</span></div>'
        + render_entries(report["breakpoints"])
        + f'<div class="mini-head">Bulkpoints'
        f'<span class="count">{len(report["bulkpoints"])}</span></div>'
        + render_entries(report["bulkpoints"])
        + f'<div class="mini-head">CMP'
        f'<span class="count">{len(report["cmps"])}</span></div>'
        + render_entries(report["cmps"])
    )


# -------------------------------------
# PDF (same layout as the Word report)
# -------------------------------------

def _flip_text(e):
    marks = e.get("marks") or {}

    def star(s):
        return "*" if s in marks else ""

    return ", ".join(
        [s + star(s) for s in e["confirmed"]]
        + [f"may flip {s}{star(s)}" for s in e["possible"]]
    )


def build_pdf(meta_title, items):
    """Returns the PDF as bytes."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer

    base = getSampleStyleSheet()
    esc = html.escape

    h1 = ParagraphStyle("h1", parent=base["Heading1"], fontSize=20, spaceAfter=10)
    h2 = ParagraphStyle(
        "h2", parent=base["Heading2"], fontSize=14, spaceBefore=14, spaceAfter=4
    )
    label = ParagraphStyle(
        "label", parent=base["Normal"], fontName="Helvetica-Bold",
        fontSize=10.5, spaceBefore=6, spaceAfter=2,
    )
    line = ParagraphStyle(
        "line", parent=base["Normal"], fontSize=10, leading=13, leftIndent=0.3 * inch
    )
    flips = ParagraphStyle(
        "flips", parent=line, leftIndent=0.5 * inch, textColor="#555555",
        fontSize=9.5, leading=12,
    )

    title = (meta_title or "").strip()
    story = [Paragraph(esc(f"{title} Breakpoint Report" if title else "Breakpoint Report"), h1)]

    for item in items:
        report = item["report"]
        block = [Paragraph(esc(item["name"]), h2)]

        if not item["ok"]:
            block.append(Paragraph("Could not be analyzed.", line))
            story.append(KeepTogether(block))
            continue

        bp_label = (
            f'{report["breakpoint_move"]} Breakpoints:'
            if report["breakpoint_move"]
            else "Breakpoints:"
        )
        story.append(KeepTogether(block + [Paragraph(esc(bp_label), label)]))

        def add_entries(entries, with_move):
            if not entries:
                story.append(Paragraph("None", line))
                return

            for e in entries:
                head = e["opponent"] + (
                    f' - {e["move"]}' if with_move and e["move"] else ""
                )
                paras = [Paragraph(esc(f'{head}: {e["detail"]}'), line)]
                ft = _flip_text(e)
                if ft:
                    paras.append(Paragraph(esc(f"flips: {ft}"), flips))
                note = core.mark_note(e)
                if note:
                    paras.append(Paragraph(esc(note), flips))
                story.append(KeepTogether(paras))

        add_entries(report["breakpoints"], with_move=False)
        story.append(Paragraph("Bulkpoints:", label))
        add_entries(report["bulkpoints"], with_move=True)
        story.append(Paragraph("CMP:", label))
        add_entries(report["cmps"], with_move=False)
        story.append(Spacer(1, 6))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.9 * inch,
        rightMargin=0.9 * inch,
        topMargin=0.8 * inch,
        bottomMargin=0.8 * inch,
        title=f"{title} Breakpoint Report" if title else "Breakpoint Report",
    )
    doc.build(story)
    return buf.getvalue()
