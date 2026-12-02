"""Sign in as a demo user (dev only). You pick a user, never a role."""

import streamlit as st

from workbench import session as ws
from workbench.api import ApiError
from workbench.roles import ROLE_ABILITIES, label
from workbench.ui import api, plain

st.title("Sign in")

reason = st.session_state.get(ws.LOGOUT)
if reason:
    st.info(ws.LOGOUT_MESSAGES.get(reason, "You were signed out."), icon=":material/info:")

try:
    users = api().demo_users()
except ApiError as e:
    if e.status == 404:  # DEV_LOGIN is off
        st.info("Sign-in is managed by your identity provider. Demo sign-in is turned off on this server.")
    else:
        st.error(plain(e), icon=":material/error:")
    st.stop()

st.caption("Demo users for local development. Each has a fixed role; the API decides what it may do.")

for u in users:
    user, role = str(u["user"]), str(u["role"])
    with st.container(border=True):
        left, right = st.columns([4, 1], vertical_alignment="center")
        left.markdown(f"**{plain(user)}** · {label(role)}")
        left.caption(plain(ROLE_ABILITIES.get(role, "")))
        if right.button(f"Sign in as {user}", key=f"login-{user}", use_container_width=True):
            try:
                ws.sign_in(st.session_state, user)
            except ApiError as e:
                st.error(plain(e), icon=":material/error:")
            else:
                st.rerun()
