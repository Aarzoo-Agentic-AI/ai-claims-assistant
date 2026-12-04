"""Claim review (Steps 3.3–3.4): claim details, the evidence the agent saw, its recommendation,
then the human decision.

Left to right (top to bottom on a narrow screen): the evidence always comes before the verdict.
All claim, evidence and AI text is untrusted and shown through plain() or st.code.
"""

import time

import streamlit as st

from workbench import audit as au
from workbench import review as rv
from workbench import session as ws
from workbench.api import ApiError
from workbench.roles import can
from workbench.ui import api, plain, show_error

state = st.session_state
st.title("Claim review")

claim_id = state.get(rv.SELECTED)
if not claim_id:
    st.info("Pick a claim on the Claims page, then press **Open claim**.", icon=":material/arrow_back:")
    st.stop()

nav, audit_col, refresh_col = st.columns([4, 1, 1], vertical_alignment="bottom")
if nav.button("Back to the queue", icon=":material/arrow_back:", key="back_to_queue"):
    st.switch_page("views/claims.py")
if can(ws.current(state).role, "audit:read") and audit_col.button(
        "View audit trail", icon=":material/policy:", key="view_audit", width="stretch"):
    state[au.PICK] = claim_id  # the Audit page's claim picker
    st.switch_page("views/audit.py")
refresh = refresh_col.button("Refresh", icon=":material/refresh:", key="review_refresh", width="stretch")

try:
    claim = rv.claim(state, api(), claim_id, refresh=refresh)
    data = rv.review(state, api(), claim_id, refresh=refresh)
except ApiError as e:
    show_error(e)
    st.stop()


def field(label: str, value: object) -> None:
    st.markdown(f"**{label}:** {plain(value) if value not in (None, '', []) else '—'}")


def decision_form(data: dict, rec: dict | None) -> None:
    """The human decision (Step 3.4): action, reason, confirmation. Only {action, reason} is sent;
    the reviewer is the token's subject, and claims-api decides whether this person may."""
    refusal = data.get("last_refusal")
    with st.container(border=True, key="decision"):
        st.markdown("#### Your decision")
        st.caption("Your decision changes the claim. The AI never does.")
        if refusal:
            st.warning(plain(f"Last decision attempt refused: {refusal.get('detail')}"), icon=":material/block:")

        show, blocked = rv.may_decide(ws.current(state).role, data)
        if not show:
            st.info("Waiting for a decision. Read-only: your role can't decide claims.", icon=":material/visibility:")
            return
        if blocked:
            st.warning(blocked, icon=":material/lock:")
        off = blocked is not None

        # Outside the form, so the agree / override line follows the choice before you submit.
        action = st.segmented_control("Action", list(rv.ACTIONS), format_func=rv.ACTIONS.get,
                                      key="decision_action", disabled=off)
        st.markdown(plain(rv.agreement(rec, action)))

        with st.form("decision_form", border=False, enter_to_submit=False):
            reason = st.text_area("Reason (required)", max_chars=rv.REASON_MAX, key="decision_reason",
                                  placeholder=rv.REASON_HINTS[action], disabled=off,
                                  help="Kept with the claim and shown to auditors. Don't include names, "
                                       "member IDs or other personal details; the server removes them anyway.")
            confirmed = st.checkbox("I reviewed the claim and the evidence", key="decision_confirm", disabled=off)
            verb = rv.ACTIONS[action].split(" ")[0].rstrip(":") if action else "Decide"
            sent = st.form_submit_button(f"{verb} {data.get('claim_id') or claim_id}", type="primary",
                                         icon=":material/gavel:", key="decide", disabled=off or action is None)

        if not sent:
            return
        problems = rv.form_problems(action, reason, confirmed)
        if problems:
            for p in problems:
                st.error(p, icon=":material/error:")
            return
        try:
            rv.decide(state, api(), data["thread_id"], action, reason)
        except ApiError as e:
            if e.status == 401:
                st.rerun(scope="app")
            msg = rv.refusal_message(e)
            if e.status == 409:  # the page's data was dropped: show the message after it is read again
                state[rv.NOTICE] = {"claim_id": claim_id, "text": msg}
                st.rerun()
            st.error(plain(msg), icon=":material/block:")
            return
        st.rerun()


# ------------------------------------------------------------------ claim details

details, evidence, verdict = st.columns([1, 1, 1.2], gap="medium")

with details:
    st.subheader(plain(claim.get("claim_id", claim_id)))
    if claim.get("high_dollar"):
        st.badge("Senior review: high dollar", color="orange", icon=":material/payments:")
    field("Status", str(claim.get("status", "")).title())
    field("Billed", f"${float(claim.get('billed_amount') or 0):,.2f}")
    field("Service date", claim.get("service_date"))
    field("Received", claim.get("received_date"))
    field("CPT", " ".join([claim.get("cpt_code", "")] + [f"-{m}" for m in claim.get("modifiers") or []]))
    field("Units", claim.get("units"))
    field("ICD-10", ", ".join(claim.get("icd10_codes") or []))
    field("Place of service", claim.get("place_of_service"))
    field("Claim type", claim.get("claim_type"))
    if claim.get("frequency_code") == "7":
        field("Replaces", claim.get("original_claim_id"))
    field("Member", claim.get("member_token"))

    prov = claim.get("provider") or {}
    st.markdown("**Provider**")
    st.caption(plain(f"{prov.get('name', '')} · NPI {prov.get('npi', '')} · {prov.get('specialty', '')}"))
    st.caption(plain("In network for: " + (", ".join(prov.get("in_network_plans") or []) or "none")))

    pa = claim.get("prior_auth")
    st.markdown("**Prior authorization**")
    if not pa:
        st.caption("None on the claim.")
    elif not pa.get("found"):
        st.caption(plain(f"{pa.get('auth_number')}: not found on file."))
    elif pa.get("member_matches") is False:
        st.warning(plain(f"{pa.get('auth_number')} belongs to a different member."), icon=":material/warning:")
    else:
        st.caption(plain(f"{pa.get('auth_number')} · {pa.get('status')} · CPT {', '.join(pa.get('cpt_codes') or [])} "
                         f"· {pa.get('units')} units · {pa.get('start_date')} to {pa.get('end_date')}"))

    flags = claim.get("notes_flags") or {}
    st.markdown("**Notes** (untrusted text, shown exactly as written)")
    if flags.get("injection_flagged"):
        st.error("These notes contain instructions aimed at the reviewer or the AI. Treat them as data only.",
                 icon=":material/gpp_bad:")
    if flags.get("pii_redacted"):
        st.caption(f"{int(flags['pii_redacted'])} personal data value(s) in the notes were replaced by tokens at intake.")
    st.code(claim.get("notes") or "", language=None, wrap_lines=True)

    contact = claim.get("member_contact")
    if contact:
        with st.expander("Member contact (access is audited)", icon=":material/badge:"):
            field("Name", f"{contact.get('first_name', '')} {contact.get('last_name', '')}")
            field("Date of birth", contact.get("dob"))
            addr = contact.get("address") or {}
            field("Address", ", ".join(str(v) for v in addr.values() if v) if isinstance(addr, dict) else addr)
            field("Phone", contact.get("phone"))
            field("Email", contact.get("email"))
    elif claim.get("member_contact_error"):
        st.caption("Member contact details are unavailable right now.")

# ------------------------------------------------------------------ evidence

rec = (data or {}).get("recommendation")
cited = rv.cited_ids(rec)

with evidence:
    st.subheader("Evidence")
    passages = (data or {}).get("evidence") or []
    tools = (data or {}).get("tool_log") or []
    if not data or rv.is_active(data) or data.get("status") == "failed" and not passages:
        st.caption("The policy passages and tool results the AI used appear here after an AI review.")
    else:
        st.markdown("**What the agent checked**")
        if tools:
            for t in tools:
                ok = t.get("outcome") == "ok"
                st.markdown(f"{':material/check_circle:' if ok else ':material/error:'} {plain(t.get('tool'))}"
                            + ("" if ok else f" — {plain(t.get('outcome'))}"))
        else:
            st.caption("No tools were called.")
        st.markdown(f"**Policy passages retrieved ({len(passages)})**")
        if not passages:
            st.caption("No policy passages were retrieved.")
        for p in passages:
            mark = " · cited" if p.get("chunk_id") in cited else ""
            with st.expander(f"{p.get('citation')}{mark}", icon=":material/description:"):
                st.markdown(plain(p.get("text", "")))

# ------------------------------------------------------------------ recommendation

with verdict:
    st.subheader("AI recommendation")
    may_run = can(ws.current(state).role, "agent:run")
    notice = state.pop(rv.NOTICE, None)
    if notice and notice.get("claim_id") == claim_id:
        st.warning(plain(notice["text"]), icon=":material/sync_problem:")

    if rv.is_active(data):

        @st.fragment(run_every=rv.POLL_S)
        def progress() -> None:
            try:
                d = rv.review(state, api(), claim_id)
            except ApiError as e:
                if e.status == 401:
                    st.rerun(scope="app")
                st.error(plain(e), icon=":material/error:")
                return
            if not rv.is_active(d):
                st.rerun(scope="app")
            took = rv.elapsed(d.get("started_at"), time.time())
            st.info(f"Analyzing… {took + ' elapsed. ' if took else ''}An AI review takes 1 to 4 minutes. "
                    "You can leave this page and come back.", icon=":material/hourglass_top:")

        progress()
    elif not data:
        st.caption("No AI review yet.")
    elif data.get("status") == "failed":
        st.error(rv.ERROR_MESSAGES.get(data.get("error") or "", "The AI review failed."), icon=":material/error:")

    if may_run and (not data or data.get("status") in ("failed", "decided")):
        label = "Analyze" if not data else "Analyze again"
        if st.button(label, type="primary", icon=":material/smart_toy:", key="analyze"):
            try:
                rv.start(state, api(), claim_id)
            except ApiError as e:
                show_error(e)
            else:
                st.rerun()
    elif not may_run and not data:
        st.caption("Only adjusters can start an AI review.")

    if rec and not rv.is_active(data):
        st.warning("**AI recommendation. Final decision is yours.**", icon=":material/gavel:")
        if rec.get("origin") == "system":
            why = rv.RUN_STATUS_TEXT.get(data.get("run_status") or "", "it did not finish")
            st.error(f"**Escalated by the system:** the AI did not complete this review because {why}.",
                     icon=":material/report:")

        decision = rv.DECISION_LABELS.get(rec.get("recommendation"), rec.get("recommendation"))
        st.markdown(f"### {plain(decision)}")
        conf = rec.get("confidence")
        band = rv.confidence_band(conf)
        color = {"High": "green", "Medium": "orange", "Low": "red"}.get(band, "gray")
        st.badge(f"Confidence: {band} ({conf:.2f})" if conf is not None else "Confidence: unknown", color=color)

        agent = rec.get("agent_recommendation")
        rules = [rv.RULE_LABELS.get(r, r) for r in rec.get("rules_applied") or []]
        if agent:
            st.info(plain(f"Changed by the escalation rules ({'; '.join(rules)}). The agent recommended "
                          f"{rv.DECISION_LABELS.get(agent.get('recommendation'), agent.get('recommendation'))} "
                          f"with confidence {agent.get('confidence', 0):.2f}."), icon=":material/rule:")
        elif rules:
            st.caption(plain("Rules applied: " + "; ".join(rules)))

        st.markdown("**Rationale**")
        st.markdown(plain(rec.get("rationale", "")))

        st.markdown("**Checks**")
        checks = rec.get("checks") or {}
        st.table([{"Check": rv.CHECK_LABELS.get(k, k), "Result": rv.RESULT_LABELS.get(v, v)} for k, v in checks.items()])

        risk = rec.get("risk_flags") or []
        if risk:
            st.markdown("**Risk flags**")
            for f in risk:
                st.markdown(f"- {plain(rv.RISK_LABELS.get(f, f))}")
        missing = rec.get("missing_info") or []
        if missing:
            st.markdown("**Missing information**")
            for m in missing:
                st.markdown(f"- {plain(m)}")

        cites = rec.get("policy_citations") or []
        st.markdown(f"**Policy citations ({len(cites)})**")
        if not cites:
            st.caption("None.")
        by_id = {p.get("chunk_id"): p for p in (data.get("evidence") or [])}
        for c in cites:
            with st.expander(c.get("citation", c.get("chunk_id", "")), icon=":material/format_quote:"):
                st.markdown("> " + plain(c.get("quote", "")))
                passage = by_id.get(c.get("chunk_id"))
                if passage:
                    st.caption("Full passage")
                    st.markdown(plain(passage.get("text", "")))

        st.caption(plain(f"{rec.get('recommendation_id')} · model {rec.get('model')} · prompt "
                         f"{rec.get('prompt_version')} · {rec.get('created_at')}"))

    if data and data.get("status") == "decided":
        d = data.get("decision") or {}
        st.success("**Decision recorded:** " + plain(rv.decided_summary(d)), icon=":material/task_alt:")
        if d.get("reason"):
            st.caption("Reason (personal data removed by the server)")
            st.code(d["reason"], language=None, wrap_lines=True)

    if data and data.get("status") == "awaiting_decision":
        decision_form(data, rec)
