import html
import os
import threading
import time

import streamlit as st
import streamlit.components.v1 as components

import ivdiver_core as core
import branding

APP_DIR = os.path.dirname(os.path.abspath(__file__))

# Results are cached per Pokemon for this long, then re-run from fresh
# PvPoke data. (Short enough to pick up updates, long enough to be instant
# for repeat lookups.)
CACHE_TTL_SECONDS = 6 * 60 * 60
MAX_CACHED_POKEMON = 25  # keeps memory use modest on a small host

st.set_page_config(
    page_title="ivDiver",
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


def fresh_entry(cache_key):
    entry = get_store()["cache"].get(cache_key)

    if entry and time.time() - entry["ts"] < CACHE_TTL_SECONDS:
        return entry

    return None


def get_results(species_id, league, force=False):
    store = get_store()
    cache_key = (league, species_id)

    if not force:
        entry = fresh_entry(cache_key)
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
        # Someone else may have just analyzed this Pokemon while we waited
        if not force:
            entry = fresh_entry(cache_key)
            if entry:
                return entry

        bar = st.progress(0.0, text="Downloading the latest PvPoke data…")

        def on_progress(done, total):
            bar.progress(
                min(done / total, 1.0),
                text=f"Analyzing matchups… {done:,} of {total:,}",
            )

        results, failures, spreads = core.run_analysis(
            species_id, on_progress, league=league
        )
        bar.empty()

        entry = {
            "ts": time.time(),
            "results": results,
            "failures": failures,
            "spreads": spreads,
        }
        store["cache"][cache_key] = entry

        # Drop the oldest entries if the cache grows too large
        while len(store["cache"]) > MAX_CACHED_POKEMON:
            oldest = min(store["cache"], key=lambda k: store["cache"][k]["ts"])
            del store["cache"][oldest]

        return entry

    finally:
        lock.release()


# -------------------------------------
# Picker + results panels
# -------------------------------------

def md_escape(text):
    for ch in "\\*_[]`":
        text = text.replace(ch, "\\" + ch)
    return text


def flips_text(e):
    return ", ".join(
        e["confirmed"] + [f"may flip {s}" for s in e["possible"]]
    )


def _on_pick(pick_key, strong_key):
    # Un-selecting a breakpoint/bulkpoint also clears its Guarantee/Strengthen
    if not st.session_state.get(pick_key):
        st.session_state[strong_key] = False


def _on_strong(pick_key, strong_key):
    # Ticking Guarantee/Strengthen also selects the breakpoint/bulkpoint
    if st.session_state.get(strong_key):
        st.session_state[pick_key] = True


def scroll_to_results():
    """Smooth-scroll the page to the results block (Streamlit can't do this natively)."""
    token = time.time()  # new content each click, so the script re-runs
    components.html(
        f"""<script>/* {token} */
        setTimeout(function () {{
          try {{
            var el = window.parent.document.querySelector('.st-key-ivresults');
            if (el) el.scrollIntoView({{behavior: 'smooth', block: 'start'}});
          }} catch (e) {{}}
        }}, 250);
        </script>""",
        height=0,
    )


def picker_rows(entries, kind, key_prefix, strong_label):
    """
    One row per breakpoint/bulkpoint: a checkbox to target it, its numbers
    and flip chips, and a second checkbox for the higher number (greyed out
    when there isn't one). The two boxes are linked so Guarantee/Strengthen
    can never be ticked without the row itself being selected.
    Returns [(entry, strong)] for the selected rows.
    """
    picks = []

    if not entries:
        st.markdown('<div class="empty">None</div>', unsafe_allow_html=True)
        return picks

    with st.container(border=True):
        for i, e in enumerate(entries):
            if i:
                st.markdown('<div class="row-sep"></div>', unsafe_allow_html=True)

            key = f"{key_prefix}|{kind}|{e['opponent']}"
            pick_key = key + "|pick"
            strong_key = key + "|strong"

            label = f"**{md_escape(e['opponent'])}**"
            if e["move"]:
                label += f" :gray[{md_escape(e['move'])}]"

            col_pick, col_info, col_strong = st.columns(
                [3, 4.4, 1.7], vertical_alignment="center"
            )

            chosen = col_pick.checkbox(
                label,
                key=pick_key,
                on_change=_on_pick,
                args=(pick_key, strong_key),
            )

            col_info.markdown(core.render_row_info(e), unsafe_allow_html=True)

            has_high = e["high"] is not None

            strong = col_strong.checkbox(
                strong_label,
                key=strong_key,
                disabled=not has_high,
                on_change=_on_strong,
                args=(pick_key, strong_key),
            )

            if chosen:
                picks.append((e, strong and has_high))

        st.markdown('<div class="pad-end"></div>', unsafe_allow_html=True)

    return picks


def show_optimize(spreads, reqs):
    st.markdown(
        '<div class="result-head"><h2 class="result-name">Optimized IVs</h2></div>',
        unsafe_allow_html=True,
    )

    res = core.optimize(spreads, reqs)

    if not res["ok"]:
        st.warning(
            "No IV spread meets all of those requirements. "
            + core.describe_infeasible(res)
            + " Try again with different breakpoints or bulkpoints, or drop "
            "Guarantee / Strengthen on some of them."
        )
        return

    best = res["best"]

    needs = []
    if res["need_atk"] > 0:
        needs.append(f"{res['need_atk']:.2f} Attack")
    if res["need_def"] > 0:
        needs.append(f"{res['need_def']:.2f} Defense")

    if res["count"] == 1:
        qualify = "Only this spread qualifies."
    else:
        qualify = (
            f"{res['count']:,} of {len(spreads):,} spreads qualify, and this is "
            "the highest-ranked one."
        )

    note = (
        '<div class="rec-note">'
        f"Your targets need at least {' and '.join(needs)}. {qualify}"
        "</div>"
    )

    st.markdown(
        core.render_spread_card("Recommended spread", best, len(spreads), note)
        + core.render_requirement_rows(best, reqs),
        unsafe_allow_html=True,
    )


def show_check(spreads, reqs, key_prefix):
    st.markdown(
        '<div class="result-head"><h2 class="result-name">Check my IVs</h2></div>',
        unsafe_allow_html=True,
    )

    c1, c2, c3 = st.columns(3)
    atk_iv = c1.number_input("Attack IV", 0, 15, 15, 1, key=f"{key_prefix}|iv_atk")
    def_iv = c2.number_input("Defense IV", 0, 15, 15, 1, key=f"{key_prefix}|iv_def")
    hp_iv = c3.number_input("HP IV", 0, 15, 15, 1, key=f"{key_prefix}|iv_hp")

    spread = core.find_spread(spreads, int(atk_iv), int(def_iv), int(hp_iv))

    if spread is None:
        st.warning(
            "That spread isn't available for this Pokémon (it may be below the "
            "minimum IVs for how it's obtained, or too strong to fit under the CP cap)."
        )
        return

    met = sum(1 for r in reqs if core.meets(spread, r))
    total = len(reqs)

    verdict = (
        f'<div class="verdict ok">Meets all {total} of your targets</div>'
        if met == total
        else f'<div class="verdict miss">Meets {met} of {total} of your targets</div>'
    )

    st.markdown(
        core.render_spread_card("Your spread", spread, len(spreads))
        + verdict
        + core.render_requirement_rows(spread, reqs),
        unsafe_allow_html=True,
    )


# -------------------------------------
# Header
# -------------------------------------

# Great League is the default; the selector in the top corner switches to Ultra
LEAGUE_CHOICES = {"Great League": 1500, "Ultra League": 2500}


def keep_league_selected():
    # Clicking the selected option again would clear it; always keep one chosen
    if st.session_state.get("league_choice") is None:
        st.session_state["league_choice"] = st.session_state.get(
            "league_last", "Great League"
        )


col_title, col_league = st.columns([3, 2.2], vertical_alignment="center")

league_choice = col_league.segmented_control(
    "League",
    options=list(LEAGUE_CHOICES),
    default="Great League",
    key="league_choice",
    on_change=keep_league_selected,
    label_visibility="collapsed",
) or st.session_state.get("league_last", "Great League")

st.session_state["league_last"] = league_choice
league = LEAGUE_CHOICES[league_choice]
league_name = league_choice

col_title.markdown(
    branding.brand_html("ivDiver"), unsafe_allow_html=True
)

st.markdown(
    '<p class="app-sub">Pick a Pokémon to see every breakpoint and bulkpoint '
    f"that matters against the full {league_name} meta, using live PvPoke "
    "rankings and its battle simulator.</p>",
    unsafe_allow_html=True,
)

try:
    options = load_options(league)
except core.AnalysisError as err:
    st.error(str(err))
    st.stop()

names = dict(options)

# Each league remembers its own selection; switching leagues carries the
# current Pokémon over when it also exists in the other league's rankings.
select_key = f"pokemon_{league}"
last_species = st.session_state.get("last_species")

if select_key not in st.session_state and last_species in names:
    st.session_state[select_key] = last_species

species_id = st.selectbox(
    "Pokémon",
    options=[sid for sid, _ in options],
    format_func=lambda sid: names[sid],
    index=None,
    placeholder="Start typing a Pokémon name…",
    label_visibility="collapsed",
    key=select_key,
)

if species_id:
    st.session_state["last_species"] = species_id


# -------------------------------------
# Results
# -------------------------------------

if species_id:
    force = st.session_state.pop("force_refresh", False)

    try:
        entry = get_results(species_id, league, force=force)
    except core.AnalysisError as err:
        st.error(str(err))
        st.stop()

    report = core.build_report(entry["results"])
    prefix = f"{league}|{species_id}"  # keeps widget state separate per league

    age_min = int((time.time() - entry["ts"]) / 60)
    age = "just now" if age_min < 1 else f"{age_min} min ago"

    st.markdown(
        '<div class="result-head">'
        f'<h2 class="result-name">{html.escape(report["pokemon"])}</h2>'
        f'<div class="result-meta">{league_name} · Analyzed against {report["analyzed"]:,} '
        f"Pokémon · live PvPoke data, {age}</div>"
        '<div class="stats">'
        f'<a class="stat" href="#sec-breakpoints" target="_self">'
        f'<div class="stat-num">{len(report["breakpoints"])}</div>'
        '<div class="stat-label">Breakpoints</div></a>'
        f'<a class="stat" href="#sec-bulkpoints" target="_self">'
        f'<div class="stat-num">{len(report["bulkpoints"])}</div>'
        '<div class="stat-label">Bulkpoints</div></a>'
        f'<a class="stat" href="#sec-cmp" target="_self">'
        f'<div class="stat-num">{len(report.get("cmps", []))}</div>'
        '<div class="stat-label">CMP</div></a>'
        "</div></div>",
        unsafe_allow_html=True,
    )

    bp_title = (
        f'{report["breakpoint_move"]} Breakpoints'
        if report["breakpoint_move"]
        else "Breakpoints"
    )

    st.markdown(
        '<p class="pick-intro">Select breakpoints and bulkpoints to target. '
        'Select "guarantee" to ensure you reach the breakpoint vs. an opponent '
        'with max defense or "strengthen" to ensure you reach the bulkpoint vs '
        "default IVs and not just high rank. For CMP, \"strengthen\" means beating the "
        "attack of even that opponent's highest-attack spread. Then choose <b>Check my IVs</b> or "
        "<b>Optimize IVs</b> at the bottom.</p>",
        unsafe_allow_html=True,
    )

    st.markdown(
        core.render_header(
            bp_title,
            "Attack needed for your Fast Move to deal 1 more damage.",
            len(report["breakpoints"]),
            anchor="sec-breakpoints",
        ),
        unsafe_allow_html=True,
    )
    bp_picks = picker_rows(
        report["breakpoints"], "bp", prefix, "Guarantee"
    )

    st.markdown(
        core.render_header(
            "Bulkpoints",
            "Defense needed for the opponent's Fast Move to deal 1 less damage.",
            len(report["bulkpoints"]),
            anchor="sec-bulkpoints",
        ),
        unsafe_allow_html=True,
    )
    bk_picks = picker_rows(
        report["bulkpoints"], "bk", prefix, "Strengthen"
    )

    st.markdown(
        core.render_header(
            "CMP",
            "Attack needed to flip CMP.",
            len(report["cmps"]),
            anchor="sec-cmp",
        ),
        unsafe_allow_html=True,
    )
    cmp_picks = picker_rows(
        report["cmps"], "cmp", prefix, "Strengthen"
    )

    st.markdown(
        '<div class="legend">'
        '<span class="chip on">1s</span> flips in that shield scenario'
        '<span class="chip maybe" style="margin-left:0.8rem">may flip 1s</span> '
        "might flip, depending on the matchup"
        '<span class="legend-note">* the flip also depends on another factor, noted on that row</span>'
        "</div>",
        unsafe_allow_html=True,
    )

    # Floating action bar (pinned to the bottom of the window by style.css)
    with st.container(key="ivbar"):
        col_check, col_opt, col_rerun = st.columns(3)
        check_clicked = col_check.button("Check my IVs", use_container_width=True)
        opt_clicked = col_opt.button(
            "Optimize IVs", type="primary", use_container_width=True
        )
        rerun_clicked = col_rerun.button(
            "Re-run with latest data", use_container_width=True
        )

    if rerun_clicked:
        st.session_state["force_refresh"] = True
        st.rerun()

    if check_clicked:
        st.session_state["iv_action"] = {"species": prefix, "mode": "check"}
    elif opt_clicked:
        st.session_state["iv_action"] = {"species": prefix, "mode": "optimize"}

    action = st.session_state.get("iv_action")

    if action and action["species"] == prefix:
        with st.container(key="ivresults"):
            reqs = core.build_requirements(bp_picks + bk_picks + cmp_picks)
            spreads = core.load_spreads(entry["spreads"])

            if not reqs:
                st.info("Select at least one breakpoint or bulkpoint first.")
            elif not spreads:
                st.error("IV spread data isn't available for this Pokémon.")
            elif action["mode"] == "optimize":
                show_optimize(spreads, reqs)
            else:
                show_check(spreads, reqs, prefix)

            # Only when one of the two buttons was just clicked (not on
            # every checkbox change): scroll down to the results.
            if check_clicked or opt_clicked:
                scroll_to_results()

    if entry["failures"]:
        st.caption(
            f'{len(entry["failures"])} Pokémon couldn\'t be analyzed and were skipped.'
        )
