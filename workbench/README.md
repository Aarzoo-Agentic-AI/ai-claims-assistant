# workbench

The adjuster UI, built with Streamlit, on port 8501. It talks only to the orchestrator API (:8000, Step 2.8), and it calls that API **from the Streamlit server**: the browser receives the rendered page and never the token or the raw API responses.

| Path | Step | Purpose |
|---|---|---|
| `app.py` | ✅ 3.1 | entry point: synthetic-data banner, sidebar (user, role, Sign out), pages by sign-in state and role, session timer |
| `workbench/api.py` | ✅ 3.1 | orchestrator client: bearer token on every call but health, demo users and login; `ApiError` with the API's own message; 401 → sign out; no cookies kept; bodies never logged |
| `workbench/session.py` | ✅ 3.1 | the session, in server-side session state only; automatic sign-out at expiry, after 15 minutes idle, and on any 401 |
| `workbench/roles.py` | ✅ 3.1 | role labels and what each role may do; page visibility from `guardrails.rbac` |
| `workbench/ui.py` | ✅ 3.1 | `plain()` (API and claim text shown as written), error display |
| `workbench/queue.py` | ✅ 3.2 | the queue's rules: masked member, flags, order, reuse within the session |
| `workbench/audit.py` | ✅ 3.5 | the audit page's rules: trail kept in the session, chain banner, row summaries, filters |
| `workbench/review.py` | ✅ 3.3–3.4 | the review page's rules: open claim, review kept in the session, polling, labels; who may decide, agree/override, form checks, refusal messages |
| `views/login.py` | ✅ 3.1 | sign in as a demo user |
| `views/claims.py` | ✅ 3.2 | the work queue: table, status filter, Open claim (3.3) |
| `views/review.py` | ✅ 3.3–3.5 | claim details, evidence, AI recommendation; Analyze; the decision form; View audit trail (auditors) |
| `views/audit.py` | ✅ 3.5 | the audit trail (auditor only): chain check, timeline, row details |
| `.streamlit/config.toml` | ✅ 3.1 | server settings (see below) |

## Run

From the repo root, after `uv sync`:

```powershell
uv run streamlit run workbench/app.py      # http://localhost:8501
```

It needs the orchestrator API (`uv run uvicorn orchestrator.main:app --port 8000`) with `DEV_LOGIN=true`, and the three services behind it (see the root README). If the orchestrator is not on `http://localhost:8000`, set `ORCHESTRATOR_URL` in the shell before starting. The workbench reads no other setting and **holds no secrets**: no `JWT_SECRET`, `AUDIT_KEY` or LLM key.

```powershell
uv run pytest workbench          # 75 tests, headless (Streamlit's AppTest), no API needed
```

## Sign-in and the session

- **Demo users only.** The login page lists what `GET /auth/demo-users` returns: alice and bob (adjusters), sam (senior adjuster), carol (clinical reviewer) and ada (auditor). It signs in with `POST /auth/login {username}`. You choose a user, never a role; the role comes from the API's answer. With `DEV_LOGIN` off, the page says sign-in belongs to the identity provider.
- **The token stays on the server**, in Streamlit's per-session state. It is never put in a cookie, browser storage, the URL or the page. A page refresh opens a new Streamlit session, so it means signing in again.
- **Automatic sign-out** (HIPAA §164.312(a)(2)(iii)): when the token expires (30 minutes), after 15 minutes without interaction (a click or input; the app has no keyboard or mouse-move events), and on any 401. A 30-second timer ends an idle session even if nobody clicks, and its checks don't count as activity. The login page says why you were signed out.
- **Pages by role are a convenience.** Auditors see the Audit page, others don't. The orchestrator checks the token and role on every call, whatever the UI shows.

## The claim queue

- Columns: Claim ID, Member, CPT, Billed, Service date, Received, Status, Flags. Click a header to sort.
- **Member** is the vault token shortened to its last 6 characters (`MBR-…3f9a1c`). The queue never shows names, notes or diagnoses, for any role.
- **Flags** come from claims-api: "Senior review" for high-dollar claims, "Notes flagged" when the notes held a prompt-injection attempt.
- **Status filter:** Submitted by default; the API does the filtering (and claims-api audits each query). Oldest received first. At most 200 rows; a note says when to narrow the filter.
- The list is reused within your session for up to 60 seconds, so clicking around doesn't fetch (and audit) it again. **Refresh** fetches it now.

## The claim review page

Select a row in the queue, then **Open claim**. Three columns, left to right (top to bottom on a narrow screen), so the evidence comes before the verdict:

- **Claim details:** codes, amounts, dates, provider and network, prior authorization. The notes are shown exactly as written in a box (tokenized, untrusted), with a warning if they tried to instruct the reviewer or the AI. Adjusters get the member's contact details in a collapsed "access is audited" section, because the API sends them only to adjusters.
- **Evidence:** the tools the agent called (failures shown) and every policy passage it retrieved; the ones it cites are marked "cited".
- **AI recommendation:** "AI recommendation. Final decision is yours.", the decision, a confidence badge (High ≥ 0.85, Medium, Low < 0.7), why it was escalated by the system or changed by a rule, the rationale, the checks, risk flags, missing information, and the **citations**: open one to see the quoted line and the full passage.

**Analyze** (adjusters only) starts an AI review; the page shows "Analyzing…" with the elapsed time and checks every 5 seconds (1 to 4 minutes on Groq). You can leave the page and come back: the claim's latest review is found again, even after the orchestrator restarts. While a review waits for a decision there's no second Analyze.

## The decision

Below the recommendation, while the review waits for a decision. **Your decision changes the claim. The AI never does.**

- **Three actions:** Approve claim, Deny claim, Pend: request information. "Override" isn't a separate button: choosing anything other than the AI's recommendation is an override, and the form says so before you submit ("Agrees with the AI (Deny)" or "Overrides the AI recommendation (Deny)"). When the AI escalated, it says "The AI escalated: this is your judgment".
- **A reason is required** for every decision (3 to 1,000 characters), and so is the checkbox "I reviewed the claim and the evidence". The submit button names the action and the claim ("Deny CLM-2026-1012"). Nothing is sent until all three are there.
- **Only `{action, reason}` is sent** to `POST /agent/{thread_id}/resume`. The reviewer is your login token's subject, never a field. Don't put personal details in the reason; the server removes them anyway (it is stored redacted).
- **Who sees the form:** adjusters and senior adjusters. Clinical reviewers and auditors see it read-only. On a high-dollar claim an adjuster sees it **disabled** with "A senior adjuster must decide this claim"; that is a convenience only, since claims-api refuses anyway.
- **After a decision:** "Decision recorded: Denied by alice on … UTC", agree or override, and the stored reason. The claim and the queue are read again, so the new status shows; **Analyze again** is offered.
- **Refusals leave the claim unchanged:** 403 shows the API's reason and keeps the form filled in; 409 (someone else decided first) reloads the page and shows their decision; 422 and 503 say nothing was decided; 401 signs you out. A refused attempt shows as "Last decision attempt refused" to the next reviewer.
- **Double submit:** after a decision the page reads the review again, so a second click finds it decided and sends nothing; the orchestrator refuses a second decision anyway (409). Streamlit can't grey out a button while a click is being handled.

## The audit page (auditors only)

Pick a claim (a searchable list), or press **View audit trail** on a claim's review page.

- **The chain check comes first.** Green: "Chain verified: 412 rows in the whole log (every claim), head #412 · 3f9a…c21e". Red: "Chain broken at row 57: …. Don't rely on this trail; report it." The check covers the whole log, which every service writes to.
- **Timeline**, oldest first: time (UTC), service, event in plain words, who, role, outcome and a one-line summary ("DENY · SUBMITTED → DENIED · agrees with the AI", "DENY refused: forbidden (high-dollar claim: …)"). Select a row to see all its fields and its hash.
- **Related rows** carry no claim ID but belong to the trail: the policy searches the claim's AI analyses made, and every view of the member's contact details (customer-api doesn't know which claim was open, so these come from any claim of that member). To find the member, the orchestrator reads the claim with your token, which claims-api records as a claim read.
- **Filters:** by event, and **Hide claim reads** (opening a claim writes several).
- **Reading a trail is audited**, so it's read once and kept in your session; **Refresh** or another claim reads it again. Your own read shows up in the trail.
- Other roles don't see the page, and the API refuses them (403).

## Safety rules for pages

- **Never cache API data** with `st.cache_data` or `st.cache_resource`. Streamlit's caches are shared by every user of the server, and these responses are PHI scoped to one person's role.
- **Data kept in the session is cleared on sign-out.** Any sign-out (manual, idle, expiry, 401) deletes everything in the session except the reason, so later pages can keep data there safely.
- **AI output is untrusted too:** the rationale, quotes and passages go through `plain()` like claim data; claim notes go in a code box.
- **Show API and claim text with `plain()`**, which escapes markdown, so data can't add links, formatting, `:color[...]` or `:material/...:` directives. `unsafe_allow_html` is never used.
- No personal data in URLs or logs. Errors show the API's message only; tracebacks stay in the server console.

## Server settings (`.streamlit/config.toml`)

Streamlit reads this file from the app's folder, wherever you start it.

- Listens on `localhost` only; `headless` (no browser auto-open, no email prompt).
- `browser.gatherUsageStats = false`: no telemetry. Fonts and assets are bundled, so the page makes no external requests.
- `client.showErrorDetails = "none"`: no tracebacks in the browser. `toolbarMode = "viewer"`: no rerun, clear-cache or deploy menu.
- XSRF protection and CORS protection on (Streamlit's defaults, stated), no file uploads, no static file serving, no "magic" output.
- **POC compromise:** Streamlit can't set a Content-Security-Policy, `frame-ancestors`/`X-Frame-Options` or HSTS itself. Production puts a reverse proxy in front (see below).

## Production

| Area | POC | Production |
|---|---|---|
| Sign-in | Demo users, no password | The identity provider (OIDC, MFA), e.g. Streamlit's `st.login`; the orchestrator verifies the IdP's tokens |
| Transport and headers | `http://localhost:8501` | A reverse proxy with TLS and HSTS, CSP, `frame-ancestors 'none'`, `nosniff`, `Referrer-Policy: no-referrer`; WebSockets over TLS |
| Session | 30-minute token, 15-minute idle | IdP session policy, re-authentication for decisions, central session revocation |
| Decisions | Reason and a confirmation checkbox | Step-up authentication (re-enter credentials or MFA) before a decision; a second reviewer for overrides above a set amount |
| Audit | SQLite log, chain checked on each read | Chain head anchored outside the database (write-once storage) and compared on the page; search by user and date; audited exports; 6-year retention (HIPAA §164.316) |
| Scale | One server process | Sticky sessions (Streamlit sessions live in one process), or a front end that keeps no session state |
