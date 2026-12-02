"""The work queue. Step 3.1: the count only; Step 3.2 builds the table."""

import streamlit as st

from workbench.api import ApiError
from workbench.ui import api, show_error

st.title("Claims")

try:
    claims = api().list_claims()
except ApiError as e:
    show_error(e)
    st.stop()

st.markdown(f"**{len(claims)}** claims in the queue.")
st.caption("The claims table comes in Step 3.2.")
