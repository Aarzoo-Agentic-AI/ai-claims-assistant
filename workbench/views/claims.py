"""The work queue (Step 3.2): every claim's summary, no personal data. Opening a claim comes in Step 3.3."""

import streamlit as st

from workbench import queue
from workbench.api import ApiError
from workbench.ui import api, show_error

st.title("Claims")

left, right = st.columns([5, 1], vertical_alignment="bottom")
choice = left.segmented_control("Status", list(queue.STATUS_FILTERS), default=queue.DEFAULT_FILTER,
                                required=True, key="queue_status")
refresh = right.button("Refresh", icon=":material/refresh:", key="queue_refresh", width="stretch")
status = queue.STATUS_FILTERS.get(choice or queue.DEFAULT_FILTER)

try:
    claims = queue.load(st.session_state, api(), status, refresh=refresh)
except ApiError as e:
    show_error(e)
    st.stop()

if not claims:
    st.info("No claims with this status.", icon=":material/inbox:")
    st.stop()

st.caption(f"Showing {len(claims)} claims, oldest received first.")
if len(claims) >= queue.LIMIT:
    st.info(f"Only the first {queue.LIMIT} are shown. Narrow the status filter to see the rest.")

st.dataframe(
    queue.table_rows(claims),
    hide_index=True,
    width="stretch",
    key="queue_table",
    column_order=queue.COLUMNS,
    column_config={
        "Billed": st.column_config.NumberColumn("Billed", format="dollar"),
        "Member": st.column_config.TextColumn("Member", help="Member token, shortened. No names in the queue."),
        "Flags": st.column_config.TextColumn("Flags", help="Set by claims-api: high-dollar (senior review), "
                                                           "notes flagged for prompt injection"),
    },
)
