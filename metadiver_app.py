import hashlib
import html
import os
import re
import threading
import time

import streamlit as st

import ivdiver_core as core
import metadiver_core as meta
import branding

try:  # drag-and-drop tiles; the rest of the app works without it
    from streamlit_sortables import sort_items
except Exception:  # pragma: no cover
    sort_items = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))

CACHE_TTL_SECONDS = 6 * 60 * 60
MAX_CACHED_METAS = 5

st.set_page_config(
    page_title="metaDiver",
    page_icon=branding.favicon(),
    layout="centered",
)

with open(os.path.join(APP_DIR, "style.css"), encoding="utf-8") as f:
    st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


# -------------------------------------
# Shared state / caching
# -------------------------------------

@st.cache_resource
def get_store():
    # One analysis at a time (each runs a Node process), plus a results cache
    return {"lock": threading.Lock(), "cache": {}}


@st.cache_data(ttl=3600, show_spinner=False)
def load_options(league):
    return core.fetch_pokemon_options(league)


def get_meta_results(ids, league, names, force=False):
    store = get_store()
    cache_key = (league, tuple(sorted(ids)))  # order-independent

    def fresh():
        entry = store["cache"].get(cache_key)
        if entry and time.time() - entry["ts"] < CACHE_TTL_SECONDS:
            return entry
        return None

    if not force:
        entry = fresh()
        if entry:
            return entry

    notice = st.empty()
    lock = store["lock"]

    if not lock.acquire(blocking=False):
        notice.info(
            "Another analysis is running. Yours will start as soon as it finishes."
        )
        lock.acquire()

    notice.empty()

    try:
        if not force:
            entry = fresh()
            if entry:
                return entry

        bar = st.progress(0.0, text="Downloading the latest PvPoke data…")

        def on_progress(done, total):
            bar.progress(
                min(done / total, 1.0),
                text=f"Analyzing matchups… {done:,} of {total:,}",
            )

        items = meta.run_meta_analysis(ids, names, on_progress, league=league)
        bar.empty()

        entry = {"ts": time.time(), "items": items}
        store["cache"][cache_key] = entry

        while len(store["cache"]) > MAX_CACHED_METAS:
            oldest = min(store["cache"], key=lambda k: store["cache"][k]["ts"])
            del store["cache"][oldest]

        return entry

    finally:
        lock.release()


# -------------------------------------
# League selector + header
# -------------------------------------

LEAGUE_CHOICES = {"Great League": 1500, "Ultra League": 2500}


def on_league_change():
    # Never let the selector end up empty (clicking the active option)
    if st.session_state.get("league_choice") is None:
        st.session_state["league_choice"] = st.session_state.get(
            "league_last", "Great League"
        )
    # Each league has its own meta, so go back to the builder
    st.session_state["stage"] = "build"


col_title, col_league = st.columns([3, 2.2], vertical_alignment="center")

league_choice = col_league.segmented_control(
    "League",
    options=list(LEAGUE_CHOICES),
    default="Great League",
    key="league_choice",
    on_change=on_league_change,
    label_visibility="collapsed",
) or st.session_state.get("league_last", "Great League")

st.session_state["league_last"] = league_choice
league = LEAGUE_CHOICES[league_choice]

col_title.markdown(
    branding.brand_html("metaDiver", "an ivDiver tool"), unsafe_allow_html=True
)

try:
    options = load_options(league)
except core.AnalysisError as err:
    st.error(str(err))
    st.stop()

names = dict(options)
lookup = meta.build_lookup(options)

list_key = f"meta_{league}"
if list_key not in st.session_state:
    st.session_state[list_key] = []

if "stage" not in st.session_state:
    st.session_state["stage"] = "build"


# -------------------------------------
# Meta list editing (all done in callbacks, before the page redraws)
# -------------------------------------

def add_ids(new_ids):
    """Add to this league's meta; returns how many were added."""
    current = st.session_state[list_key]
    added = 0

    for sid in new_ids:
        if sid in current:
            continue
        if len(current) >= meta.MAX_META_SIZE:
            break
        current.append(sid)
        added += 1

    return added


def on_add_pasted():
    found, unmatched = meta.parse_meta_text(
        st.session_state.get("paste_text", ""), lookup
    )
    already = [sid for sid in found if sid in st.session_state[list_key]]
    added = add_ids(found)
    over = len(found) - len(already) - added

    st.session_state["paste_result"] = {
        "added": added,
        "already": len(already),
        "unmatched": unmatched,
        "over": over,
    }
    # Keep unrecognized names in the box so they can be fixed and re-added
    st.session_state["paste_text"] = "\n".join(unmatched)


def on_add_selected():
    sid = st.session_state.get(f"add_select_{league}")
    if sid:
        add_ids([sid])
    st.session_state[f"add_select_{league}"] = None


def on_remove(sid):
    if sid in st.session_state[list_key]:
        st.session_state[list_key].remove(sid)


def on_remove_selected():
    sid = st.session_state.get(f"remove_select_{league}")
    if sid:
        on_remove(sid)
    st.session_state[f"remove_select_{league}"] = None


def on_clear():
    st.session_state[list_key] = []


SORT_STYLE = """
.sortable-component { background: transparent !important; border: none !important; padding: 0 !important; }
.sortable-container { background: transparent !important; border: none !important; padding: 0 !important; }
.sortable-container-body { background: transparent !important; padding: 0 !important; gap: 6px !important; }
.sortable-item {
  box-sizing: border-box !important;
  width: 100% !important;
  height: 40px !important;
  display: flex !important;
  align-items: center !important;
  margin: 0 !important;
  padding: 0 14px !important;
  background-color: #ffffff !important;
  color: #1f2933 !important;
  border: 1px solid #e7e2d9 !important;
  border-radius: 10px !important;
  font-size: 15px !important;
  font-weight: 600 !important;
  cursor: grab;
}
.sortable-item::before { content: "\\22EE\\22EE"; color: #9db4c6; margin-right: 12px; letter-spacing: -2px; }
.sortable-item:hover { background-color: #eef5fb !important; border-color: #93bddd !important; }
"""


def go(stage, force=False):
    st.session_state["stage"] = stage
    if force:
        st.session_state["meta_force"] = True


# -------------------------------------
# Page 1: build the meta
# -------------------------------------

def list_with_buttons(current):
    """Plain numbered list with ✕ buttons (used when drag-and-drop isn't available)."""
    with st.container(border=True, key="metalist"):
        left, right = st.columns(2)
        half = (len(current) + 1) // 2

        for col, chunk, start in (
            (left, current[:half], 1),
            (right, current[half:], half + 1),
        ):
            with col:
                for i, sid in enumerate(chunk, start=start):
                    c_name, c_x = st.columns([5, 1], vertical_alignment="center")
                    c_name.markdown(
                        f'<span class="num">{i}</span>'
                        f"<b>{html.escape(names.get(sid, sid))}</b>",
                        unsafe_allow_html=True,
                    )
                    c_x.button(
                        "✕",
                        key=f"rm|{league}|{sid}",
                        on_click=on_remove,
                        args=(sid,),
                    )


def build_page():
    st.markdown(
        '<p class="app-sub">Build a meta, then see every breakpoint and '
        f"bulkpoint each Pokémon has against the rest of it in {league_choice}, "
        "using live PvPoke rankings and its battle simulator.</p>",
        unsafe_allow_html=True,
    )

    current = st.session_state[list_key]

    st.markdown('<div class="step-label">Paste a list</div>', unsafe_allow_html=True)
    st.text_area(
        "Paste a list",
        key="paste_text",
        height=130,
        placeholder="One per line, or separated by commas:\nAzumarill, Medicham, Stunfisk (Galarian)…",
        label_visibility="collapsed",
    )
    st.button("Add to meta", on_click=on_add_pasted)

    result = st.session_state.pop("paste_result", None)

    if result:
        bits = []
        if result["added"]:
            bits.append(f'Added {result["added"]}.')
        if result["already"]:
            bits.append(f'{result["already"]} already in your meta.')
        if result["over"] > 0:
            bits.append(
                f"Stopped at {meta.MAX_META_SIZE} Pokémon (the maximum)."
            )
        if bits:
            st.success(" ".join(bits))
        if result["unmatched"]:
            st.warning(
                "Couldn't match: "
                + ", ".join(result["unmatched"])
                + ". They're still in the box above so you can fix the "
                "spelling and add them again."
            )

    st.markdown(
        '<div class="step-label">Or add one at a time</div>', unsafe_allow_html=True
    )
    st.selectbox(
        "Add a Pokémon",
        options=[sid for sid, _ in options if sid not in current],
        format_func=lambda sid: names[sid],
        index=None,
        placeholder="Start typing a Pokémon name…",
        label_visibility="collapsed",
        key=f"add_select_{league}",
        on_change=on_add_selected,
    )

    # ---- the running list ----
    count_html = f'<span class="count">{len(current)}</span>'
    st.markdown(
        f'<div class="step-label">Your meta {count_html}</div>',
        unsafe_allow_html=True,
    )

    if not current:
        st.markdown(
            '<div class="empty">Nothing here yet. Paste a list or pick '
            "Pokémon above and they'll show up here.</div>",
            unsafe_allow_html=True,
        )
    else:
        if sort_items is not None and len(current) >= 2:
            # One list: drag rows to reorder (uniform rows keep the drag
            # animation clean). Removal is a dropdown, like adding.
            st.selectbox(
                "Remove a Pokémon",
                options=list(current),
                format_func=lambda sid: names.get(sid, sid),
                index=None,
                placeholder="Remove a Pokémon…",
                label_visibility="collapsed",
                key=f"remove_select_{league}",
                on_change=on_remove_selected,
            )
            st.caption(
                "Drag a row to change its order. The results page follows "
                "this order."
            )
            label_to_id = {names.get(sid, sid): sid for sid in current}
            shown = [names.get(sid, sid) for sid in current]
            # New key whenever the set of Pokémon changes, so the list
            # resets cleanly after adding or removing one
            members = hashlib.md5("|".join(sorted(current)).encode()).hexdigest()[:10]
            dragged = sort_items(
                shown,
                direction="vertical",
                key=f"sort|{league}|{members}",
                custom_style=SORT_STYLE,
            )
            if dragged and sorted(dragged) == sorted(shown) and dragged != shown:
                current[:] = [label_to_id[l] for l in dragged]
        else:
            list_with_buttons(current)

    # ---- floating action bar ----
    n = len(current)

    with st.container(key="ivbar"):
        c_clear, c_go = st.columns([1, 2])
        c_clear.button(
            "Clear all", on_click=on_clear, disabled=n == 0, use_container_width=True
        )
        go_clicked = c_go.button(
            f"Analyze Meta ({n})" if n else "Analyze Meta",
            type="primary",
            disabled=n < 2,
            use_container_width=True,
        )

    if n == 1:
        st.caption("Add at least two Pokémon to analyze a meta.")

    if go_clicked:
        go("results")
        st.rerun()


# -------------------------------------
# Page 2: results
# -------------------------------------

def slug(text):
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "Meta"


def results_page():
    ids = list(st.session_state[list_key])

    if len(ids) < 2:
        go("build")
        st.rerun()

    force = st.session_state.pop("meta_force", False)

    st.markdown(
        '<p class="app-sub">Each Pokémon below is analyzed against the rest '
        "of your meta. Open one to see its breakpoints and bulkpoints.</p>",
        unsafe_allow_html=True,
    )

    try:
        entry = get_meta_results(ids, league, names, force=force)
    except core.AnalysisError as err:
        st.error(str(err))
        st.button("Back to meta", on_click=go, args=("build",))
        st.stop()

    # The analysis doesn't depend on order, so just show it in the meta's order
    by_id = {i["id"]: i for i in entry["items"]}
    items = [by_id[sid] for sid in ids if sid in by_id]

    age_min = int((time.time() - entry["ts"]) / 60)
    age = "just now" if age_min < 1 else f"{age_min} min ago"
    total_bp = sum(len(i["report"]["breakpoints"]) for i in items)
    total_bk = sum(len(i["report"]["bulkpoints"]) for i in items)
    total_cmp = sum(len(i["report"]["cmps"]) for i in items)

    st.text_input(
        "Meta title (used in the PDF)",
        key="meta_title",
        placeholder="e.g. Spring Cup",
    )
    title = st.session_state.get("meta_title", "")

    st.markdown(
        '<div class="result-head">'
        f'<div class="result-meta">{league_choice} · {len(items)} Pokémon · '
        f"live PvPoke data, {age}</div>"
        '<div class="stats">'
        f'<div class="stat"><div class="stat-num">{total_bp}</div>'
        '<div class="stat-label">Breakpoints</div></div>'
        f'<div class="stat"><div class="stat-num">{total_bk}</div>'
        '<div class="stat-label">Bulkpoints</div></div>'
        f'<div class="stat"><div class="stat-num">{total_cmp}</div>'
        '<div class="stat-label">CMP</div></div>'
        "</div></div>",
        unsafe_allow_html=True,
    )

    for item in items:
        report = item["report"]

        if item["ok"]:
            nb, nk, nc = (
                len(report["breakpoints"]),
                len(report["bulkpoints"]),
                len(report["cmps"]),
            )
            label = (
                f'{item["name"]}  ·  {nb} breakpoint{"" if nb == 1 else "s"}  ·  '
                f'{nk} bulkpoint{"" if nk == 1 else "s"}  ·  {nc} CMP'
            )
        else:
            label = f'{item["name"]}  ·  couldn\'t be analyzed'

        with st.expander(label):
            if item["ok"]:
                st.markdown(
                    meta.render_pokemon_block(item), unsafe_allow_html=True
                )
            else:
                st.write(
                    "PvPoke's simulator couldn't analyze this Pokémon in "
                    "this meta."
                )

    skipped = sum(len(i["failures"]) for i in items)
    if skipped:
        st.caption(f"{skipped} matchups couldn't be analyzed and were skipped.")

    # ---- floating action bar ----
    with st.container(key="ivbar"):
        c_back, c_rerun, c_pdf = st.columns(3)
        c_back.button(
            "← Edit meta", on_click=go, args=("build",), use_container_width=True
        )
        rerun = c_rerun.button("Re-run latest data", use_container_width=True)
        c_pdf.download_button(
            "Download PDF",
            data=meta.build_pdf(title, items),
            file_name=f"{slug(title)}_Breakpoint_Report.pdf" if title.strip()
            else "Breakpoint_Report.pdf",
            mime="application/pdf",
            type="primary",
            use_container_width=True,
        )

    if rerun:
        go("results", force=True)
        st.rerun()


if st.session_state["stage"] == "results":
    results_page()
else:
    build_page()
