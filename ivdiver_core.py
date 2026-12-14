"""
IV Deep Diver - core logic (no Streamlit imports, so it can be tested alone).

Runs single_analyzer.js (which downloads the latest PvPoke files live) for one
Pokemon against the whole live rankings (Great or Ultra League), then turns the raw results into the
same breakpoint / bulkpoint entries the Word report used.
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile

import requests

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ANALYZER = os.path.join(APP_DIR, "single_analyzer.js")

# PVPOKE_BASE is only for testing against a mirror; normally pvpoke.com.
BASE = os.environ.get("PVPOKE_BASE", "https://pvpoke.com").rstrip("/")

# CP cap -> display name. Great League is the default.
LEAGUES = {1500: "Great League", 2500: "Ultra League"}


def rankings_url(league):
    return f"{BASE}/data/rankings/all/overall/rankings-{league}.json"


PROGRESS_RE = re.compile(r"(\d+)\s*/\s*(\d+)\s+analyzed")


class AnalysisError(Exception):
    pass


# -------------------------------------
# Pokemon list for the search box
# -------------------------------------

def fetch_pokemon_options(league=1500):
    """[(speciesId, speciesName), ...] in rankings order, from live rankings."""
    try:
        res = requests.get(rankings_url(league), timeout=30)
        res.raise_for_status()
        data = res.json()
    except Exception as err:
        raise AnalysisError(
            f"Couldn't load the Pokémon list from PvPoke ({err})."
        )

    return [(e["speciesId"], e["speciesName"]) for e in data]


# -------------------------------------
# Run the analysis
# -------------------------------------

def run_analysis(species_id, on_progress=None, league=1500):
    """
    Analyze species_id against the whole live rankings for that league
    (1500 = Great League, 2500 = Ultra League).
    on_progress(done, total) is called as matchups complete.
    Returns (results, failures, spreads).
    """
    node = shutil.which("node")

    if not node:
        raise AnalysisError(
            "Node.js isn't installed on this server, so the analysis can't run."
        )

    out_fd, out_path = tempfile.mkstemp(suffix=".json")
    os.close(out_fd)

    stderr_lines = []

    try:
        proc = subprocess.Popen(
            [node, ANALYZER, species_id, "ALL", out_path, str(league)],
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
        if os.path.exists(out_path):
            os.remove(out_path)

    if not payload["results"]:
        raise AnalysisError(
            "No matchups could be analyzed for that Pokémon."
        )

    return payload["results"], payload["failures"], payload.get("spreads", [])


# -------------------------------------
# Same logic as ivDiverSingle.py
# -------------------------------------

def build_flips(shield_tiers):
    """(confirmed, possible): shield scenarios that flip / may flip."""
    confirmed = []
    possible = []

    for shield in ["0s", "1s", "2s"]:
        tier = shield_tiers.get(shield, 4)

        if tier in [1, 2]:
            confirmed.append(shield)
        elif tier == 3:
            possible.append(shield)

    return confirmed, possible


EPS = 1e-9  # float tolerance when comparing a stat to a threshold

CMP_NOTES = {
    # verdict -> (breakpoint note, CMP note)
    "BOTH": ("also requires CMP", "also requires breakpoint"),
    "CONFLICT": ("may be CMP-dependent", "may instead be breakpoint-dependent"),
}


def split_flips(bp):
    """
    Sort each flipped shield scenario into the breakpoint list, the CMP list,
    or both, using the analyzer's CMP-vs-breakpoint verdict.
    Returns (bp_side, cmp_side), each {"confirmed", "possible", "marks"}.
    """
    verdicts = bp.get("cmpVerdict") or {}
    bp_side = {"confirmed": [], "possible": [], "marks": {}}
    cmp_side = {"confirmed": [], "possible": [], "marks": {}}

    for shield in ["0s", "1s", "2s"]:
        tier = bp["shieldTiers"].get(shield, 4)

        if tier not in (1, 2, 3):
            continue

        state = "confirmed" if tier in (1, 2) else "possible"
        verdict = verdicts.get(shield)

        if verdict == "CMPONLY":
            cmp_side[state].append(shield)
            continue

        if verdict in CMP_NOTES:
            bp_note, cmp_note = CMP_NOTES[verdict]

            # Conflicting checks can't be called either way: "may flip"
            if verdict == "CONFLICT":
                state = "possible"

            bp_side[state].append(shield)
            bp_side["marks"][shield] = bp_note
            cmp_side[state].append(shield)
            cmp_side["marks"][shield] = cmp_note
            continue

        # no CMP involvement found: exactly as before
        bp_side[state].append(shield)

    return bp_side, cmp_side


def make_cmp_entry(data, side):
    """One CMP-section row for opponent data['pokeB'] (no fast move involved)."""
    low = data["cmp"]["atkLow"]
    high = data["cmp"]["atkHigh"]

    if high > low + EPS:
        lo_s, hi_s = fmt_pair(low, high)
        detail = f"around {lo_s}-{hi_s} atk"
    else:
        high = None
        detail = f"around {low:.2f} atk"

    return {
        "opponent": data["pokeB"],
        "move": None,
        "detail": detail,
        "confirmed": side["confirmed"],
        "possible": side["possible"],
        "marks": side["marks"],
        # beating B's attack takes strictly MORE attack (a tie gives neither
        # side priority)
        "stat": "atk",
        "strict": True,
        "low": low,
        "high": high,
    }


def build_report(results):
    breakpoints = []
    bulkpoints = []
    cmps = []
    breakpoint_move = None

    for data in results:
        bp = data["breakpoint"]
        bk = data["bulkpoint"]

        if bp["exists"] and bp["overallTier"] < 4:
            bp_side, cmp_side = split_flips(bp)

            if bp_side["confirmed"] or bp_side["possible"]:
                if breakpoint_move is None:
                    breakpoint_move = bp["fastMove"]

                if bp["guaranteedBP"] > 0:
                    detail = (
                        f"around {bp['defaultBP']:.2f} atk, "
                        f"guaranteed at {bp['guaranteedBP']:.2f} atk"
                    )
                else:
                    detail = (
                        f"around {bp['defaultBP']:.2f} atk, "
                        f"cannot be guaranteed"
                    )

                breakpoints.append({
                    "opponent": data["pokeB"],
                    "move": None,
                    "detail": detail,
                    "confirmed": bp_side["confirmed"],
                    "possible": bp_side["possible"],
                    "marks": bp_side["marks"],
                    # raw thresholds for the IV tools: the lower number is the
                    # minimum, the higher one is the "guaranteed" version
                    "stat": "atk",
                    "low": bp["defaultBP"],
                    "high": bp["guaranteedBP"] if bp["guaranteedBP"] > 0 else None,
                })

            if cmp_side["confirmed"] or cmp_side["possible"]:
                cmps.append(make_cmp_entry(data, cmp_side))

        # Full CMP analysis (matchups the breakpoint step didn't check):
        # FULL = CMP-dependent, MAY = may flip
        scenarios = (data.get("cmp") or {}).get("scenarios") or {}
        full = [s for s in ["0s", "1s", "2s"] if scenarios.get(s) == "FULL"]
        may = [s for s in ["0s", "1s", "2s"] if scenarios.get(s) == "MAY"]

        if full or may:
            cmps.append(
                make_cmp_entry(
                    data, {"confirmed": full, "possible": may, "marks": {}}
                )
            )

        if bk["exists"] and bk["overallTier"] < 4:
            confirmed, possible = build_flips(bk["shieldTiers"])

            if bk["likelyBK"] > 0:
                detail = (
                    f"around {bk['highrankBK']:.2f}"
                    f"-{bk['likelyBK']:.2f} def"
                )
            else:
                detail = (
                    f"around {bk['highrankBK']:.2f} def, "
                    f"only reachable vs. high rank"
                )

            bulkpoints.append({
                "opponent": data["pokeB"],
                "move": bk["fastMove"],
                "detail": detail,
                "confirmed": confirmed,
                "possible": possible,
                "marks": {},
                "stat": "def",
                "low": bk["highrankBK"],
                "high": bk["likelyBK"] if bk["likelyBK"] > 0 else None,
            })

    return {
        "pokemon": results[0]["pokeA"] if results else "",
        "breakpoint_move": breakpoint_move,
        "breakpoints": breakpoints,
        "bulkpoints": bulkpoints,
        "cmps": cmps,
        "analyzed": len(results),
    }


# -------------------------------------
# IV spreads, requirements, check / optimize
# -------------------------------------

class Spread:
    """One IV spread at its highest level that fits under the league CP cap."""

    __slots__ = (
        "atk_iv", "def_iv", "hp_iv", "level", "cp",
        "atk", "def_", "hp", "product", "rank",
    )

    def __init__(self, row):
        (self.atk_iv, self.def_iv, self.hp_iv, self.level, self.cp,
         self.atk, self.def_, self.hp) = row
        self.product = self.atk * self.def_ * self.hp
        self.rank = None

    def stat(self, name):
        return self.atk if name == "atk" else self.def_

    def sort_key(self):
        # Highest stat product first; ties go to higher HP.
        return (-round(self.product, 4), -self.hp, -self.hp_iv)


def load_spreads(raw_rows):
    """Spread objects ranked 1..N by stat product (ties -> higher HP)."""
    spreads = [Spread(row) for row in raw_rows]
    spreads.sort(key=Spread.sort_key)

    for i, sp in enumerate(spreads, start=1):
        sp.rank = i

    return spreads


def build_requirements(picks):
    """
    picks: [(entry, strong)] -> requirement dicts.
    Not strong: the lower of the two listed stats. Strong (guarantee /
    strengthen): the higher one.
    """
    reqs = []

    for entry, strong in picks:
        use_high = bool(strong) and entry["high"] is not None

        reqs.append({
            "stat": entry["stat"],
            "needed": entry["high"] if use_high else entry["low"],
            "strong": use_high,
            "opponent": entry["opponent"],
            "move": entry["move"],
            # CMP targets must be beaten, not just matched
            "strict": bool(entry.get("strict")),
        })

    return reqs


def meets(spread, req):
    actual = spread.stat(req["stat"])

    if req.get("strict"):
        return actual > req["needed"] + EPS

    return actual >= req["needed"] - EPS


def find_spread(spreads, atk_iv, def_iv, hp_iv):
    for sp in spreads:
        if sp.atk_iv == atk_iv and sp.def_iv == def_iv and sp.hp_iv == hp_iv:
            return sp
    return None


def optimize(spreads, reqs):
    """
    Highest-ranked spread meeting every requirement.
    Returns {"ok": True, "best", "count", "need_atk", "need_def"} or
    {"ok": False, ...why...}.
    """
    need_atk = max([r["needed"] for r in reqs if r["stat"] == "atk"], default=0)
    need_def = max([r["needed"] for r in reqs if r["stat"] == "def"], default=0)

    # The deciding attack target is "more than" if any CMP target sits at it
    atk_strict = any(
        r.get("strict") and r["stat"] == "atk" and r["needed"] >= need_atk - EPS
        for r in reqs
    )

    def atk_ok(sp):
        if atk_strict:
            return sp.atk > need_atk + EPS
        return sp.atk >= need_atk - EPS

    qualifying = [
        sp for sp in spreads
        if atk_ok(sp) and sp.def_ >= need_def - EPS
    ]

    if qualifying:
        return {
            "ok": True,
            "best": qualifying[0],  # spreads are already in rank order
            "count": len(qualifying),
            "need_atk": need_atk,
            "need_def": need_def,
            "atk_strict": atk_strict,
        }

    max_atk = max(sp.atk for sp in spreads)
    max_def = max(sp.def_ for sp in spreads)

    return {
        "ok": False,
        "need_atk": need_atk,
        "need_def": need_def,
        "atk_strict": atk_strict,
        "max_atk": max_atk,
        "max_def": max_def,
        "atk_alone": max_atk > need_atk + EPS if atk_strict else need_atk <= max_atk + EPS,
        "def_alone": need_def <= max_def + EPS,
    }


# -------------------------------------
# HTML rendering
# -------------------------------------

def fmt_pair(a, b):
    """Two stats at 2 decimals, or more if they'd otherwise look identical."""
    if f"{a:.2f}" == f"{b:.2f}" and abs(a - b) > 1e-12:
        return f"{a:.4f}", f"{b:.4f}"
    return f"{a:.2f}", f"{b:.2f}"


def render_header(title, subtitle, count, anchor=None):
    id_attr = f' id="{anchor}"' if anchor else ""
    return (
        f'<div class="section-head"{id_attr}>'
        f"<h2>{html.escape(title)}</h2>"
        f'<span class="count">{count}</span>'
        "</div>"
        f'<div class="section-sub">{html.escape(subtitle)}</div>'
    )


def render_chips(e):
    """Shield-scenario chips; a * marks scenarios that carry a CMP note."""
    marks = e.get("marks") or {}

    def star(s):
        return "*" if s in marks else ""

    return "".join(
        f'<span class="chip on">{html.escape(s)}{star(s)}</span>'
        for s in e["confirmed"]
    ) + "".join(
        f'<span class="chip maybe">may flip {html.escape(s)}{star(s)}</span>'
        for s in e["possible"]
    )


def mark_note(e):
    """Plain-text footnote for the starred scenarios ('' if none)."""
    marks = e.get("marks") or {}

    if not marks:
        return ""

    notes = list(dict.fromkeys(marks.values()))

    if len(notes) == 1:
        return f"* {notes[0]}"

    return "* " + "; ".join(f"{s}: {note}" for s, note in marks.items())


def render_row_info(e):
    """Numbers + flip chips shown beside a breakpoint/bulkpoint checkbox."""
    note = mark_note(e)
    note_html = (
        f'<div class="mark-note">{html.escape(note)}</div>' if note else ""
    )

    return (
        '<div class="row-info">'
        f'<div class="detail">{html.escape(e["detail"])}</div>'
        f'<div class="chips inline">{render_chips(e)}</div>'
        f"{note_html}"
        "</div>"
    )


def requirement_label(req):
    if req["strong"]:
        return "guaranteed" if req["stat"] == "atk" else "strengthened"
    return "minimum"


def render_requirement_rows(spread, reqs):
    """One row per requirement showing whether `spread` meets it."""
    rows = []

    for req in reqs:
        actual = spread.stat(req["stat"])
        ok = meets(spread, req)
        need_s, actual_s = fmt_pair(req["needed"], actual)

        move = (
            f'<span class="move">{html.escape(req["move"])}</span>'
            if req["move"]
            else ""
        )

        chip = (
            f'<span class="chip on">Meets · {actual_s}</span>'
            if ok
            else f'<span class="chip miss">Short · {actual_s}</span>'
        )

        rows.append(
            '<div class="entry">'
            '<div class="entry-main">'
            f'<div class="opp">{html.escape(req["opponent"])}{move}</div>'
            f'<div class="detail">Needs {"more than " if req.get("strict") else ""}{need_s} {req["stat"]} '
            f"({requirement_label(req)})</div>"
            "</div>"
            f'<div class="chips">{chip}</div>'
            "</div>"
        )

    return '<div class="entries">' + "".join(rows) + "</div>"


def level_str(level):
    return f"{level:g}"


def render_spread_card(label, spread, total, note=""):
    return (
        '<div class="rec">'
        f'<div class="rec-label">{html.escape(label)}</div>'
        f'<div class="rec-ivs">{spread.atk_iv} / {spread.def_iv} / {spread.hp_iv}</div>'
        '<div class="rec-sub">Attack / Defense / HP IVs</div>'
        '<div class="rec-facts">'
        f'<div><b>Level {level_str(spread.level)}</b><span>CP {spread.cp}</span></div>'
        f'<div><b>{spread.atk:.2f}</b><span>Attack</span></div>'
        f'<div><b>{spread.def_:.2f}</b><span>Defense</span></div>'
        f'<div><b>{spread.hp}</b><span>HP</span></div>'
        f'<div><b>#{spread.rank:,}</b><span>Rank/{total:,}</span></div>'
        "</div>"
        f'{note}'
        "</div>"
    )


def describe_infeasible(res):
    parts = []

    if not res["atk_alone"]:
        parts.append(
            f"Your attack targets need {'more than ' if res.get('atk_strict') else ''}"
            f"{res['need_atk']:.2f} Attack, but this "
            f"Pokémon tops out at {res['max_atk']:.2f}."
        )

    if not res["def_alone"]:
        parts.append(
            f"Your defense targets need {res['need_def']:.2f} Defense, but this "
            f"Pokémon tops out at {res['max_def']:.2f}."
        )

    if res["atk_alone"] and res["def_alone"]:
        parts.append(
            f"Either target is reachable on its own ({res['need_atk']:.2f} Attack "
            f"or {res['need_def']:.2f} Defense), but no IV spread reaches both "
            "at once."
        )

    return " ".join(parts)
