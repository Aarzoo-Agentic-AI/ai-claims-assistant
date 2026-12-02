"""Audit trail (auditor only). Step 3.5 builds it; the page is listed for auditors only,
and the orchestrator refuses everyone else whatever the UI shows."""

import streamlit as st

st.title("Audit")
st.info("The audit timeline and chain check come in Step 3.5.", icon=":material/construction:")
