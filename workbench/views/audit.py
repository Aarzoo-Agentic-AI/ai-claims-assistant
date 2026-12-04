"""Audit trail (Step 3.5, auditors only): the chain check first, then the claim's timeline.

The page is listed for auditors only, and the orchestrator refuses everyone else (403) whatever the
UI shows. Every read of a trail writes an audit row, so the trail is kept in the session and read
again only for another claim or on Refresh.
"""

import streamlit as st

from workbench import audit as au
from workbench.api import ApiError
from workbench.ui import api, plain, show_error

state = st.session_state
st.title("Audit")
st.caption("One hash-chained log shared by every service. Rows hold IDs, tokens and counts, never personal "
           "data. Reading a trail is itself audited.")


def refused(e: ApiError) -> None:
    if e.status == 403:
        st.error("Only auditors can read the audit trail.", icon=":material/block:")
    else:
        show_error(e)
    st.stop()


try:
    ids = au.claim_ids(state, api())
except ApiError as e:
    refused(e)

pick_col, refresh_col = st.columns([5, 1], vertical_alignment="bottom")
claim_id = pick_col.selectbox("Claim", ids, index=None, placeholder="Choose or type a claim ID", key=au.PICK)
refresh = refresh_col.button("Refresh", icon=":material/refresh:", key="audit_refresh", width="stretch",
                             disabled=claim_id is None)
if not claim_id:
    st.info("Choose a claim to see its trail. From a claim's review page, **View audit trail** opens it here.",
            icon=":material/policy:")
    st.stop()

try:
    data = au.load(state, api(), claim_id, refresh=refresh)
except ApiError as e:
    refused(e)

ok, banner = au.chain_banner(data.get("chain") or {})
if ok:
    st.success(plain(banner), icon=":material/verified:")
else:
    st.error(plain(banner), icon=":material/gpp_bad:")
if not data.get("related_complete", True):
    st.warning("The claim's member could not be looked up, so views of the member's contact details are "
               "missing from this trail. Refresh to try again.", icon=":material/warning:")

everything = au.rows(data)
present = sorted({au.event_label(e.get("event")) for e in everything})
f1, f2 = st.columns([4, 1], vertical_alignment="bottom")
chosen = f1.multiselect("Events", present, default=present, key="audit_events")
hide_reads = f2.toggle("Hide claim reads", key="audit_hide_reads",
                       help="Opening a claim writes several 'Claim read' rows; hide them to see the decisions.")
shown = au.rows(data, hide_reads=hide_reads, events=chosen)

st.caption(f"{len(shown)} of {len(everything)} rows, oldest first. Related rows carry no claim ID: the policy "
           "searches the claim's AI analyses made, and views of its member's contact details (from any claim "
           "of that member). Select a row for all its fields.")
event = st.dataframe(au.table(shown), hide_index=True, width="stretch", key="audit_table",
                     on_select="rerun", selection_mode="single-row",
                     column_config={"#": st.column_config.NumberColumn("#", help="Position in the chain")})

row = au.selected(list(event.selection.rows), shown)
if row:
    with st.container(border=True, key="audit_row"):
        st.markdown(f"**Row #{row.get('seq')}** · {plain(au.event_label(row.get('event')))}")
        st.caption(plain(f"hash {row.get('hash')}"))
        st.json({k: v for k, v in row.items() if k != "hash"}, expanded=True)
