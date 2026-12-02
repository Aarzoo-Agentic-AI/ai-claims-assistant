"""AI Claims Assistant workbench (Steps 3.1–3.4). Streamlit on :8501.

    uv run streamlit run workbench/app.py

Everything here runs on the server: the orchestrator is called from Python and
the token stays in server-side session state; the browser gets the page only.
"""

import streamlit as st

from workbench import session as ws
from workbench.roles import can, label
from workbench.ui import plain

st.set_page_config(page_title="AI Claims Assistant", page_icon=":material/fact_check:", layout="wide")

state = st.session_state
s = ws.enforce(state, activity=True)  # every rerun is an interaction

st.warning("**Synthetic data only.** This proof of concept must never hold real patient information.",
           icon=":material/science:")


@st.fragment(run_every=30)
def session_timer() -> None:
    """Ends an idle or expired session even if nobody clicks. Not counted as activity."""
    if ws.current(state) is not None and ws.enforce(state, activity=False) is None:
        st.rerun(scope="app")


if s is None:
    pages = [st.Page("views/login.py", title="Sign in", icon=":material/login:", default=True)]
else:
    session_timer()
    with st.sidebar:
        st.container(key="who").markdown(f"**{plain(s.user)}**  \n{label(s.role)}")
        st.button("Sign out", icon=":material/logout:", key="sign_out",
                  on_click=ws.sign_out, args=(state,))
    pages = [st.Page("views/claims.py", title="Claims", icon=":material/list_alt:", default=True),
             st.Page("views/review.py", title="Claim review", icon=":material/rate_review:")]
    if can(s.role, "audit:read"):
        pages.append(st.Page("views/audit.py", title="Audit", icon=":material/policy:"))

st.navigation(pages).run()
