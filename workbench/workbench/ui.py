"""Small Streamlit helpers shared by the pages.

Never use st.cache_data / st.cache_resource for anything from the API: Streamlit's
caches are shared by every user of the server, and these responses are PHI scoped
to one person's role.
"""

from __future__ import annotations

import re

import streamlit as st

from . import session as ws
from .api import Api, ApiError

_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$:])")


def plain(text: object) -> str:
    """Text from the API or the data, escaped so Streamlit's markdown shows it as written
    (no links, no formatting, no :color[...] or :material/...: directives, no HTML)."""
    return _MARKDOWN.sub(r"\\\1", str(text))


def api() -> Api:
    return ws.api_for(st.session_state)


def show_error(e: ApiError) -> None:
    """A 401 has already signed the session out: go back to the login page."""
    if e.status == 401:
        st.rerun()
    st.error(plain(e), icon=":material/error:")
