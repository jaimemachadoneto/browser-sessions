# browser-sessions

Keeps logged-in browser sessions alive and exposes each one to AI agents as a
**narrow MCP endpoint**. You sign in by hand once, in the session's real browser
shown inside the admin page; the service keeps that browser running. Agents get
a handful of purpose-built tools (for Educamos: notices, circulars, receipts, the
timetable, incidents, and the school mailbox), never the browser itself.

It is for sites where you can't or don't want to register an API app — a school
or work Microsoft 365 mailbox whose admins don't allow third-party apps, a
portal with no API — and where acting as you in a browser is acceptable to you
and to the site's terms.

```
 https://bwsessions.example.com
   ├─ /<name>/mcp   MCP (streamable HTTP), bearer token per session   ← agents
   ├─ /<name>/files/<token>   one-time download links from file_link ← agents
   ├─ /admin/...    admin UI: OIDC sign-in + allowed emails           ← you
   └─ /healthz
 ┌─ one container ─────────────────────────────────────────────────────────┐
 │  Starlette app: MCP router · admin UI · live-view WebSocket proxy        │
 │  per session: Xvfb :1NN  +  x11vnc 127.0.0.1:59NN  +  Chromium profile   │
 │  /data/state.db (sessions, hashed tokens, sealed passwords, audit)       │
 │  /data/profiles/<name>/ (the site's cookies)                             │
 └──────────────────────────────────────────────────────────────────────────┘
```

## Security model

| Concern | How it's handled |
|---|---|
| Agents stealing the site's cookies | Agents only ever see tool results. Chromium is driven over a pipe (no DevTools port); VNC listens on loopback inside the container. The Outlook token that the mail tools use stays in the service's memory: it is never returned, logged or written to disk. |
| One agent using another's session | Each session has its own token, checked on every request to `/<name>/mcp`. An unknown session and a wrong token get the same answer. |
| Prompt injection through page content (e.g. an email) | Drivers expose a fixed, small set of tools, and all the Educamos tools only read. The mail tools reply only to the sender of a message. They send new emails only to addresses on the session's **may send to** list. Only you edit this list. It is empty by default, so no new emails go out. The tools cannot forward, reply to all, attach, delete or open links. The tools return page text inside markers that say it is untrusted. Tools that act wait for your approval in the admin UI (on by default, per session) and can be switched off entirely. |
| The admin UI | OIDC (authorization code + PKCE) with an allowlist of emails, or a password if you have no identity provider; with neither, the admin UI isn't served at all. Signed session cookies, CSRF tokens and an Origin check on every change, strict CSP. The live view is proxied through the app after the same check. |
| Files that agents download | `file_link` gives a link and not the file content. A file can be too big for a tool result. The link has a random token and needs no bearer token. It works one time, for 10 minutes, and only on the path of its own session. A session keeps 5 links at most: a new link removes the oldest link of that session. The files stay in memory, so a restart removes them. The access log does not show the tokens. The service sends a file as bytes, with a sandbox policy, unless it is a PDF, an image or plain text, so a browser does not run it on this site. The tool downloads only from the file addresses of the site. It does not use a link that the sender of a notice wrote. |
| Site passwords | The owner types the password on the session page. The service seals it with envelope encryption, as a key service does: a new AES-256-GCM data key for each password, and that data key sealed with the master key `BWS_MASTER_KEY`. Only the environment holds the master key, so the `/data` volume alone gives no password. A sealed password opens only for its own session. No page, log, audit entry or tool result shows the password. After 2 failed automatic sign-ins the service stops (*Sign-in locked*), so that the site does not lock the account. The owner unlocks it on the session page, or saves or removes the password, or signs in in the live view (the next sign-in check sees it). Only a try that sends the password counts. |
| Tokens at rest | Stored as SHA-256 hashes, shown once on creation or rotation. |
| Looking automated | A real (non-headless) Chromium, your timezone and locale, health checks at random times within a window, and short random pauses between UI actions. Nothing tries to disguise automation beyond that. |

Not covered: anyone with access to the `/data` volume has the cookies. Back it
up and store it like a secret. With the volume and `BWS_MASTER_KEY` together,
a person also has the site passwords: keep the key apart from the backups.

## Using it

1. **Create a session** in the admin UI: pick a name (it becomes `/<name>/mcp`)
   and a driver. For `educamos`, set the start page to the school's address
   (`https://<school>.educamos.com/`). Copy the token. The page does not show it again.
2. **Username and password**: on the session's page, under *Browser*. With both,
   the service signs in by itself: at each sign-in check, and when a tool finds
   the site signed out. For Educamos, it signs in to the portal with the password,
   then opens the mailbox through the portal's own mail link and answers the two
   Microsoft questions (trust the school's domain, stay signed in). It answers no
   other page. The password needs `BWS_MASTER_KEY`. Without a password, the
   service only types the username in the form.
3. **Live view** (without a password): sign in to the site in the session's
   browser, then press **I'm done, check sign-in**. Status turns *Signed in*.
4. **Give the agent** the MCP URL and the token as a bearer header.

When the site forces a fresh sign-in, the status shows *Sign-in needed* and the
tools tell the agent to ask you. Open the live view and sign in again. Educamos
signs out an idle session. In one test, this took about 1 hour 40 minutes. The
health check makes one call to Educamos every 20 to 40 minutes. No one has
verified that this call keeps the session alive. The browser keeps its
session cookies across a restart.

### Approving what agents send

Each session has a **Sending needs my approval** switch, on by default. While it is on,
a tool that acts (`reply_to_message`, `send_message`) doesn't act: the request waits on
the **Approvals** page with what it would send. For a reply, the driver first reads the
conversation to check it exists, and the page shows who gets the reply and the message it
answers; for a new email, who it goes to, its subject and its text. **Approve and send**
sends it through the session's browser; **Reject** discards it, with an optional note.
Agents get a request number and follow up with `approval_status`. The message is found by
its id when you approve, also after a restart of the service. If the
service restarts *while* sending, the request is marked failed with a note telling
the agent not to resend: check the mailbox's Sent folder. Every decision is in the session's activity log. The page
is built for phones, and its badge updates on its own.

### Paperclip

Apps & Connections → add a **Remote MCP** connection: URL
`https://bwsessions.example.com/<name>/mcp`, auth **Bearer**, the token. Make only
the dedicated agent eligible. The session's approval queue already holds acting
tools (e.g. `reply_to_message`); setting them to **Ask first** in Paperclip as well
adds a check on the agent's side, before the request is even queued.

## Drivers

| Driver | Tools |
|---|---|
| `educamos` | Overview: `educamos_overview(days)`. Portal: `list_notices(month)`, `read_notice(id)`, `list_circulars()`, `read_circular(id)`, `file_link(kind, id)`, `list_receipts(school_year, pending_only)`, `get_timetable(date)`, `list_incidents(term)`, `list_authorizations()`. Mail: `mailbox_status`, `list_messages(folder, inbox_tab, days, limit, offset)`, `search_messages(query, days, limit, offset)`, `read_message(id)`, `reply_to_message(id, body)`, `send_message(to, subject, body)`. And `approval_status(request_id)`. |

A session that has the old driver name `outlook` becomes `educamos`. It keeps its
URL, tokens and switches. The tools that the old driver did not have are off for
that session: a token that only read mail does not read the school's data until you
turn them on, under *Tools agents can use* on the session's page.

`list_messages` lists the whole inbox. With `inbox_tab`, it lists only the Focused or
the Other tab of a Focused Inbox.

The school decides which staff a parent's account can write to. Mail to anyone
else (other parents, outside addresses) is returned as not delivered. The send tools
give this information to the agent.

### Who new emails may go to

`send_message` writes to addresses only if they are on the session's **New emails may go
to** list, under *Sending* on the session's page: one entry per line, either an address
(`teacher@school.cat`), `@domain` for everyone at a domain (`@school.cat`), or `*` for
anyone. The list starts empty, and then the tool refuses every address. A refused
address is never queued, so a prompt-injected email can't get a stranger's address
onto the approvals page. Each entry is one recipient: addresses containing `;`, `,`
or brackets are refused, whatever the list says. With approval on, a new email waits
for you like a reply, showing who it goes to.

The `educamos` driver does not read the screen. It makes the calls that the pages
make themselves, from inside the signed-in tabs. For Educamos, these are its JSON
calls and HTML fragments, with the session cookies. For the mailbox, these are the
calls to Outlook's JSON service, with the headers of the Outlook page's own requests.
When a site changes its calls, a tool fails with "the site may have changed" or "the
page may have changed". Then update the driver and the fake sites of its tests
(`tests/fake_educamos.py`, `tests/fake_outlook.py`).

A new site is a new module in `src/browser_sessions/drivers/`: subclass
`Driver`, implement `login_state`, and add `@tool` methods that each do one
narrow thing and return text. Register it in `drivers/__init__.py`.

## Configuration

| Variable | Default | |
|---|---|---|
| `BWS_PUBLIC_URL` | `http://localhost:<port>` | How users and agents reach it. Used for OIDC redirects, Origin checks and URLs shown in the UI. |
| `BWS_MASTER_KEY` | none | Seals the site passwords: 32 random bytes in base64 (`python3 -c 'import base64,os; print(base64.b64encode(os.urandom(32)).decode())'`). Without it, the service cannot save a password. If you lose it, type each password again. |
| `BWS_SECRET_KEY` | random per start | Signs admin cookies. 32+ characters; set it, or admins are signed out on every restart. |
| `BWS_OIDC_ISSUER`, `BWS_OIDC_CLIENT_ID`, `BWS_OIDC_CLIENT_SECRET` | | OIDC sign-in. Redirect URI: `<public url>/admin/callback`. The secret is optional (public client + PKCE). |
| `BWS_ADMIN_EMAILS` | | Comma-separated emails allowed in. Required for OIDC. |
| `BWS_ADMIN_PASSWORD` | | Password sign-in instead of OIDC (16+ characters). |
| `BWS_DATA_DIR` | `/data` | Database and browser profiles. |
| `BWS_PORT`, `BWS_HOST` | `8080`, `0.0.0.0` | |
| `BWS_TIMEZONE`, `BWS_LOCALE` | `Europe/Madrid`, `es-ES` | What the browser reports. Match your own. |
| `BWS_HEALTH_MIN_MINUTES`, `BWS_HEALTH_MAX_MINUTES` | `20`, `40` | Window for the randomized health check. |
| `BWS_CHROMIUM_SANDBOX` | `false` | Chromium's sandbox needs user namespaces, which most container runtimes deny. Enable it where yours allows. |
| `BWS_NOVNC_DIR` | | noVNC files for the live view (set in the image). |
| `BWS_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxies whose `X-Forwarded-*` headers are trusted. |

## Running

**Kubernetes**: reference manifests in [`deploy/k8s/`](deploy/k8s) (one replica,
`Recreate`, PVC, restricted pod security, read-only root filesystem, egress
limited to DNS and public HTTPS). Fill in the `CHANGE-ME` values and create a
Secret `browser-sessions` with `BWS_SECRET_KEY`, `BWS_OIDC_CLIENT_SECRET` and `BWS_MASTER_KEY`.

**Docker**: `compose.yaml` publishes on `127.0.0.1:8080`; put secrets in `.env`.

**Development** (devenv shell; Xvfb, x11vnc, noVNC and Playwright's browsers
come from nixpkgs):

```bash
export BWS_ADMIN_PASSWORD=dev-password-1234567 BWS_PUBLIC_URL=http://localhost:8080
run      # python -m browser_sessions, data in ./.data
check    # tests. The driver tests run in headless Chromium against fake sites. They
         # skip when Chromium cannot start. CI sets BWS_REQUIRE_BROWSER, so there they fail.
lint     # ruff + pyright
```

`playwright` in `pyproject.toml`, the image tag in the `Dockerfile` and the
nixpkgs `playwright-driver` must stay on the same version.
