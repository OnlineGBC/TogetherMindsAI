import os
import config  # loads .env and exposes typed constants

# eventlet must be monkey-patched before any other imports when used
if config.ASYNC_MODE == "eventlet":
    import eventlet
    eventlet.monkey_patch()

import base64
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import io
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, make_response, flash, send_file, abort, Response, stream_with_context, g
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_socketio import SocketIO, join_room, emit
from cryptography.hazmat.primitives.asymmetric.ec import ECDSA
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import load_der_public_key
from cryptography.exceptions import InvalidSignature

from models import db, User, ChatMessage, Exercise, RateLimitEntry, TherapySession, AuditLog, Clinician, ClientAccount, SessionParticipant, NotificationLog, CopilotCard, SessionSummary, SessionHidden, SessionRecording, SessionStateCert, SessionLocation, CompAccess, AdminAuthCode, DiscountCode, PromoCode, Referral, ReferralPayment, HoursGrant, RecordAuthorisation, init_encryption, friendly_name_key
from authlib.integrations.flask_client import OAuth
from ai_therapist import detect_crisis
import copilot
import clinical_summary
import billing_codes
import recording
import billing
import admin_access
import roles
import hours
import documents
import feedback_email
from audit import log_event
from session_id import generate_session_id, normalise_join_input, rejoin_format_hint, rejoin_placeholder, filename_slug
from log_filter import install_log_filter

install_log_filter()   # redact PHI-bearing fields from all log output (finding 4.3)

app = Flask(__name__)
_secret_key = config.SECRET_KEY or os.environ.get("SECRET_KEY", "")
if not _secret_key:
    # Fail closed — never fall back to a hardcoded/guessable signing key, which
    # would allow session-cookie forgery. Set SECRET_KEY in the environment
    # (.env locally, Secret Manager on Cloud Run).
    raise RuntimeError("SECRET_KEY is required and has no default — set it in the environment.")
app.config["SECRET_KEY"] = _secret_key
app.config["SQLALCHEMY_DATABASE_URI"] = config.DATABASE_URL
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = config.SQLALCHEMY_ENGINE_OPTIONS
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# Session cookie hardening (HIPAA / finding 3.4)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = config.IS_PRODUCTION   # True on Cloud Run (HTTPS); False on localhost/test
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

# ---------------------------------------------------------------------------
# CSRF protection (HIPAA / finding 3 — defense in depth).
# Synchronizer-token pattern: a per-session token must accompany every
# state-changing request, via the `csrf_token` form field or the `X-CSRFToken`
# header. A cross-site page cannot read the token (same-origin policy), so it
# cannot forge a valid request even though the browser sends the login cookie.
# Endpoints authenticated by cryptographic signature rather than the session
# cookie are exempt (the Stripe webhook and the ECDSA client-auth API).
# ---------------------------------------------------------------------------

# View-function names exempt from CSRF: they authenticate by signature, not by
# the session cookie, and are called by non-browser / cross-origin clients.
_CSRF_EXEMPT = {
    "stripe_webhook",       # Stripe -> verified by STRIPE_WEBHOOK_SECRET signature
    "api_auth_register",    # ECDSA client auth (public-key registration)
    "api_auth_challenge",
    "api_auth_verify",
    # These check their OWN per-launch token (EhrLaunchContext.csrf_token),
    # not the session-wide one — see routes_ehr._launch_csrf_ok. The result
    # page can sit open for up to an hour across another tab's login, which
    # would otherwise invalidate the session-wide token from under it.
    "ehr_write_note", "ehr_load_summary", "ehr_add_billing_code", "ehr_refresh_sessions",
}
_CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _csrf_token() -> str:
    """The current session's CSRF token, created once per session."""
    tok = session.get("_csrf_token")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["_csrf_token"] = tok
    return tok


def _csrf_enabled() -> bool:
    """CSRF is enforced everywhere except under the pytest runner, which disables
    it by default so the suite needn't thread a token through every POST (the
    standard Flask-WTF testing behaviour). Production (TESTING unset) always
    enforces; test_csrf.py sets CSRF_ENABLED=True to exercise it.

    Read the live TESTING env var (not config.IS_TESTING) so another test
    reloading the config module can't accidentally flip enforcement on."""
    override = app.config.get("CSRF_ENABLED")
    if override is not None:
        return bool(override)
    return os.environ.get("TESTING", "").lower() not in ("1", "true")


@app.context_processor
def _inject_csrf_token():
    """Expose csrf_token to every template (forms + the meta tag read by JS)."""
    return {"csrf_token": _csrf_token()}


def _csp_nonce() -> str:
    """Per-request nonce shared by the CSP header and every inline <script>.

    Generated once per request and cached on flask.g so the value stamped into
    the templates (via the csp_nonce context variable) exactly matches the one
    allow-listed in the Content-Security-Policy header."""
    nonce = getattr(g, "_csp_nonce", None)
    if nonce is None:
        nonce = secrets.token_urlsafe(16)
        g._csp_nonce = nonce
    return nonce


@app.context_processor
def _inject_csp_nonce():
    """Expose csp_nonce to every template so inline scripts can carry it."""
    return {"csp_nonce": _csp_nonce()}


@app.before_request
def _csrf_protect():
    if not _csrf_enabled():
        return
    if request.method not in _CSRF_METHODS or request.endpoint is None:
        return
    if request.endpoint in _CSRF_EXEMPT:
        return
    submitted = request.headers.get("X-CSRFToken") or request.form.get("csrf_token") or ""
    expected = session.get("_csrf_token") or ""
    if not expected or not secrets.compare_digest(submitted, expected):
        return jsonify({"error": "csrf_invalid"}), 400


@app.before_request
def _idle_logout():
    """Automatic logoff after inactivity (HIPAA § 164.312(a)(2)(iii)).

    Any request from a logged-in user refreshes the clock; once the gap exceeds
    IDLE_TIMEOUT_SECONDS the session is cleared. The live-session console sends a
    presence heartbeat, so an open session never times out mid-session. Existing
    sessions carry no `_last_seen` yet — the first request just stamps it, so a
    deploy never mass-logs-out anyone."""
    if not session.get("user_id"):
        return
    now = int(time.time())
    last = session.get("_last_seen")
    if last is not None and (now - last) > config.IDLE_TIMEOUT_SECONDS:
        was_client = bool(session.get("client_account_id"))
        session.clear()
        p = request.path or ""
        if p.startswith("/api/") or p.startswith("/rtc/"):
            return jsonify({"error": "session_expired"}), 401
        return redirect(url_for("client_login" if was_client else "login"))
    session["_last_seen"] = now


# Paths a clinician may still reach before they have chosen a role. Anything that
# would strand them (signing out, the chooser itself) or that carries no product
# behaviour (legal text, static files, health checks).
_ROLE_CHOICE_EXEMPT = {
    "choose_role", "choose_role_post", "logout", "static",
    "privacy", "tos", "feedback_page", "api_feedback",
    "service_worker", "assetlinks", "login", "oauth_login", "oauth_callback",
    "client_login", "client_oauth_login", "client_oauth_callback",
    # An Epic launch can log a first-time clinician in mid-flow (see
    # routes_ehr._login_via_epic). Its action buttons are POST-only, so
    # bouncing that clinician out to /choose-role would 405 on the way back —
    # nothing in this flow reads role anyway, so it waits until their next
    # ordinary visit instead of interrupting the launch.
    "ehr_launch", "ehr_callback", "ehr_load_summary",
    "ehr_add_billing_code", "ehr_write_note", "ehr_refresh_sessions",
}


def _current_clinician_row():
    """The signed-in clinician's row, read once per request and cached on `g`.

    Two before_request handlers need it; without the cache each would issue its
    own SELECT on every page load.
    """
    cid = session.get("clinician_id")
    if not cid:
        return None
    if "clinician_row" not in g:
        g.clinician_row = db.session.get(Clinician, cid)
    return g.clinician_row


# Endpoints a switched-off account may still reach. Logging out must work, and
# the sign-in routes have to stay open or the redirect below would loop.
_DISABLED_EXEMPT = {
    "logout", "static", "login", "oauth_login", "oauth_callback",
    "privacy", "tos", "service_worker", "assetlinks",
}


@app.before_request
def _block_disabled_clinician():
    """End the session of an account an admin has switched off.

    Blocking at sign-in alone is not enough: someone already signed in when you
    disable them would keep working until they happened to log out. This bites on
    their next page load instead.
    """
    if request.endpoint in _DISABLED_EXEMPT or request.endpoint is None:
        return
    clin = _current_clinician_row()
    if clin is None or getattr(clin, "disabled_at", None) is None:
        return
    # Say WHICH account, and that it was this check rather than the sign-in one.
    # Without this the two paths produce an identical message and can only be
    # told apart by reasoning from outside the system.
    app.logger.warning(
        "DISABLED-BLOCK at request: id=%s provider=%s subject=%s disabled_at=%s path=%s",
        clin.id, getattr(clin, "provider", "?"),
        (getattr(clin, "provider_subject", "") or "")[:12],
        getattr(clin, "disabled_at", None), request.path)
    session.clear()
    if request.path.startswith("/api/") or request.path.startswith("/rtc/"):
        return jsonify({"error": "account_disabled"}), 403
    flash("This account has been switched off. "
          "Please contact the administrator.", "danger")
    return redirect(url_for("login"))


@app.before_request
def _require_role_choice():
    """Give a signed-in account with no role the caregiver role, without asking.

    Baby cam: nobody is shown a role picker. Only bites when role IS NULL, which
    after the one-time backfill means new accounts only. Clients are never touched
    — a role describes the practitioner, not the person they are seeing. An account
    that already has a role keeps it; only an admin changes it.
    """
    if request.endpoint in _ROLE_CHOICE_EXEMPT or request.endpoint is None:
        return
    clin = _current_clinician_row()
    if clin is None or roles.is_valid(getattr(clin, "role", None)):
        return
    clin.role = roles.CAREGIVER
    db.session.commit()
    log_event("role_chosen", user_id=clin.id, role=roles.CAREGIVER, automatic=True)


@app.after_request
def _security_headers(resp):
    """Baseline security headers on every response (defense in depth).

    HSTS is production-only (Cloud Run serves HTTPS; localhost/tests are HTTP)
    and deliberately omits includeSubDomains — not every subdomain is guaranteed
    HTTPS. X-Frame-Options is SAMEORIGIN so the app's own same-origin iframes
    (the Progress / content floating windows) keep working while cross-site
    framing (clickjacking) is blocked."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if config.IS_PRODUCTION:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")

    # Content-Security-Policy — ENFORCING (verified clean in Report-Only across a
    # full live session: camera, background blur / MediaPipe WASM, virtual
    # background, chat, transcript download). Allow-list reflects what the app loads:
    #  - jsDelivr: Bootstrap, Chart.js, LiveKit, Bootstrap-icons (CSS + fonts)
    #  - cdn.socket.io: Socket.IO client
    #  - esm.sh: dynamic import of LiveKit track-processors (background blur)
    #  - 'wasm-unsafe-eval' + worker-src blob:: MediaPipe WASM + workers for blur
    #  - wss:: LiveKit server (env-configured host) + AssemblyAI live transcription
    #  - style-src 'unsafe-inline': Bootstrap injects inline styles via JS
    #  - inline <script> run via the per-request nonce (no 'unsafe-inline')
    # 'unsafe-eval' is added ONLY on the live-session page (g.csp_allow_eval),
    # whose blur library needs JS eval; every other page is strict/no-eval.
    unsafe_eval = " 'unsafe-eval'" if getattr(g, "csp_allow_eval", False) else ""
    csp = (
        "default-src 'self'; "
        "script-src 'self' 'nonce-{n}' 'wasm-unsafe-eval'{ue} "
        "https://cdn.jsdelivr.net https://cdn.socket.io https://esm.sh; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "font-src 'self' https://cdn.jsdelivr.net; "
        # storage.googleapis.com: the LiveKit/MediaPipe blur pipeline fetches its
        # selfie-segmentation model (.tflite) from Google Cloud Storage.
        # wss: kept as a scheme (not a fixed host) on purpose: LiveKit's signaling
        # host is env-configured and TURN/relay fallback can use other wss hosts on
        # restrictive client networks. The strict, nonce-based script-src is the
        # real XSS control; a broad wss: is a deliberate, stated trade-off.
        "connect-src 'self' https://esm.sh https://cdn.jsdelivr.net "
        "https://storage.googleapis.com https://streaming.assemblyai.com wss:; "
        "worker-src 'self' blob:; "
        "frame-ancestors 'self'; base-uri 'self'; object-src 'none'"
    ).format(n=_csp_nonce(), ue=unsafe_eval)
    resp.headers.setdefault("Content-Security-Policy", csp)
    return resp


db.init_app(app)

# Per-IP rate limiter (finding 3.9).
# On Cloud Run, the real client IP arrives in X-Forwarded-For; using
# PROXIES_COUNT=1 tells flask-limiter to trust the first forwarded address.
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[],                          # no global default — limits are per-route only
    storage_uri="memory://",                    # in-process; resets on restart (acceptable for rate limiting)
    headers_enabled=True,                       # send X-RateLimit-* headers so clients can back off
)
app.config["RATELIMIT_PROXIES_COUNT"] = 1       # trust one proxy hop (Cloud Run load balancer)

socketio = SocketIO(
    app,
    async_mode=config.ASYNC_MODE,
    cors_allowed_origins=config.CORS_ALLOWED_ORIGINS,
    # Detect a departed client quickly. On polling transport the default ping cycle
    # can take ~45s to notice a client who navigated away, leaving their in-memory
    # presence slot occupied by a ghost — which made a 1:1's single client slot look
    # "full" to the same person returning. Tighter ping frees the slot in ~20s.
    ping_interval=10,
    ping_timeout=10,
    # Disable WebSocket upgrade when running under werkzeug's dev server.
    # werkzeug does not support WebSocket; upgrade attempts cause a 500 error
    # (AssertionError: write() before start_response).  In production the
    # async_mode is eventlet, which handles WebSocket natively, so upgrades
    # are allowed there.
    allow_upgrades=not (config.FLASK_DEBUG or config.IS_TESTING),
)

_RATE_WINDOW     = config.RATE_WINDOW_SECONDS
_RATE_MAX_MSGS   = config.RATE_MAX_MESSAGES
_MAX_MSG_LEN     = config.MAX_MESSAGE_LENGTH
# Therapist-led sessions are clinical records, retained ~6 years (HIPAA § 164.312(b)).
# The expired-session purge job sweeps any row whose retention_expires_at has passed
# (e.g. legacy AI-led sessions expired by the one-time migration below).
_CLINICAL_RETENTION_DELTA = timedelta(days=2192)   # ~6 years
_CAREGIVER_RETENTION_DELTA = timedelta(days=30)    # caregiver rooms: video only

# ---------------------------------------------------------------------------
# Clinician OAuth (OpenID Connect) — Google & Microsoft. Registered even when
# credentials are unset (the /login buttons just won't work until they are set).
# ---------------------------------------------------------------------------
oauth = OAuth(app)
oauth.register(
    name="google",
    client_id=config.GOOGLE_CLIENT_ID,
    client_secret=config.GOOGLE_CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid"},
)
oauth.register(
    name="microsoft",
    client_id=config.MICROSOFT_CLIENT_ID,
    client_secret=config.MICROSOFT_CLIENT_SECRET,
    server_metadata_url=(
        f"https://login.microsoftonline.com/{config.MICROSOFT_TENANT}/v2.0/.well-known/openid-configuration"
    ),
    client_kwargs={"scope": "openid"},
)
_OAUTH_PROVIDERS = ("google", "microsoft")

# Azure multi-tenant ("common"/"organizations"/"consumers") publishes a discovery
# issuer templated as https://login.microsoftonline.com/{tenantid}/v2.0, but the
# real id_token substitutes the signing tenant's GUID — so Authlib's default
# "iss must equal metadata issuer" check rejects every Microsoft sign-in. Validate
# the way Microsoft documents instead: the issuer must equal the template with
# {tenantid} replaced by the token's own `tid` claim.
_MS_ISS_RE = re.compile(r"^https://login\.microsoftonline\.com/[0-9a-fA-F-]{36}/v2\.0$")


def _validate_ms_issuer(claims, value):
    """Return True if `value` is a valid Microsoft tenant issuer for this token."""
    if not value:
        return False
    tid = claims.get("tid")
    if tid:
        return value == f"https://login.microsoftonline.com/{tid}/v2.0"
    # No tid claim — fall back to accepting a well-formed tenant issuer.
    return bool(_MS_ISS_RE.match(value))



# In-memory maps (ephemeral — reset on restart, which is acceptable for these)
room_mode: dict = {}
room_participants: dict = defaultdict(set)   # session_id → set of user_ids
sid_to_user: dict = {}                        # SocketIO SID → user_id
sid_to_session: dict = {}                     # SocketIO SID → session_id

# Display name tracking — all ephemeral, reset on server restart
session_display_names: dict = {}  # session_id → {user_id: display_name}
session_taken_names: dict   = {}  # session_id → set of lowercased names (permanent for session lifetime)
session_joined_users: dict  = {}  # session_id → ordered list of user_ids (join order, for default names)

# Therapist co-pilot state — all ephemeral, repopulated on join from the DB.
session_therapist_id: dict    = {}  # session_id → therapist user_id (set only for therapist-led sessions)
session_therapist_notes: dict = {}  # session_id → list[str] of the therapist's private notes (co-pilot context)
session_recent_cards: dict    = {}  # session_id → list[str] of recently shown card texts (dedup memory)
session_friendly_name: dict   = {}  # session_id → therapist-set shared session label (ephemeral)
session_pending_state: dict   = {}  # session_id → {user_id: USPS state} for clients awaiting licensure cert
session_copilot_cadence: dict = {}  # session_id → "more"|"less"|"stop" live-display setting (default "more")
session_copilot_emit_counter: dict = {}  # session_id → throttle counter used by the "less" cadence
# Deterministic crisis stand-down: once the therapist acknowledges a flagged
# safety concern, the co-pilot stops re-raising it (cards filtered, replies
# scrubbed) until NEW crisis language appears.
session_crisis_seen: set = set()   # session_ids where a crisis was ever detected
session_crisis_ack: set  = set()   # session_ids the therapist marked "handled — stand down"

# Phase 4 recording consent state — ephemeral, reset on restart.
session_recording_requested: dict = {}                  # session_id → bool (therapist wants to record)
session_recording_consent: dict   = defaultdict(dict)   # session_id → {user_id: bool}
session_recording_active: dict     = {}                  # session_id → SessionRecording.id (or None/-1 pending)

# Waiting room — clients who joined while no clinician was present. They are held
# out of the live session (no history, can't send) until the therapist arrives.
session_waiting: dict = defaultdict(set)                 # session_id → {user_id, …}

# Therapist presence is a DB-backed heartbeat (TherapySession.therapist_last_seen),
# NOT live socket state. A therapist is "present" if their page checked in within
# this window. The page heartbeats every ~15s, so two missed beats = absent.
THERAPIST_PRESENCE_WINDOW_SECONDS = 35


def _mark_therapist_seen(session_id: str) -> None:
    """Stamp the therapist's heartbeat for this session. Never raises."""
    if not session_id:
        return
    try:
        ts = db.session.get(TherapySession, session_id)
        if ts and ts.therapist_id:
            ts.therapist_last_seen = datetime.now(timezone.utc)
            db.session.commit()
    except Exception:
        db.session.rollback()


def _therapist_present(session_id: str) -> bool:
    """True if the session's therapist checked in within the presence window.

    Reads the DB heartbeat, so it survives restarts and doesn't flap with socket
    reconnects. A session with no therapist_id is not therapist-led (no gate)."""
    try:
        ts = db.session.get(TherapySession, session_id)
        if not ts or not ts.therapist_id:
            return False
        last = ts.therapist_last_seen
        if last is None:
            return False
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)   # DB may return naive UTC
        age = (datetime.now(timezone.utc) - last).total_seconds()
        return age <= THERAPIST_PRESENCE_WINDOW_SECONDS
    except Exception:
        return False


def _record_participation(session_id: str, user_id: str) -> None:
    """Idempotently record that `user_id` joined `session_id`.

    Lets "my sessions" surface a session for a signed-in client even if they
    never spoke. Safe to call on every (re)join — the unique constraint plus the
    existence check keep it to one row per (session, user). Never raises."""
    if not session_id or not user_id:
        return
    try:
        exists = (
            db.session.query(SessionParticipant.id)
            .filter_by(session_id=session_id, user_id=user_id)
            .first()
        )
        if exists:
            return
        db.session.add(SessionParticipant(
            session_id=session_id, user_id=user_id,
            joined_at=datetime.now(timezone.utc),
        ))
        db.session.commit()
    except Exception as exc:
        # Most likely a race on the unique constraint — already recorded.
        db.session.rollback()
        app.logger.debug("participation record skipped (%s)", type(exc).__name__)


def _therapist_room(session_id: str) -> str:
    """Private SocketIO room that only the session's therapist joins.

    Co-pilot cards are emitted here, never to the main session room, so clients
    are structurally unable to receive them (they are never added to this room).
    """
    return f"{session_id}::therapist"


def _build_transcript(session_id: str, limit: int = 100) -> str:
    """Build a speaker-labelled transcript of the last `limit` messages for the
    co-pilot's live AI context. (The downloaded transcript/cards are always the
    FULL record — see _transcript_data / _session_copilot_cards — never capped.)"""
    msgs = (
        ChatMessage.query
        .filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp.asc())
        .all()
    )
    therapist_id = session_therapist_id.get(session_id)
    lines = []
    for m in msgs[-limit:]:
        if m.user_id == therapist_id:
            who = "Therapist"
        elif m.user_id == "AI":
            who = "AI"
        else:
            who = m.display_name or "Client"
        lines.append(f"{who}: {m.text}")
    return "\n".join(lines)


def _run_copilot(session_id: str, mode: str, trigger_text: str = None,
                 trigger_user_id: str = None, trigger_msg_id: int = None) -> None:
    """Generate co-pilot cards and emit them to the therapist-only room.

    `trigger_text`, when given, is the latest client utterance — used for the
    zero-latency keyword risk check. `trigger_user_id` is the speaker of that
    turn, stored alongside the card. Never raises into the caller.
    """
    try:
        transcript = _build_transcript(session_id)
        notes = "\n".join(session_therapist_notes.get(session_id, []))
        cards = []
        # Safety risk alerts are ALWAYS on (never gated behind a paywall).
        if trigger_text:
            cards.extend(copilot.build_risk_cards(trigger_text))
        # The AI advisory (reference + LLM suggestions) is the paid "AI analysis"
        # tier — Pro or Premium. Free clinicians still get the safety alerts above.
        clinician = _session_clinician(session_id)
        if _has_ai_analysis(clinician):
            # Reference cards ARE the ICD codes — that is what they cite. So they
            # follow the ICD gate, not the AI one: a paying coach gets suggestions
            # but never a code.
            if _has_icd_codes(clinician):
                cards.extend(copilot.build_reference_cards(transcript))
            # The role decides what kind of suggestion fits. Without it every
            # practitioner got talking-therapy moves — a hypnotherapist was
            # offered "invite them to say more" mid-induction.
            cards.extend(copilot.generate_suggestions(
                transcript, mode=mode, therapist_notes=notes,
                role=roles.role_of(clinician)))

        recent = session_recent_cards.setdefault(session_id, [])
        cards = copilot.dedupe_cards(cards, recent)
        # Deterministic stand-down: once the therapist has acknowledged a flagged
        # safety concern, drop any card that re-surfaces crisis language (until a
        # new crisis message re-arms flagging).
        if session_id in session_crisis_ack:
            cards = [c for c in cards if not detect_crisis(c.get("text", ""))]
        if not cards:
            return
        for c in cards:
            recent.append(c["text"])
            # Link each card to the message that triggered it, so the console can
            # highlight the source chat bubble when the card is clicked.
            if trigger_msg_id is not None:
                c["trigger_msg_id"] = trigger_msg_id
        del recent[:-30]   # cap dedup memory

        # Cards (incl. safety/risk alerts) are ALWAYS saved to the record so the
        # downloaded files are complete, regardless of the therapist's chattiness
        # setting. The setting only controls what is shown LIVE in the panel.
        _persist_cards(session_id, cards, trigger_user_id)
        log_event("suggestions_generated", session_id=session_id, count=len(cards))
        if _copilot_should_emit(session_id):
            socketio.emit("suggestion_cards", {"cards": cards}, to=_therapist_room(session_id))
    except Exception as e:
        app.logger.error("copilot error: %s", type(e).__name__)


def _answer_therapist_note(session_id: str, user_id: str, question: str) -> None:
    """Generate the co-pilot's private reply to the therapist's note and emit it
    to the therapist-only room. Pro/Premium only (same tier as suggestions);
    always shown live (a direct answer is not subject to the chattiness cadence)
    and never reaches clients. Persisted so it replays on reconnect. Never raises.
    """
    try:
        if not _has_ai_analysis(_session_clinician(session_id)):
            socketio.emit("copilot_reply_locked",
                          {"message": "Co-pilot answers are a Pro feature — "
                                      "your note was saved to steer suggestions."},
                          to=_therapist_room(session_id))
            return
        transcript = _build_transcript(session_id)
        notes = "\n".join(session_therapist_notes.get(session_id, []))
        _clin = _session_clinician(session_id)
        answer = copilot.answer_therapist(
            question, transcript, notes, mode=room_mode.get(session_id, "solo"),
            allow_icd=_has_icd_codes(_clin), role=roles.role_of(_clin))
        # Deterministic stand-down: once the therapist has acknowledged a flagged
        # safety concern, strip any sentence that re-raises crisis language from
        # the reply, so the co-pilot cannot keep bringing it up.
        if answer and session_id in session_crisis_ack:
            answer = copilot.scrub_crisis_sentences(answer)
            if not answer:
                answer = "Noted — continuing with regular feedback."
        if not answer:
            return
        card = {"type": "reply", "text": answer, "question": question}
        _persist_cards(session_id, [card], user_id)
        log_event("copilot_reply", session_id=session_id, user_id=user_id)
        socketio.emit("copilot_reply", {"card": card}, to=_therapist_room(session_id))
    except Exception as e:
        app.logger.error("copilot reply error: %s", type(e).__name__)


def _copilot_should_emit(session_id: str) -> bool:
    """Whether to show co-pilot cards LIVE, per the therapist's chattiness setting:
    more = every message (default), less = ~1 in 3, stop = never. Saving to the
    record is unaffected (see _run_copilot)."""
    cadence = session_copilot_cadence.get(session_id, "more")
    if cadence == "stop":
        return False
    if cadence != "less":
        return True
    n = session_copilot_emit_counter.get(session_id, 0) + 1
    session_copilot_emit_counter[session_id] = n
    return (n % 3) == 0


def _persist_cards(session_id: str, cards: list, trigger_user_id: str = None) -> None:
    """Store emitted co-pilot cards so the console can replay full history later.

    Best-effort and isolated: a storage failure must never disrupt the live
    session (the cards have already been emitted), so it is caught and rolled
    back on its own.
    """
    import json
    try:
        for c in cards:
            db.session.add(CopilotCard(
                session_id=session_id,
                card_type=c.get("type", "observation"),
                text=c.get("text", ""),
                payload=json.dumps(c, sort_keys=True),
                confidence=c.get("confidence"),
                trigger_user_id=trigger_user_id,
            ))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.error("copilot card persist failed: %s", type(e).__name__)


def _emit_card_history(session_id: str) -> None:
    """Replay stored co-pilot cards to the just-joined therapist console.

    Emits to the requesting socket only (called from on_join inside the
    therapist-only branch), so clients can never receive the history.
    """
    import json
    try:
        stored = (
            CopilotCard.query
            .filter_by(session_id=session_id)
            .order_by(CopilotCard.created_at.asc(), CopilotCard.id.asc())
            .all()
        )
        if not stored:
            return
        cards = []
        for row in stored:
            try:
                cards.append(json.loads(row.payload))
            except (ValueError, TypeError):
                cards.append({"type": row.card_type, "text": row.text})
        emit("card_history", {"cards": cards})
    except Exception as e:
        app.logger.error("card history load failed: %s", type(e).__name__)


# ---------------------------------------------------------------------------
# Session modes — solo / couple / group are one multi-user realtime engine that
# differs only in presentation and the default participant-name scheme. This
# table centralises those per-mode strings; the room route and template read
# from it instead of branching. `mode` stays authoritative session data, so a
# couple session is always rendered (and advised on) as a couple.
# ---------------------------------------------------------------------------
MODE_CONFIG = {
    "solo": {
        "label": "1:1 Session",
        "icon": "person-fill",
        "placeholder": "Type a message…",
        "name_prefix": "Solo",
    },
    "couple": {
        "label": "Couple Check-in",
        "icon": "people-fill",
        "placeholder": "Type a message…",
        "name_prefix": "Partner",
    },
    "group": {
        "label": "Group Circle",
        "icon": "person-lines-fill",
        "placeholder": "Share with the group…",
        "name_prefix": "GroupMember",
    },
}


def _default_display_name(mode: str, position: int) -> str:
    """Return the default display name for a participant given their join position."""
    prefix = MODE_CONFIG.get(mode, {}).get("name_prefix", "Participant")
    return f"{prefix}{position}"


# Per-mode client capacity. "Clients" are participants other than the session's
# therapist: solo allows 1, couple allows 2, group is unlimited (no entry).
_MODE_CLIENT_CAP = {"solo": 1, "couple": 2}


def _session_is_full(session_id, mode, user_id, therapist_id) -> bool:
    """True if a non-therapist user joining would exceed the mode's client cap.

    The therapist is never counted, and the joining user is excluded from the
    tally — so the therapist, and any client reconnecting/reloading, are always
    allowed back in. Counts only participants currently present.
    """
    cap = _MODE_CLIENT_CAP.get(mode)
    if cap is None or user_id == therapist_id:
        return False
    current_clients = {
        u for u in room_participants.get(session_id, set())
        if u != therapist_id and u != user_id
    }
    return len(current_clients) >= cap


def _claim_display_name(session_id: str, user_id: str, name: str) -> None:
    """Store a display name in both active and taken dicts, and persist it so the
    same user (same browser id / signed-in account) gets it back on rejoin."""
    session_display_names.setdefault(session_id, {})[user_id] = name
    session_taken_names.setdefault(session_id, set()).add(name.lower())
    try:
        row = SessionParticipant.query.filter_by(session_id=session_id, user_id=user_id).first()
        if row is None:
            row = SessionParticipant(session_id=session_id, user_id=user_id,
                                     joined_at=datetime.now(timezone.utc))
            db.session.add(row)
        row.display_name = name
        db.session.commit()
    except Exception:
        # Persistence is best-effort — must never disrupt the caller (and must not
        # raise even when called outside an app/DB context, e.g. unit tests).
        try:
            db.session.rollback()
        except Exception:
            pass


def _restore_display_names(session_id: str) -> None:
    """Load persisted display names into the in-memory maps the first time a
    session is touched (e.g. after a restart), so leavers keep their name on
    rejoin. Idempotent — only loads when the session isn't already in memory."""
    if session_id in session_display_names:
        return
    try:
        rows = SessionParticipant.query.filter_by(session_id=session_id).all()
        names = {r.user_id: r.display_name for r in rows if r.display_name}
        if names:
            session_display_names[session_id] = dict(names)
            session_taken_names.setdefault(session_id, set()).update(n.lower() for n in names.values())
    except Exception:
        app.logger.error("restore display names failed (%s)", session_id)


def _is_name_taken(session_id: str, user_id: str, name: str) -> bool:
    """Return True if name is already taken by *another* user in this session."""
    taken = session_taken_names.get(session_id, set())
    if name.lower() not in taken:
        return False
    # Allow a user to re-confirm their own current name
    current = session_display_names.get(session_id, {}).get(user_id, "")
    return name.lower() != current.lower()


# ---------------------------------------------------------------------------
# Rate limiting — SQLite-backed sliding window
# ---------------------------------------------------------------------------

def _check_rate_limit(user_id: str) -> bool:
    """Return True if within limit, False if exceeded. Persists across restarts."""
    now = time.time()
    cutoff = now - _RATE_WINDOW
    RateLimitEntry.query.filter(
        RateLimitEntry.user_id == user_id,
        RateLimitEntry.timestamp < cutoff,
    ).delete(synchronize_session=False)
    count = RateLimitEntry.query.filter_by(user_id=user_id).count()
    if count >= _RATE_MAX_MSGS:
        db.session.commit()
        return False
    db.session.add(RateLimitEntry(user_id=user_id, timestamp=now))
    db.session.commit()
    return True


def _purge_expired_sessions():
    """Delete sessions (and their messages) whose 30-day retention window has expired.

    Also retires audit log rows older than 6 years (HIPAA § 164.312(b)).
    Called once on startup and then every 24 hours by APScheduler.
    Safe to call in tests — uses app.app_context() internally.
    """
    try:
        with app.app_context():
            now = datetime.now(timezone.utc)
            expired = TherapySession.query.filter(
                TherapySession.retention_expires_at != None,
                TherapySession.retention_expires_at < now,
            ).all()

            # Capture IDs before deletion so we can log after the commit
            purged = [(ts.id, ts.created_by) for ts in expired]

            for ts in expired:
                ChatMessage.query.filter_by(session_id=ts.id).delete(synchronize_session=False)
                CopilotCard.query.filter_by(session_id=ts.id).delete(synchronize_session=False)
                SessionSummary.query.filter_by(session_id=ts.id).delete(synchronize_session=False)
                SessionHidden.query.filter_by(session_id=ts.id).delete(synchronize_session=False)
                # DB rows only — the GCS recording objects are governed by their own
                # 30-day retention (Phase 4 Step 3).
                SessionRecording.query.filter_by(session_id=ts.id).delete(synchronize_session=False)
                Exercise.query.filter_by(user_id=ts.created_by).delete(synchronize_session=False)
                RateLimitEntry.query.filter_by(user_id=ts.created_by).delete(synchronize_session=False)
                db.session.delete(ts)

            if purged:
                db.session.commit()
                app.logger.info("Purged %d expired session(s).", len(purged))
                for sid, uid in purged:
                    log_event("session_purged_auto", session_id=sid, user_id=uid,
                              trigger="scheduler")

            # Retire audit logs older than 6 years (HIPAA minimum retention satisfied)
            six_years_ago = now - timedelta(days=6 * 365)
            old_count = AuditLog.query.filter(AuditLog.timestamp < six_years_ago).delete(
                synchronize_session=False
            )
            if old_count:
                db.session.commit()
                app.logger.info("Retired %d audit log row(s) older than 6 years.", old_count)

    except Exception as exc:
        app.logger.error("Session purge job failed: %s", exc)


def _backfill_clinician_roles() -> None:
    """Give every existing account a role, once.

    Admin addresses become psychotherapists; everyone else becomes a
    hypnotherapist. Their billing fields are cleared at the same time, because the
    old Free/Pro/Premium tiers are being replaced and any stored plan refers to a
    price that no longer exists. Nobody is subscribed, so nothing of value is lost
    — and it also clears test-mode Stripe ids that live Stripe cannot see.

    Only touches rows where role IS NULL, so it runs once per account and is safe
    on every later boot. Matching is done in Python, not SQL: Clinician.email is
    encrypted with a non-deterministic cipher, so an equality query can never
    match it. Never raises — a failed backfill must not stop the app booting.
    """
    try:
        pending = Clinician.query.filter(Clinician.role.is_(None)).all()
        if not pending:
            return
        admins = set(config.ADMIN_EMAILS or [])
        for clin in pending:
            email = (getattr(clin, "email", "") or "").strip().lower()
            clin.role = (roles.PSYCHOTHERAPIST if email and email in admins
                         else roles.HYPNOTHERAPIST)
            clin.plan = "free"
            clin.subscription_status = None
            clin.stripe_customer_id = None
            clin.current_period_end = None
        db.session.commit()
        app.logger.info("Backfilled role for %d clinician account(s).", len(pending))
    except Exception as exc:
        db.session.rollback()
        app.logger.error("clinician role backfill failed: %s", type(exc).__name__)


if not config.IS_TESTING:
    config.secure_env_file()
    config.validate_config()
    init_encryption(config.FIELD_ENCRYPTION_KEY)
    with app.app_context():
        db.create_all()
        # One-time migration: drop the nickname column — friendly names are now
        # local-only (localStorage) and no longer stored server-side.
        from sqlalchemy import text
        try:
            db.session.execute(text("ALTER TABLE therapy_sessions DROP COLUMN nickname"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already removed or never existed
            # rollback (not pass) is required: on Postgres a failed statement
            # aborts the transaction, which would block the migrations below.

        # One-time migration: add the therapist_id column for therapist-led
        # sessions. create_all() does not alter existing tables, so add it here.
        # Idempotent: a no-op once the column exists. Works on SQLite and Postgres.
        try:
            db.session.execute(text("ALTER TABLE therapy_sessions ADD COLUMN therapist_id VARCHAR(36)"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists

        # Batch D: shared friendly name on the session + persisted display name on
        # participants. Idempotent. (Uniqueness for friendly_name is enforced in the
        # app; create_all adds the unique index on fresh DBs.)
        for ddl in (
            "ALTER TABLE therapy_sessions ADD COLUMN friendly_name VARCHAR(60)",
            "ALTER TABLE session_participants ADD COLUMN display_name VARCHAR(60)",
            "ALTER TABLE therapy_sessions ADD COLUMN download_token VARCHAR(64)",
            # TIMESTAMP (not DATETIME) — DATETIME is invalid on Postgres and would
            # silently leave the column missing, causing 500s.
            "ALTER TABLE therapy_sessions ADD COLUMN therapist_last_seen TIMESTAMP",
        ):
            try:
                db.session.execute(text(ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()  # column already exists

    import threading   # used by the purge-job daemon thread below

    # Add retention_expires_at column if it doesn't exist yet (one-time migration)
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text(
                "ALTER TABLE therapy_sessions ADD COLUMN retention_expires_at TIMESTAMP"
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists (rollback clears the aborted txn)

    # Add display_name column to chat_messages for participant identification
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text(
                "ALTER TABLE chat_messages ADD COLUMN display_name VARCHAR(60)"
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists (rollback clears the aborted txn)

    # Add the encrypted clinician email column (Phase 4 Step 3) — used to send
    # clinicians their own recording links + retention notices. Idempotent.
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text("ALTER TABLE clinicians ADD COLUMN email TEXT"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists

    # Subscription billing columns on clinicians (Phase 4 Step 4). Idempotent.
    with app.app_context():
        from sqlalchemy import text
        for ddl in (
            "ALTER TABLE clinicians ADD COLUMN stripe_customer_id VARCHAR(64)",
            "ALTER TABLE clinicians ADD COLUMN plan VARCHAR(16)",
            "ALTER TABLE clinicians ADD COLUMN subscription_status VARCHAR(24)",
            # TIMESTAMP (not DATETIME): DATETIME is not a valid Postgres type, so the
            # ALTER would fail there and the column would silently never be created.
            "ALTER TABLE clinicians ADD COLUMN current_period_end TIMESTAMP",
        ):
            try:
                db.session.execute(text(ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()  # column already exists

    # Practitioner role (roles.py) and the admin switch-off. Idempotent.
    #
    # Both ALTERs must land BEFORE the backfill below. The backfill queries
    # Clinician, and SQLAlchemy selects every column the model declares — so on
    # the first boot after either column is added, that query fails with "no such
    # column" if the table has not caught up yet.
    with app.app_context():
        from sqlalchemy import text
        for ddl in (
            "ALTER TABLE clinicians ADD COLUMN role VARCHAR(32)",
            # TIMESTAMP (not DATETIME): DATETIME is not a valid Postgres type, so the
            # ALTER would fail there and the column would silently never be created.
            "ALTER TABLE clinicians ADD COLUMN disabled_at TIMESTAMP",
        ):
            try:
                db.session.execute(text(ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()  # column already exists
        _backfill_clinician_roles()

    # Usage-alert bookkeeping on promo_codes. create_all() makes new TABLES but
    # never adds a column to one that already exists, so these need saying.
    # TIMESTAMP, not DATETIME — DATETIME is not a valid Postgres type and the
    # column would silently never appear.
    with app.app_context():
        from sqlalchemy import text
        for ddl in (
            "ALTER TABLE promo_codes ADD COLUMN last_seen_uses INTEGER DEFAULT 0",
            # DEFAULT FALSE, not 0: Postgres rejects an integer default on a
            # boolean column, and the except below would hide it.
            "ALTER TABLE promo_codes ADD COLUMN alerted_nearly BOOLEAN DEFAULT FALSE",
            "ALTER TABLE promo_codes ADD COLUMN alerted_spent BOOLEAN DEFAULT FALSE",
            "ALTER TABLE promo_codes ADD COLUMN last_burst_alert TIMESTAMP",
        ):
            try:
                db.session.execute(text(ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()  # column already exists

    # Which TogetherMindsAI session a chart note was loaded from ("Load recap").
    # ehr_launch_contexts already existed before this column, so create_all()
    # will never add it on its own. TEXT, not VARCHAR — it holds ciphertext,
    # like the other ids on this table.
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text(
                "ALTER TABLE ehr_launch_contexts ADD COLUMN session_id TEXT"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists

    # Per-launch CSRF secret, replacing reliance on the Flask session's own
    # token for these routes (see models.EhrLaunchContext.csrf_token).
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text(
                "ALTER TABLE ehr_launch_contexts ADD COLUMN csrf_token TEXT"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists

    # Move the one-off discount code into the merged promo_codes table. The two
    # cards became one, so the live 100%-off testing code has to appear in the
    # list with everything else. Copies the record only — the Stripe code itself
    # is untouched and keeps working either way. Idempotent, and never raises:
    # losing this copy costs a row on a screen, not a working code.
    with app.app_context():
        try:
            legacy = DiscountCode.query.order_by(DiscountCode.id.desc()).first()
            if legacy is not None and legacy.promo_id:
                already = PromoCode.query.filter_by(code=legacy.code).first()
                if already is None:
                    db.session.add(PromoCode(
                        label="Testing (100% off)", email=None, code=legacy.code,
                        discount_pct=100, commission_pct=0, max_uses=None,
                        promo_id=legacy.promo_id, active=bool(legacy.active),
                        created_at=legacy.updated_at or datetime.now(timezone.utc),
                        created_by=legacy.updated_by))
                    db.session.commit()
                    app.logger.info("Copied the legacy discount code into promo_codes.")
        except Exception as exc:
            db.session.rollback()
            app.logger.warning("legacy discount code copy skipped: %s", type(exc).__name__)

    # Add the recording 24h-before-deletion reminder timestamp (Phase 4 Step 3).
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text("ALTER TABLE session_recordings ADD COLUMN reminder_sent_at TIMESTAMP"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists
        # Early ("about a week left") warning timestamp. TIMESTAMP, not DATETIME —
        # DATETIME is invalid on Postgres and the column would silently never appear.
        try:
            db.session.execute(text("ALTER TABLE session_recordings ADD COLUMN early_reminder_sent_at TIMESTAMP"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists
        # Opaque download token (Phase 4 Step 3 security) — keeps the session id
        # out of the download URL. Idempotent.
        try:
            db.session.execute(text("ALTER TABLE session_recordings ADD COLUMN download_token VARCHAR(64)"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # column already exists

    # Widen the licensure location code so it can hold a country ("C:FR"), not
    # just a 2-letter U.S. state. Idempotent — a no-op on SQLite (no length
    # enforcement) and where the column is already wide enough.
    with app.app_context():
        from sqlalchemy import text
        try:
            db.session.execute(text("ALTER TABLE session_state_certs ALTER COLUMN state TYPE VARCHAR(8)"))
            db.session.commit()
        except Exception:
            db.session.rollback()  # SQLite (unsupported/unneeded), or already wide

    # Remove prompt/response columns from exercises — conversation text is now
    # stored only in chat_messages (encrypted). Metadata-only exercise records
    # are sufficient for the progress chart.
    with app.app_context():
        from sqlalchemy import text, inspect as sa_inspect
        col_names = {c["name"] for c in sa_inspect(db.engine).get_columns("exercises")}
        for col in ("prompt", "response"):
            if col in col_names:
                try:
                    db.session.execute(text(f"ALTER TABLE exercises DROP COLUMN {col}"))
                    db.session.commit()
                except Exception:
                    pass

    # Encrypt the previously-plaintext PHI-adjacent name columns: display_name on
    # chat_messages + session_participants, friendly_name on therapy_sessions,
    # plus the deterministic friendly_name_key lookup. Columns are widened to TEXT
    # (ciphertext is longer than the old VARCHAR(60)); a backfill re-encrypts
    # existing plaintext rows in place. The model's _GracefulEncryptedType reads
    # any not-yet-migrated plaintext transparently, so reads never break — even
    # mid-backfill. Idempotent: already-ciphertext rows are skipped, so repeat
    # startups are a no-op.
    with app.app_context():
        from sqlalchemy import text
        from sqlalchemy_utils import StringEncryptedType
        from sqlalchemy_utils.types.encrypted.encrypted_type import FernetEngine
        from models import _encryption_key as _enc_key

        # Widen to hold ciphertext + add the lookup-key column (no-op on SQLite,
        # which ignores VARCHAR length and rejects ALTER COLUMN TYPE).
        for ddl in (
            "ALTER TABLE chat_messages ALTER COLUMN display_name TYPE TEXT",
            "ALTER TABLE session_participants ALTER COLUMN display_name TYPE TEXT",
            "ALTER TABLE therapy_sessions ALTER COLUMN friendly_name TYPE TEXT",
            "ALTER TABLE therapy_sessions ADD COLUMN friendly_name_key VARCHAR(64)",
        ):
            try:
                db.session.execute(text(ddl))
                db.session.commit()
            except Exception:
                db.session.rollback()   # unsupported on SQLite / column already correct
        try:
            db.session.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_therapy_sessions_friendly_name_key "
                "ON therapy_sessions (friendly_name_key)"
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()

        # A strict (non-graceful) encrypted type: decrypt succeeds only on real
        # ciphertext, so it doubles as the "already encrypted?" test.
        _strict = StringEncryptedType(db.Text, lambda: _enc_key[0], FernetEngine)
        _dialect = db.engine.dialect

        def _is_ciphertext(raw):
            try:
                _strict.process_result_value(raw, _dialect)
                return True
            except Exception:
                return False   # legacy plaintext

        def _encrypt(plaintext):
            return _strict.process_bind_param(plaintext, _dialect)

        def _backfill_plain(table, col):
            try:
                rows = db.session.execute(
                    text(f"SELECT id, {col} FROM {table} WHERE {col} IS NOT NULL")
                ).fetchall()
                for rid, raw in rows:
                    if raw in (None, "") or _is_ciphertext(raw):
                        continue
                    db.session.execute(
                        text(f"UPDATE {table} SET {col} = :v WHERE id = :id"),
                        {"v": _encrypt(raw), "id": rid},
                    )
                db.session.commit()
            except Exception:
                db.session.rollback()

        _backfill_plain("chat_messages", "display_name")
        _backfill_plain("session_participants", "display_name")

        # therapy_sessions.friendly_name: re-encrypt AND populate the lookup key.
        # The key is derived from the plaintext, so it must be computed before the
        # value is encrypted.
        try:
            rows = db.session.execute(text(
                "SELECT id, friendly_name FROM therapy_sessions WHERE friendly_name IS NOT NULL"
            )).fetchall()
            for rid, raw in rows:
                if raw in (None, "") or _is_ciphertext(raw):
                    continue
                db.session.execute(
                    text("UPDATE therapy_sessions SET friendly_name = :v, friendly_name_key = :k WHERE id = :id"),
                    {"v": _encrypt(raw), "k": friendly_name_key(raw), "id": rid},
                )
            db.session.commit()
        except Exception:
            db.session.rollback()

    # Force-expire legacy sessions whose IDs aren't the current canonical
    # randomized-private-key format (session_id.SESSION_ID_LENGTH). The
    # scheduled purge below will sweep them in the next pass. Idempotent:
    # matching rows already have their retention bumped down, repeat runs
    # are a no-op.
    with app.app_context():
        from sqlalchemy import func
        from session_id import SESSION_ID_LENGTH
        try:
            now_utc = datetime.now(timezone.utc)
            updated = (
                TherapySession.query
                .filter(func.length(TherapySession.id) != SESSION_ID_LENGTH)
                .filter((TherapySession.retention_expires_at == None) | (TherapySession.retention_expires_at > now_utc))
                .update({TherapySession.retention_expires_at: now_utc}, synchronize_session=False)
            )
            db.session.commit()
            if updated:
                app.logger.info(
                    "Force-expired %d legacy session(s) with non-%d-char IDs.",
                    updated, SESSION_ID_LENGTH
                )
        except Exception as exc:
            db.session.rollback()
            app.logger.warning("Legacy session expiration migration skipped: %s", exc)

    from apscheduler.schedulers.background import BackgroundScheduler
    _scheduler = BackgroundScheduler()
    _scheduler.add_job(_purge_expired_sessions, "interval", hours=24, id="purge_expired_sessions")
    _scheduler.start()
    # Run once immediately on startup to catch any sessions that expired while the app was down
    threading.Thread(target=_purge_expired_sessions, daemon=True).start()
    # NOTE: the annual ICD-refresh reminder job + startup catch-up are registered
    # at the bottom of this module — they reference functions defined further down,
    # so they must be wired AFTER those defs (this block runs during import).


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

@app.errorhandler(429)
def ratelimit_handler(e):
    """Return JSON for rate-limit errors so the client can show a clear message."""
    return jsonify({"error": "Too many attempts. Please wait a few minutes and try again."}), 429


def _wants_json() -> bool:
    """True for API callers, who should get JSON rather than an HTML page."""
    return (request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json")


@app.errorhandler(404)
def not_found_handler(e):
    """Branded 404. Deliberately identical for a mistyped URL and for a page the
    caller isn't allowed to see (e.g. /accessadmin), so the response never reveals
    which of the two it was."""
    if _wants_json():
        return jsonify({"error": "not_found"}), 404
    # Remember where they were headed, so signing in brings them back to it
    # instead of dropping them on the dashboard. Asking for /accessadmin while
    # signed out lands here, and that is the case worth fixing.
    #
    # Stashed in the SESSION, deliberately not put in the login link. A visible
    # ?next= would appear only for paths that really exist, which would tell a
    # prober that /accessadmin is a real page — exactly what returning 404
    # instead of 403 is meant to hide. In the session the two pages stay
    # identical, and it costs nothing to remember a path that turns out not to
    # exist: that one simply 404s again.
    nxt = _safe_next(request.path)
    if nxt:
        session["post_login_next"] = nxt
    try:
        return render_template("404.html"), 404
    except Exception:                      # never let the error page error
        app.logger.warning("404 template failed to render")
        return "Page not found.", 404


@app.errorhandler(500)
@app.errorhandler(Exception)
def server_error_handler(e):
    """Branded 500. Re-raises HTTP errors (404, 403, …) so their own handlers and
    status codes still apply — this catch-all is only for genuine crashes."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("unhandled error at %s", request.path)
    # The request that crashed may have left the session unusable, which would
    # then break the template's own context processors.
    try:
        db.session.rollback()
    except Exception:
        pass
    if _wants_json():
        return jsonify({"error": "server_error"}), 500
    try:
        return render_template("500.html"), 500
    except Exception:
        app.logger.warning("500 template failed to render")
        return "Something went wrong. Please try again.", 500


# Routes — pages
# ---------------------------------------------------------------------------

_SW_PATH = os.path.join(os.path.dirname(__file__), "static", "js", "sw.js")


@app.route("/sw.js")
def service_worker():
    """Serve the PWA service worker with the Cloud Run revision baked in.

    Substitutes the __BUILD_VERSION__ placeholder in static/js/sw.js with the
    current K_REVISION (set automatically by Cloud Run on every deploy; falls
    back to 'dev' locally). The cache name therefore changes on every deploy,
    causing the new SW's activate handler to delete the prior deploy's cache
    and re-precache fresh assets — no manual cache-version bumps required.
    """
    with open(_SW_PATH, "r", encoding="utf-8") as f:
        body = f.read()
    build_version = os.environ.get("K_REVISION", "dev")
    body = body.replace("__BUILD_VERSION__", build_version)
    response = make_response(body)
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/.well-known/assetlinks.json")
def assetlinks():
    """Digital Asset Links — required by TWA to verify domain ownership.

    The package is the FamilyCareCam Android app. Fingerprints: the upload key
    (familycarecam.keystore, used by a build installed directly) and the three
    Play App Signing certificates shown in Play Console > Protected with Play >
    App signing (what a Play install is signed with). The old TogetherMindsAI
    key must not vouch for this app.
    """
    import json as _json
    payload = [
        {
            "relation": [
                "delegate_permission/common.handle_all_urls",
                "delegate_permission/common.get_login_creds"
            ],
            "target": {
                "namespace": "android_app",
                "package_name": "com.onlinegbc.familycarecam",
                "sha256_cert_fingerprints": [
                    "87:F0:7F:B0:F9:F2:9C:33:31:ED:F5:ED:57:37:48:79:76:E5:BB:69:C7:01:34:89:59:50:4F:1F:EF:CB:7E:21",
                    "0A:D9:84:B1:71:C4:A1:39:D9:88:84:D0:49:AE:E8:5D:03:A9:7F:4B:A3:F9:AE:B9:E5:76:66:82:28:FA:08:2C",
                    "19:79:02:69:FB:F1:1B:FD:F9:02:AC:73:AB:D2:B2:FF:59:7D:83:07:91:AA:89:8A:E4:5F:D1:4E:31:82:9E:70",
                    "25:47:8D:31:B5:6D:BB:0F:0A:E7:44:FC:BF:08:95:7B:69:07:B1:17:91:33:30:97:A0:3E:D9:53:A4:3A:5F:0B"
                ]
            }
        }
    ]
    response = make_response(_json.dumps(payload, indent=2))
    response.headers["Content-Type"] = "application/json"
    return response


@app.route("/")
def root():
    # Always land first-touch on the welcome/landing page.
    return redirect(url_for("welcome"))


@app.route("/welcome")
def welcome():
    return render_template("welcome.html")


# ---------------------------------------------------------------------------
# Clinician OAuth login — Google & Microsoft (OpenID Connect)
# ---------------------------------------------------------------------------

def _current_clinician_id():
    """Return the logged-in clinician's account id, or None."""
    return session.get("clinician_id")


def _current_client_account_id():
    """Return the logged-in client's account id, or None."""
    return session.get("client_account_id")


@app.context_processor
def _inject_role_words():
    """Expose `words` — the role-appropriate wording — to every template.

    Which role's wording applies:
      * inside a session, the practitioner RUNNING it, so a client sees language
        that matches who they are actually seeing, not their own account type;
      * otherwise the signed-in practitioner's own;
      * otherwise the clinical wording, which is how the app read before roles.

    Best-effort: a lookup problem falls back to the clinical wording rather than
    rendering a page with no words at all.
    """
    role = roles.DEFAULT_ROLE
    try:
        sid = (request.view_args or {}).get("session_id") if request else None
        clin = _session_clinician(sid) if sid else None
        if clin is None:
            cid = session.get("clinician_id")
            clin = db.session.get(Clinician, cid) if cid else None
        role = roles.role_of(clin)
    except Exception:
        pass
    return {"words": roles.words(role), "role_name": role}


@app.context_processor
def _inject_auth_state():
    """Expose login state to every template (drives the navbar + account menu).

    The clinician's email and the sign-in provider (google/microsoft) are looked
    up here so the navbar can show an account menu. Only the logged-in owner ever
    sees their own email; it is never placed in the cookie (kept encrypted at
    rest, decrypted server-side per render). Client accounts store no email, so
    only their provider is exposed."""
    cid = session.get("clinician_id")
    aid = session.get("client_account_id")
    email = None
    provider = None
    subject = None
    if cid:
        clin = db.session.get(Clinician, cid)
        if clin:
            email, provider, subject = clin.email, clin.provider, clin.provider_subject
    elif aid:
        acct = db.session.get(ClientAccount, aid)
        if acct:
            provider = acct.provider   # ClientAccount deliberately stores no email
    return {
        "current_clinician_id": cid,
        "current_client_account_id": aid,
        "current_email": email,
        "current_provider": provider,
        # Shown only when there is no email to show instead (Epic logins
        # today — see routes_ehr._login_via_epic, which captures no email).
        # Not secret: an opaque, non-reversible subject id, not PII.
        "current_provider_subject": subject,
        "current_year": datetime.now(timezone.utc).year,
    }


# ---------------------------------------------------------------------------
# Shared OAuth plumbing — used by BOTH the clinician routes (/auth/...) and the
# client routes (/client/auth/...). The network/OIDC exchange lives here once;
# each role's route owns only "which account to create and where to send them".
# ---------------------------------------------------------------------------

# Marks the one automatic re-try of a sign-in whose cookie went missing. It rides in
# the OAuth `state` (the provider hands it back unchanged) because the cookie is
# exactly what was lost, so the guard cannot live there.
_OAUTH_RETRY_PREFIX = "r1."


# Which Google account last signed in on this browser. Used ONLY as Google's
# `login_hint` on the one automatic re-try, so Google picks the same account instead
# of asking. A hint can only pre-select an account; it grants nothing.
_LOGIN_HINT_COOKIE = "tm_login_hint"


def _remember_login_hint(response, provider, email):
    """Save the signed-in Google account's email on `response` (kept a year, apart
    from the session cookie so it survives a lost or cleared login cookie)."""
    if provider == "google" and email and "@" in email and len(email) <= 254:
        response.set_cookie(_LOGIN_HINT_COOKIE, email, max_age=365 * 24 * 3600, path="/",
                            secure=config.IS_PRODUCTION, httponly=True, samesite="Lax")
    return response


def _login_hint():
    """The saved account email, or None when missing or not shaped like an email."""
    value = (request.cookies.get(_LOGIN_HINT_COOKIE) or "").strip()
    return value if "@" in value and " " not in value and len(value) <= 254 else None


def _oauth_retry_url(provider, login_endpoint):
    """URL to restart a sign-in whose callback arrived with no session cookie, or
    None when no retry applies (already retried, user cancelled, cookie present)."""
    state = request.args.get("state") or ""
    if not request.args.get("code") or state.startswith(_OAUTH_RETRY_PREFIX):
        return None
    if app.config["SESSION_COOKIE_NAME"] in request.cookies:
        return None
    app.logger.warning("OAUTH-RETRY provider=%s: callback had no session cookie, restarting once", provider)
    return url_for(login_endpoint, provider=provider, retry=1)


def _oauth_start(provider, callback_endpoint, scope=None, retry=False, login_hint=None):
    """Redirect the user to the provider's consent screen, returning to
    `callback_endpoint`. Returns a Flask response (redirect or error).

    `scope` overrides the registered scope for this flow only (the clinician
    flow requests "openid email"; the client flow keeps the default "openid").
    `retry` marks the single automatic re-try after a lost cookie: it skips the
    account picker (the user just chose) and tags the state so it never loops.
    `login_hint` (an email) lets Google pre-select that account on the re-try."""
    if provider not in _OAUTH_PROVIDERS:
        return _redirect_invalid_session()
    client = oauth.create_client(provider)
    redirect_uri = url_for(callback_endpoint, provider=provider, _external=True, _scheme="https")
    kwargs = {"scope": scope} if scope else {}
    if retry:
        kwargs["state"] = _OAUTH_RETRY_PREFIX + secrets.token_urlsafe(32)
        if provider == "google" and login_hint:
            kwargs["login_hint"] = login_hint
    elif provider == "google":
        # Without this Google silently re-approves the account that is still signed
        # in on the phone, so right after Logout it looks as if nobody logged out.
        kwargs["prompt"] = "select_account"
    # The saved sign-in state rides in the session cookie while the user is on the
    # provider's page. Without an expiry it is a session-only cookie, which Android
    # Chrome can drop during a slow provider step (callback then has no cookie).
    session.permanent = True
    app.logger.info("OAUTH-START provider=%s callback=%s cookie_sent=%s",
                    provider, callback_endpoint,
                    app.config["SESSION_COOKIE_NAME"] in request.cookies)
    return client.authorize_redirect(redirect_uri, **kwargs)


def _oauth_userinfo(provider):
    """Complete the OAuth exchange and return the provider's userinfo dict, or
    None on failure (the caller decides where to redirect). Never raises."""
    client = oauth.create_client(provider)
    # Microsoft multi-tenant returns a tenant-substituted issuer that fails
    # Authlib's default issuer check — validate it the way Microsoft documents.
    kwargs = {}
    if provider == "microsoft":
        kwargs["claims_options"] = {"iss": {"essential": True, "validate": _validate_ms_issuer}}
    try:
        token = client.authorize_access_token(**kwargs)
    except Exception as exc:
        app.logger.error("OAuth callback failed (%s): %s: %s", provider, type(exc).__name__, exc)
        # Why was the saved state missing? Say whether the browser sent a session
        # cookie at all and how many saved states it held. Names and counts only —
        # never the state values themselves.
        saved = [k for k in session.keys() if str(k).startswith("_state_")]
        app.logger.error(
            "OAUTH-DIAG provider=%s cookie_sent=%s session_keys=%d saved_states=%d "
            "state_in_session=%s any_cookie=%s sec_fetch=%s/%s/%s referer_host=%s ua=%s",
            provider, app.config["SESSION_COOKIE_NAME"] in request.cookies,
            len(session), len(saved),
            any(k.endswith(request.args.get("state", "\0")) for k in saved),
            bool(request.headers.get("Cookie")),
            request.headers.get("Sec-Fetch-Site"), request.headers.get("Sec-Fetch-Mode"),
            request.headers.get("Sec-Fetch-Dest"),
            urlparse(request.headers.get("Referer") or "").netloc,
            (request.headers.get("User-Agent") or "")[:80])
        return None
    return token.get("userinfo") or {}


def _oauth_subject(provider):
    """Complete the OAuth exchange and return the provider's stable subject id,
    or None on failure. Never raises."""
    info = _oauth_userinfo(provider)
    return info.get("sub") if info else None


def _safe_next(target):
    """Return `target` only if it's a safe same-site relative path, else None.
    Guards the post-login redirect against open-redirect abuse."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return None


# ---------------------------------------------------------------------------
# Entitlements. Two switches, both of which must say yes:
#   PLAN — free or paid. "Have they paid."
#   ROLE — psychotherapist / hypnotherapist / caregiver. "Is this part of their
#          product at all." A coach can pay for everything their plan offers and
#          still never get ICD codes, because coding is clinical work.
# While BILLING_ENABLED is OFF, every account counts as paid.
# ---------------------------------------------------------------------------

def _is_paid(clinician) -> bool:
    """Whether this account is currently paying (or is treated as paying)."""
    if not config.BILLING_ENABLED:
        return True                        # billing disabled -> full access
    if clinician is None:
        return False
    # Signed in through a hospital's EHR (Epic / Oracle Health): the full product by
    # default. Their identity was already verified by the EHR, so no plan check.
    if (getattr(clinician, "provider", "") or "") in ("epic", "oracle"):
        return True
    # Comp access granted from the admin console outranks Stripe: these are
    # accounts we have decided get full access without paying. Best-effort — a
    # lookup problem must fall through to the normal subscription check, never
    # hand out access and never break the session.
    try:
        if admin_access.has_comp_access(CompAccess, getattr(clinician, "email", "") or ""):
            return True
    except Exception:
        app.logger.warning("comp access lookup failed for clinician %s",
                           getattr(clinician, "id", "?"))
    if (clinician.subscription_status or "").lower() not in ("active", "trialing"):
        return False
    # Anything other than "paid" is a retired Pro/Premium value from before the
    # role pricing. Those tiers no longer exist, so they grant nothing.
    return (clinician.plan or "") == billing.PAID


def _effective_plan(clinician):
    """The account's current plan name: "paid" or "free"."""
    return billing.PAID if _is_paid(clinician) else billing.FREE


def _capability(clinician, capability) -> bool:
    """Whether this account can reach `capability` right now — role and plan."""
    return roles.allows(roles.role_of(clinician), capability, paid=_is_paid(clinician))


def _has_ai_analysis(clinician):
    return _capability(clinician, roles.AI)


def _has_recording(clinician):
    return _capability(clinician, roles.RECORDING)


def _has_icd_codes(clinician):
    """ICD reference cards and billing-code support — paid psychotherapists only."""
    return _capability(clinician, roles.ICD)


def _hours_metered(clinician) -> bool:
    """Whether this account's recording time is counted against an allowance.

    Caregivers buy hours (40 a month, plus top-ups). The clinical roles buy a
    flat plan with no hour limit, so nothing is metered for them.
    """
    return roles.role_of(clinician) == roles.CAREGIVER


def _recording_minutes_left(clinician) -> int:
    """Recording time left for a metered account. Never raises — a counting
    problem must not block a session, so it reports the full allowance."""
    if clinician is None or not _hours_metered(clinician):
        return hours.MONTHLY_MINUTES
    try:
        hours.ensure_monthly_grant(db, HoursGrant, clinician.id)
        return hours.remaining_minutes(HoursGrant, clinician.id)
    except Exception:
        app.logger.warning("hours lookup failed for %s", getattr(clinician, "id", "?"))
        return hours.MONTHLY_MINUTES


def _has_recording_time(clinician) -> bool:
    """Whether they may START a recording right now. Separate from _has_recording:
    one asks "is this in their plan", this asks "have they any time left"."""
    return not _hours_metered(clinician) or _recording_minutes_left(clinician) > 0


def _needs_record_authorisation(session_id: str) -> bool:
    """Whether this role must attest they may record the person, and has not yet.

    Only caregivers: the person being recorded — a baby, a patient — often cannot
    consent for themselves, so the caregiver confirms they hold the authority. The
    other roles use the all-party consent flow instead, where the participants
    speak for themselves.
    """
    clin = _session_clinician(session_id)
    if roles.role_of(clin) != roles.CAREGIVER:
        return False
    return RecordAuthorisation.query.filter_by(session_id=session_id).first() is None


def _licence_gate_applies(session_id: str) -> bool:
    """Whether this session's clinician must certify they may practise in the
    client's state. Clinical work only — a coach or a caregiver holds no such
    licence, so asking would be meaningless and the gate would never clear."""
    return roles.needs_licence_check(roles.role_of(_session_clinician(session_id)))


def _session_clinician(session_id):
    """The Clinician who owns a session (its therapist), or None."""
    ts = db.session.get(TherapySession, session_id)
    if ts and ts.therapist_id:
        return db.session.get(Clinician, ts.therapist_id)
    return None


# Billing routes (pricing page, Checkout, portal, Stripe webhook) live in
# routes_billing.py (registered at the bottom of this module). The entitlement
# helpers above (_effective_plan, _has_ai_analysis, _has_recording,
# _session_clinician) stay here — they are used app-wide, not just by billing.


# ---------------------------------------------------------------------------
# Client OAuth routes — optional login so a client can find their past sessions
# across devices. Separate from the clinician routes so a client sign-in can
# never create a Clinician account; both share the _oauth_* helpers above.
# ---------------------------------------------------------------------------

# Clinician & client OAuth login routes live in routes_oauth.py (registered at
# the bottom of this module). The shared plumbing above stays here.


def _embed_layout():
    """(embed_bool, layout_template) for pages that can render inside a live-
    session modal iframe (?embed=1) — stripped of nav/footer via base_embed,
    the same pattern the Progress modal uses."""
    embed = request.args.get("embed") == "1"
    return embed, ("base_embed.html" if embed else "base.html")


@app.route("/me/sessions")
def my_sessions():
    """A logged-in client's list of therapist-led sessions they took part in."""
    account_id = _current_client_account_id()
    if not account_id:
        return redirect(url_for("client_login"))
    # Sessions the client took part in: recorded at join time (covers silent
    # attendees) unioned with any session they sent a message in (defensive —
    # covers rows that predate join tracking).
    session_ids = {
        row[0] for row in
        db.session.query(SessionParticipant.session_id).filter_by(user_id=account_id).all()
    } | {
        row[0] for row in
        db.session.query(ChatMessage.session_id).filter_by(user_id=account_id).distinct().all()
    }
    # Drop sessions this client hid from their own view (the clinician still keeps them).
    session_ids -= {
        row[0] for row in
        db.session.query(SessionHidden.session_id).filter_by(user_id=account_id).all()
    }
    sessions = []
    if session_ids:
        sessions = (
            TherapySession.query
            .filter(TherapySession.id.in_(session_ids))
            .order_by(TherapySession.created_at.desc())
            .all()
        )
    _embed, _layout = _embed_layout()
    return render_template("my_sessions.html", my_sessions=sessions,
                           embed=_embed, layout=_layout)


@app.route("/therapist")
def therapist_start():
    """Landing page for a logged-in clinician to start / resume therapist-led sessions."""
    clinician_id = _current_clinician_id()
    if not clinician_id:
        return redirect(url_for("login"))
    my_sessions = (
        TherapySession.query
        .filter_by(therapist_id=clinician_id)
        .order_by(TherapySession.created_at.desc())
        .limit(20)
        .all()
    )
    _embed, _layout = _embed_layout()
    return render_template("therapist.html", my_sessions=my_sessions,
                           embed=_embed, layout=_layout)


@app.route("/therapist/start/<mode>", methods=["POST"])
def therapist_start_session(mode):
    """Create a new therapist-led session owned by the logged-in clinician."""
    clinician_id = _current_clinician_id()
    if not clinician_id:
        return redirect(url_for("login"))
    if mode not in ("solo", "couple", "group"):
        return _redirect_invalid_session()

    now = datetime.now(timezone.utc)
    new_sid = generate_session_id()
    # A caregiver session holds video only, no transcript or clinical record, so it
    # follows the 30-day promise on the privacy page. Every other role keeps the
    # clinical record retention (~6 years). A recording that outlives these 30 days
    # pushes the date out (see _finalize_stopped_recording).
    _clin = db.session.get(Clinician, clinician_id)
    _retention = (_CAREGIVER_RETENTION_DELTA
                  if roles.role_of(_clin) == roles.CAREGIVER
                  else _CLINICAL_RETENTION_DELTA)
    db.session.add(TherapySession(
        id=new_sid, mode=mode, created_by=clinician_id,
        created_at=now,
        retention_expires_at=now + _retention,
        therapist_id=clinician_id,
    ))
    db.session.commit()
    log_event("session_created", session_id=new_sid, user_id=clinician_id,
              mode=mode, therapist_led=True)
    return redirect(url_for(f"therapy_{mode}", session_id=new_sid))


@app.route("/choose-role", methods=["GET"])
def choose_role():
    """One-time role picker for a clinician who has not chosen yet."""
    cid = session.get("clinician_id")
    if not cid:
        return redirect(url_for("login"))
    clin = db.session.get(Clinician, cid)
    if clin is not None and roles.is_valid(getattr(clin, "role", None)):
        return redirect(url_for("therapist_start"))     # already chosen
    return render_template("choose_role.html", choices=roles.choices(),
                           next=_safe_next(request.args.get("next")))


@app.route("/choose-role", methods=["POST"])
def choose_role_post():
    """Save the chosen role. Set once here; changing it later is an admin action,
    because it moves what the app may claim and store about their work."""
    cid = session.get("clinician_id")
    if not cid:
        return redirect(url_for("login"))
    clin = db.session.get(Clinician, cid)
    if clin is None:
        return redirect(url_for("login"))
    if roles.is_valid(getattr(clin, "role", None)):
        return redirect(url_for("therapist_start"))     # already set — never overwrite
    chosen = (request.form.get("role") or "").strip()
    if not roles.is_valid(chosen):
        flash("Please choose how you will use FamilyCareCam.", "warning")
        return redirect(url_for("choose_role", next=request.form.get("next")))
    clin.role = chosen
    db.session.commit()
    log_event("role_chosen", user_id=cid, role=chosen)
    return redirect(_safe_next(request.form.get("next")) or url_for("therapist_start"))


@app.route("/privacy")
def privacy():
    return render_template("privacy.html", layout=_embed_layout()[1])


@app.route("/tos")
def tos():
    return render_template("tos.html", layout=_embed_layout()[1])


@app.route("/auth/<therapy_mode>", methods=["GET"])
def auth_get(therapy_mode):
    # This page only exists to take a client into a clinician-led session they are
    # joining. Without a pending join there is nothing self-directed to start here.
    if not (session.get("pending_solo_session")
            or session.get("pending_couple_session")
            or session.get("pending_group_session")):
        return redirect(url_for("session_join_get"))
    return render_template("auth.html", therapy_mode=therapy_mode)


@app.route("/auth/<therapy_mode>", methods=["POST"])
@limiter.limit("10 per hour")
def auth_post(therapy_mode):
    """Legacy form-based auth fallback. Only JOINS an existing clinician-led session
    (stashed by /session/join); it never creates a new self-directed session."""
    pending_couple = session.pop("pending_couple_session", None)
    pending_group  = session.pop("pending_group_session",  None)
    pending_solo   = session.pop("pending_solo_session",   None)
    if not (pending_solo or pending_couple or pending_group):
        return redirect(url_for("session_join_get"))

    user_id = str(uuid.uuid4())
    db.session.add(User(id=user_id, therapy_mode=therapy_mode))
    db.session.commit()
    session["user_id"] = user_id

    if pending_solo:
        return redirect(url_for("therapy_solo", session_id=pending_solo))
    elif pending_couple:
        return redirect(url_for("therapy_couple", session_id=pending_couple))
    else:
        return redirect(url_for("therapy_group", session_id=pending_group))


def _session_exists(session_id: str) -> bool:
    """True iff a TherapySession row with that id exists. Used as the entry
    gate for all /therapy/<mode>/<session_id> routes — without this check,
    the routes would accept any string and silently create orphan rows."""
    if not session_id:
        return False
    return db.session.get(TherapySession, session_id) is not None


def _redirect_invalid_session():
    """Redirect to the welcome/landing page with a flash explaining the
    session is unknown/expired."""
    flash("That session doesn't exist or has expired.", "warning")
    return redirect(url_for("welcome"))


def _render_session_room(session_id, mode):
    """Render the shared realtime room for any mode (solo / couple / group).

    The three legacy routes are thin wrappers over this. `ts.mode` is the
    authoritative mode — a URL pointing at the wrong one is redirected to the
    canonical room, so a couple session is always shown as a couple.
    """
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("auth_get", therapy_mode=mode))
    if not _session_exists(session_id):
        return _redirect_invalid_session()
    ts = db.session.get(TherapySession, session_id)

    # The stored mode wins over the URL — keeps every mode honestly labelled.
    if ts and ts.mode in MODE_CONFIG and ts.mode != mode:
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))

    # Solo is therapist-led only on this branch; a solo room without a therapist
    # is a stale/invalid record (the consumer 1:1 flow was removed).
    if mode == "solo" and not (ts and ts.therapist_id):
        return _redirect_invalid_session()

    # NOTE: per-mode client capacity is deliberately NOT enforced here. Presence at
    # HTTP-render time is stale — a just-departed client's socket lingers briefly on
    # polling transport — so an early bounce here wrongly ejected a RETURNING client
    # to /welcome. The SocketIO join is the single authority: it re-checks capacity
    # with live presence and, if genuinely full, emits `session_full`, which sends the
    # client to the acknowledgement modal (/welcome?session_full=1).

    # Consent gate — a CLIENT must agree to the transcription/recording disclosure
    # on a dedicated screen BEFORE the room renders, so no session content is ever
    # on screen before they consent. The therapist leads the session and is never
    # gated. Consent is remembered for this browser session per session id.
    is_therapist = bool(ts and ts.therapist_id and ts.therapist_id == user_id)
    if not is_therapist and session_id not in session.get("consented_sessions", []):
        return redirect(url_for("session_consent_get", session_id=session_id))

    # Licensure gate — a client may only enter once the clinician has CERTIFIED
    # they're authorised to see clients in the client's attested state. Enforced
    # here too (not just at consent) so a direct room URL can't bypass it. Only
    # applies to therapist-led sessions (no clinician → no licensure to verify).
    if not is_therapist and ts and ts.therapist_id and _licence_gate_applies(session_id) \
            and _state_decision(session_id, _client_declared_state(session_id)) != "certified":
        return redirect(url_for("session_state_gate", session_id=session_id))

    cfg = MODE_CONFIG.get(mode, MODE_CONFIG["solo"])
    # Only this page loads the background-blur pipeline (LiveKit track-processors /
    # MediaPipe), whose compiled glue uses JS eval. Signal the CSP hook to allow
    # 'unsafe-eval' for THIS response only; every other page stays strict/no-eval.
    g.csp_allow_eval = True
    return render_template(
        "session_live.html",
        user_id=user_id, session_id=session_id, mode=mode,
        mode_label=cfg["label"], mode_icon=cfg["icon"], mode_placeholder=cfg["placeholder"],
        is_therapist=is_therapist,
        is_therapist_led=bool(ts and ts.therapist_id),
        rtc_enabled=config.RTC_ENABLED,
        recording_enabled=config.RECORDING_ENABLED,
        # Caregiver mode is a monitor, not a conversation: live video and a record
        # button, nothing else. Driven off the ROLE's capabilities rather than a
        # role name, so the room follows the same table as every other gate.
        has_chat=roles.allows(roles.role_of(_session_clinician(session_id)),
                              roles.CHAT, paid=True),
        has_transcript=roles.allows(roles.role_of(_session_clinician(session_id)),
                                    roles.TRANSCRIPT, paid=True),
        # Brightening a dim picture. Keyed off the role by name, not a capability:
        # it is a viewing aid for whoever is watching, not a feature the plan sells,
        # so it does not belong in the capability table. Caregivers get it because
        # watching a dark nursery all night is what this role does.
        # A MONITOR room: you are watching someone, not sitting in a conversation
        # with them. That single fact decides three things — brightening is worth
        # offering, and the background chooser and "shrink my video" are not, because
        # the watcher is not the person on camera. Keyed off the role by name: these
        # are viewing arrangements, not features a plan sells, so they do not belong
        # in the capability table.
        is_monitor=(roles.role_of(_session_clinician(session_id)) == roles.CAREGIVER),
        # Offered to the watched person too, for their OWN preview: someone propping
        # a phone up in a dim room wants to check what the camera is catching.
        has_brighten=(roles.role_of(_session_clinician(session_id)) == roles.CAREGIVER),
        # The caregiver only WATCHES: no mic, no camera, nothing published, and the
        # viewing tools (full screen, brighten) are theirs alone. The people being
        # watched keep their own mic and camera.
        is_watch_only=(is_therapist
                       and roles.role_of(_session_clinician(session_id)) == roles.CAREGIVER),
        # The co-pilot IS a capability, so it follows the table like chat and
        # transcript. A monitor room has no words for it to read, so the panel could
        # only ever sit there empty.
        has_copilot=roles.allows(roles.role_of(_session_clinician(session_id)),
                                 roles.AI, paid=True),
        # Metered roles see how much recording time is left, in the room where
        # they are actually recording — not only on the billing page.
        hours_left=(hours.describe(_recording_minutes_left(_session_clinician(session_id)))
                    if is_therapist and _hours_metered(_session_clinician(session_id))
                    else None),
        needs_record_auth=(is_therapist and _needs_record_authorisation(session_id)),
        in_live_session=True,   # navbar/footer: open other links in a new tab (C),
                                # and Home/Sign out get a leave-confirm modal (A)
    )


@app.route("/therapy/solo/<session_id>", methods=["GET"])
def therapy_solo(session_id):
    return _render_session_room(session_id, "solo")


@app.route("/therapy/couple/<session_id>")
def therapy_couple(session_id):
    return _render_session_room(session_id, "couple")


@app.route("/therapy/group/<session_id>")
def therapy_group(session_id):
    return _render_session_room(session_id, "group")


# ---------------------------------------------------------------------------
# Licensure gate — telehealth licensure follows the CLIENT's physical location
# at session time, so a client is admitted only once the clinician has certified
# (once per U.S. state, this session) that they are authorised to see clients
# there. All of it rides plain HTTP: the consent form POST (client state), the
# presence heartbeat POST (surfaces pending states to the clinician), and a small
# certify POST — no sockets on the licensure path.
# ---------------------------------------------------------------------------

# 50 states + D.C. The app is U.S.-only; a client outside the U.S. cannot join.
US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming",
}

# ISO 3166-1 alpha-2 country codes (excluding the U.S., whose clients pick a
# state above). A client outside the U.S. selects their country; the clinician
# then accepts (or declines) authorisation to serve a client located there —
# the same per-session certification flow used for U.S. states.
COUNTRIES = {
    "AF": "Afghanistan", "AL": "Albania", "DZ": "Algeria", "AD": "Andorra",
    "AO": "Angola", "AG": "Antigua and Barbuda", "AR": "Argentina", "AM": "Armenia",
    "AU": "Australia", "AT": "Austria", "AZ": "Azerbaijan", "BS": "Bahamas",
    "BH": "Bahrain", "BD": "Bangladesh", "BB": "Barbados", "BY": "Belarus",
    "BE": "Belgium", "BZ": "Belize", "BJ": "Benin", "BT": "Bhutan", "BO": "Bolivia",
    "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BR": "Brazil", "BN": "Brunei",
    "BG": "Bulgaria", "BF": "Burkina Faso", "BI": "Burundi", "CV": "Cabo Verde",
    "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada", "CF": "Central African Republic",
    "TD": "Chad", "CL": "Chile", "CN": "China", "CO": "Colombia", "KM": "Comoros",
    "CG": "Congo (Republic)", "CD": "Congo (DRC)", "CR": "Costa Rica",
    "CI": "Cote d'Ivoire", "HR": "Croatia", "CU": "Cuba", "CY": "Cyprus",
    "CZ": "Czechia", "DK": "Denmark", "DJ": "Djibouti", "DM": "Dominica",
    "DO": "Dominican Republic", "EC": "Ecuador", "EG": "Egypt", "SV": "El Salvador",
    "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia", "SZ": "Eswatini",
    "ET": "Ethiopia", "FJ": "Fiji", "FI": "Finland", "FR": "France", "GA": "Gabon",
    "GM": "Gambia", "GE": "Georgia (country)", "DE": "Germany", "GH": "Ghana",
    "GR": "Greece", "GD": "Grenada", "GT": "Guatemala", "GN": "Guinea",
    "GW": "Guinea-Bissau", "GY": "Guyana", "HT": "Haiti", "HN": "Honduras",
    "HU": "Hungary", "IS": "Iceland", "IN": "India", "ID": "Indonesia", "IR": "Iran",
    "IQ": "Iraq", "IE": "Ireland", "IL": "Israel", "IT": "Italy", "JM": "Jamaica",
    "JP": "Japan", "JO": "Jordan", "KZ": "Kazakhstan", "KE": "Kenya", "KI": "Kiribati",
    "KW": "Kuwait", "KG": "Kyrgyzstan", "LA": "Laos", "LV": "Latvia", "LB": "Lebanon",
    "LS": "Lesotho", "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein",
    "LT": "Lithuania", "LU": "Luxembourg", "MG": "Madagascar", "MW": "Malawi",
    "MY": "Malaysia", "MV": "Maldives", "ML": "Mali", "MT": "Malta",
    "MH": "Marshall Islands", "MR": "Mauritania", "MU": "Mauritius", "MX": "Mexico",
    "FM": "Micronesia", "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia",
    "ME": "Montenegro", "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar",
    "NA": "Namibia", "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands",
    "NZ": "New Zealand", "NI": "Nicaragua", "NE": "Niger", "NG": "Nigeria",
    "KP": "North Korea", "MK": "North Macedonia", "NO": "Norway", "OM": "Oman",
    "PK": "Pakistan", "PW": "Palau", "PS": "Palestine", "PA": "Panama",
    "PG": "Papua New Guinea", "PY": "Paraguay", "PE": "Peru", "PH": "Philippines",
    "PL": "Poland", "PT": "Portugal", "QA": "Qatar", "RO": "Romania", "RU": "Russia",
    "RW": "Rwanda", "KN": "Saint Kitts and Nevis", "LC": "Saint Lucia",
    "VC": "Saint Vincent and the Grenadines", "WS": "Samoa", "SM": "San Marino",
    "ST": "Sao Tome and Principe", "SA": "Saudi Arabia", "SN": "Senegal",
    "RS": "Serbia", "SC": "Seychelles", "SL": "Sierra Leone", "SG": "Singapore",
    "SK": "Slovakia", "SI": "Slovenia", "SB": "Solomon Islands", "SO": "Somalia",
    "ZA": "South Africa", "KR": "South Korea", "SS": "South Sudan", "ES": "Spain",
    "LK": "Sri Lanka", "SD": "Sudan", "SR": "Suriname", "SE": "Sweden",
    "CH": "Switzerland", "SY": "Syria", "TW": "Taiwan", "TJ": "Tajikistan",
    "TZ": "Tanzania", "TH": "Thailand", "TL": "Timor-Leste", "TG": "Togo",
    "TO": "Tonga", "TT": "Trinidad and Tobago", "TN": "Tunisia", "TR": "Turkey",
    "TM": "Turkmenistan", "TV": "Tuvalu", "UG": "Uganda", "UA": "Ukraine",
    "AE": "United Arab Emirates", "GB": "United Kingdom", "UY": "Uruguay",
    "UZ": "Uzbekistan", "VU": "Vanuatu", "VA": "Vatican City", "VE": "Venezuela",
    "VN": "Vietnam", "YE": "Yemen", "ZM": "Zambia", "ZW": "Zimbabwe",
}

# ---------------------------------------------------------------------------
# Location = a U.S. state OR a country. Encoded as a code that never collides:
#   U.S. state -> "CA"   (bare 2-letter, backward-compatible)
#   country    -> "C:FR" (prefixed, so state "GA"/Georgia ≠ country "GA"/Gabon)
# ---------------------------------------------------------------------------

def _is_intl_loc(loc: str) -> bool:
    return bool(loc) and loc.startswith("C:")


def _loc_short(loc: str) -> str:
    """The bare 2-letter code (state or ISO country), without the C: prefix."""
    return loc[2:] if _is_intl_loc(loc) else (loc or "")


def _loc_name(loc: str) -> str:
    """Spelled-out place name for a location code."""
    if _is_intl_loc(loc):
        return COUNTRIES.get(_loc_short(loc), _loc_short(loc))
    return US_STATES.get(loc, loc)


def _loc_label(loc: str) -> str:
    """Human label combining the name and its 2-letter code, e.g. 'France (FR)'."""
    if not loc:
        return ""
    return f"{_loc_name(loc)} ({_loc_short(loc)})"


def _is_valid_loc(loc: str) -> bool:
    if _is_intl_loc(loc):
        return _loc_short(loc) in COUNTRIES
    return loc in US_STATES


def _state_decision(session_id: str, state: str):
    """The clinician's decision for a (session, state): 'certified', 'declined',
    or None if not yet decided this session."""
    if not state:
        return None
    row = SessionStateCert.query.filter_by(session_id=session_id, state=state).first()
    return row.decision if row else None


def _client_declared_state(session_id: str):
    """The U.S. state the current browser's client attested at the consent gate
    (stored in the signed session cookie, so it survives a server restart)."""
    return (session.get("session_states") or {}).get(session_id)


def _may_enter_room(session_id: str, user_id: str) -> bool:
    """Whether `user_id` is authorised to be in this live session *right now* —
    the SAME consent + licensure gates the HTTP room render enforces
    (_render_session_room). The clinician who leads the session is never gated.

    This is the single source of truth for realtime admission: the SocketIO
    'join' handler and the RTC token endpoints both defer to it, so a client
    turned away at the HTTP consent/licensure gate cannot slip into the live
    transcript, audio room, or transcription stream through a side channel.

    Consent and the client's attested state live in the signed session cookie,
    which is present on both the socket handshake and the RTC token POST (both
    originate from the already-gated room page)."""
    if not user_id:
        return False
    ts = db.session.get(TherapySession, session_id)
    if not ts:
        return False
    # The clinician leading the session is never consent/licensure gated.
    if ts.therapist_id and ts.therapist_id == user_id:
        return True
    # A client must have cleared the consent gate this browser-session…
    if session_id not in (session.get("consented_sessions") or []):
        return False
    # …and, for a clinician-led session whose practitioner holds a licence, be
    # licensure-certified for their state. Coaches and caregivers hold no such
    # licence, so the gate does not apply and would never clear.
    if ts.therapist_id and _licence_gate_applies(session_id) \
            and _state_decision(session_id, _client_declared_state(session_id)) != "certified":
        return False
    return True


def _register_pending_state(session_id: str, user_id: str, state: str) -> None:
    """Remember that this client is waiting on a licensure decision for `state`,
    so the clinician's heartbeat can surface it. Self-heals across restarts: the
    client's polling re-registers them."""
    session_pending_state.setdefault(session_id, {})[user_id] = state


def _resolve_pending_state(session_id: str, state: str) -> None:
    """Clear clients waiting on `state` once the clinician has decided it."""
    waiting = session_pending_state.get(session_id, {})
    for uid in [u for u, s in list(waiting.items()) if s == state]:
        waiting.pop(uid, None)


def _pending_states(session_id: str) -> list:
    """Distinct locations (U.S. state or country) of clients waiting on a
    licensure decision (excludes any already certified/declined). Shown to the
    clinician; `code` is the location code they certify, `name` the label."""
    waiting = session_pending_state.get(session_id, {})
    counts: dict = {}
    for _uid, st in waiting.items():
        if _state_decision(session_id, st) is None:
            counts[st] = counts.get(st, 0) + 1
    return [{"code": c, "name": _loc_label(c), "intl": _is_intl_loc(c), "count": n}
            for c, n in counts.items()]


def _record_consent(session_id, user_id):
    """Record a CLIENT's agreement to the transcription/recording disclosure.

    The therapist leads the session and is never gated, so an acknowledgement
    attributed to them is ignored. The consent is recorded into the session
    transcript (stored, not echoed into live chat), surfaced as an informational
    line in the therapist's Co-Pilot (live + persisted to the card history), and
    written to the audit log. Never raises into the caller.
    """
    try:
        if not session_id or not user_id:
            return
        ts = db.session.get(TherapySession, session_id)
        if ts and ts.therapist_id and ts.therapist_id == user_id:
            return  # the therapist leads the session; never consent-gated

        now = datetime.now(timezone.utc)
        display_name = session_display_names.get(session_id, {}).get(user_id)

        # 1) Record it in the transcript (attributed to the client; stored only).
        db.session.add(ChatMessage(
            session_id=session_id, user_id=user_id, timestamp=now,
            display_name=display_name,
            text="[Consent] Agreed to live AI transcription & recording disclosure.",
        ))
        db.session.commit()

        # 2) Informational line in the therapist's Co-Pilot (live + history).
        who  = display_name or "A participant"
        card = {"type": "observation",
                "text": f"{who} agreed to the recording & transcription consent."}
        socketio.emit("suggestion_cards", {"cards": [card]}, to=_therapist_room(session_id))
        _persist_cards(session_id, [card], trigger_user_id=user_id)

        # 3) Audit trail (HIPAA — consent is part of the record).
        log_event("consent_acknowledged", session_id=session_id, user_id=user_id)
    except Exception as e:
        app.logger.error("record_consent error: %s", type(e).__name__)
        db.session.rollback()


@app.route("/session/<session_id>/consent", methods=["GET"])
def session_consent_get(session_id):
    """Consent gate — shown to a CLIENT before the session room loads, so no
    session content is ever on screen before they agree. The therapist and an
    already-consented client (this browser session) are sent straight in."""
    ts = db.session.get(TherapySession, session_id)
    if not ts:
        return _redirect_invalid_session()
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("auth_get", therapy_mode=ts.mode))
    is_therapist = bool(ts.therapist_id and ts.therapist_id == user_id)
    if is_therapist or session_id in session.get("consented_sessions", []):
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))
    # Sorted (by name) lists for the location selectors: U.S. states, plus
    # countries for a client outside the U.S.
    states = sorted(US_STATES.items(), key=lambda kv: kv[1])
    countries = sorted(COUNTRIES.items(), key=lambda kv: kv[1])
    return render_template("consent_gate.html", session_id=session_id, mode=ts.mode,
                           states=states, countries=countries,
                           # Hide the location question for practitioners who hold no
                           # state licence. The fields are `required`, so leaving them
                           # on screen while ignoring them would trap the client.
                           licence_required=_licence_gate_applies(session_id))


@app.route("/session/<session_id>/consent", methods=["POST"])
def session_consent_post(session_id):
    """Client agrees to the disclosure AND attests their physical U.S. state.

    Records consent (transcript + Co-Pilot + audit) and the location attestation,
    then applies the licensure gate: admit if the clinician has certified that
    state, turn away if declined or outside the U.S., otherwise hold on the
    state-gate waiting page until the clinician decides.
    """
    ts = db.session.get(TherapySession, session_id)
    if not ts:
        return _redirect_invalid_session()
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("auth_get", therapy_mode=ts.mode))
    is_therapist = bool(ts.therapist_id and ts.therapist_id == user_id)
    if is_therapist:
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))

    # Location is only asked for when the practitioner holds a licence tied to
    # where the client is. A coach or caregiver has none, so the question is not
    # shown and consent alone admits them.
    licence_applies = _licence_gate_applies(session_id)
    if not licence_applies:
        _record_consent(session_id, user_id)
        consented = session.get("consented_sessions", [])
        if session_id not in consented:
            consented.append(session_id)
            session["consented_sessions"] = consented
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))

    # Resolve the client's location: a U.S. state, or (if they picked "outside
    # the U.S.") a country. No hard block — an international client goes through
    # the same clinician-certification flow.
    state   = (request.form.get("state") or "").strip().upper()
    country = (request.form.get("country") or "").strip().upper()
    if state == "INTL":
        loc = ("C:" + country) if country in COUNTRIES else ""
    else:
        loc = state if state in US_STATES else ""
    if not _is_valid_loc(loc):
        # No valid location chosen — send them back to pick one (fields are
        # required, so this is a fallback, not the outside-U.S. path).
        flash("Please select your location to continue.", "warning")
        return redirect(url_for("session_consent_get", session_id=session_id))

    # Remember the attested location (signed cookie — survives a restart) + audit.
    states = session.get("session_states", {})
    states[session_id] = loc
    session["session_states"] = states
    log_event("client_location_attested", session_id=session_id, user_id=user_id,
              location=loc, place=_loc_label(loc))

    # Home-or-not is a separate fact from the state above (billing Place-of-
    # Service, not licensure) — persisted, not cookie-only, since the EHR note
    # this feeds is written well after the session. Defaults to "home": the
    # common case, and a missing/malformed value should not read as "not home".
    at_home = (request.form.get("at_home") or "1") != "0"
    db.session.add(SessionLocation(session_id=session_id, user_id=user_id,
                                   at_home=at_home))
    db.session.commit()

    _record_consent(session_id, user_id)
    consented = session.get("consented_sessions", [])
    if session_id not in consented:
        consented.append(session_id)
        session["consented_sessions"] = consented

    # Licensure applies only to therapist-led sessions (no clinician → no one to
    # certify). The attestation above still ran regardless.
    if not ts.therapist_id:
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))

    decision = _state_decision(session_id, loc)
    if decision == "certified":
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))
    if decision == "declined":
        return render_template("state_blocked.html", reason="declined",
                               place=_loc_label(loc), intl=_is_intl_loc(loc), mode=ts.mode), 403
    # Not yet decided — hold on the waiting page; the clinician sees it next heartbeat.
    _register_pending_state(session_id, user_id, loc)
    return redirect(url_for("session_state_gate", session_id=session_id))


@app.route("/session/<session_id>/state-gate", methods=["GET"])
def session_state_gate(session_id):
    """Waiting page for a consented client whose state the clinician hasn't yet
    certified. Auto-refreshes (meta refresh — no sockets): once certified it
    redirects into the room; if declined it shows the turn-away page."""
    ts = db.session.get(TherapySession, session_id)
    if not ts:
        return _redirect_invalid_session()
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("auth_get", therapy_mode=ts.mode))
    if not ts.therapist_id or (ts.therapist_id and ts.therapist_id == user_id):
        # no clinician to certify, or this is the clinician → straight to the room
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))

    loc = _client_declared_state(session_id)
    if not loc:                         # never attested a location → back to consent
        return redirect(url_for("session_consent_get", session_id=session_id))

    decision = _state_decision(session_id, loc)
    if decision == "certified":
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))
    if decision == "declined":
        return render_template("state_blocked.html", reason="declined",
                               place=_loc_label(loc), intl=_is_intl_loc(loc), mode=ts.mode), 403
    # Still pending — keep this client registered so the heartbeat surfaces it.
    _register_pending_state(session_id, user_id, loc)
    return render_template("state_waiting.html", session_id=session_id,
                           place=_loc_label(loc), intl=_is_intl_loc(loc), mode=ts.mode)


@app.route("/session/<session_id>/certify-state", methods=["POST"])
def certify_state(session_id):
    """Clinician certifies (or declines) authorisation for clients in a state.
    Therapist-only. Records the per-session attestation + audit log, then releases
    or turns away the clients waiting on that state."""
    ts = _is_session_therapist(session_id)
    if ts is None:
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or request.form
    loc = (data.get("state") or "").strip().upper()      # location code: "CA" or "C:FR"
    decision = (data.get("decision") or "").strip().lower()
    if not _is_valid_loc(loc) or decision not in ("certify", "decline"):
        return jsonify({"error": "bad_request"}), 400

    stored = "certified" if decision == "certify" else "declined"
    row = SessionStateCert.query.filter_by(session_id=session_id, state=loc).first()
    if row is None:
        row = SessionStateCert(session_id=session_id, state=loc)
        db.session.add(row)
    row.decision = stored
    row.therapist_id = ts.therapist_id
    row.attested_at = datetime.now(timezone.utc)
    db.session.commit()

    log_event("state_" + stored, session_id=session_id, user_id=ts.therapist_id,
              location=loc, place=_loc_label(loc))
    _resolve_pending_state(session_id, loc)
    return jsonify({"ok": True, "location": loc, "place": _loc_label(loc), "decision": stored})


# ---------------------------------------------------------------------------
# Realtime conferencing (Phase 1) — short-lived tokens minted server-side so the
# LiveKit secret and AssemblyAI key never reach the browser. A caller must have a
# session identity and be pointing at a real session.
# ---------------------------------------------------------------------------

def _rtc_guard(session_id):
    """Return (user_id, error_response). error_response is None when allowed."""
    if not config.RTC_ENABLED:
        return None, (jsonify({"error": "rtc_disabled"}), 503)
    user_id = session.get("user_id")
    if not user_id:
        return None, (jsonify({"error": "no_identity"}), 403)
    if not _session_exists(session_id):
        return None, (jsonify({"error": "no_session"}), 404)
    # Only an admitted participant may mint a room/STT token — same consent +
    # licensure gate as the room itself, so knowing a session_id is not enough.
    if not _may_enter_room(session_id, user_id):
        return None, (jsonify({"error": "not_admitted"}), 403)
    return user_id, None


def _livekit_identity(session_id, user_id, device_id):
    """The identity a person joins the video room under.

    LiveKit allows one connection per identity, so a second device with the same
    identity kicks the first. The clinician leading the session (therapist,
    caregiver, other provider) gets a per-device identity so each device is its
    own tile. Anyone else keeps the plain user_id: a second device from a
    patient still replaces the first."""
    ts = db.session.get(TherapySession, session_id)
    if ts and ts.therapist_id and ts.therapist_id == user_id:
        dev = re.sub(r"[^A-Za-z0-9]", "", str(device_id or ""))[:16]
        if dev:
            return f"{user_id}~{dev}"
    return user_id


def _livekit_media_rights(session_id, user_id):
    """(can_publish, can_subscribe) for this person in this session's video room.

    A caregiver session is a one-way monitor: the people being watched are seen and
    heard by the caregiver and by nobody else, and the caregiver is neither seen
    nor heard. Enforced HERE, in the token, because a page can hide a video tile
    but only the video service can refuse to deliver it:
      * the caregiver watches everyone and publishes nothing;
      * everyone else publishes their own audio/video and receives nobody's.
    Every other role keeps full two-way media."""
    ts = db.session.get(TherapySession, session_id)
    if roles.role_of(_session_clinician(session_id)) != roles.CAREGIVER:
        return True, True
    if ts and ts.therapist_id and ts.therapist_id == user_id:
        return False, True
    return True, False


@app.route("/rtc/livekit-token", methods=["POST"])
@limiter.limit("30 per minute")
def rtc_livekit_token():
    """Mint a LiveKit join token for the caller to join the session's audio room."""
    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id", "")
    user_id, err = _rtc_guard(session_id)
    if err:
        return err
    from livekit.api import AccessToken, VideoGrants
    display = session_display_names.get(session_id, {}).get(user_id) or "Participant"
    identity = _livekit_identity(session_id, user_id, body.get("device_id"))
    can_publish, can_subscribe = _livekit_media_rights(session_id, user_id)
    token = (
        AccessToken(config.LIVEKIT_API_KEY, config.LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_name(display)
        .with_grants(VideoGrants(
            room_join=True, room=session_id,
            can_publish=can_publish, can_subscribe=can_subscribe,
        ))
        .to_jwt()
    )
    return jsonify({"token": token, "url": config.LIVEKIT_URL})


@app.route("/rtc/stt-token", methods=["POST"])
@limiter.limit("30 per minute")
def rtc_stt_token():
    """Mint a short-lived AssemblyAI streaming token for in-browser transcription."""
    session_id = (request.get_json(silent=True) or {}).get("session_id", "")
    user_id, err = _rtc_guard(session_id)
    if err:
        return err
    import requests
    try:
        resp = requests.get(
            "https://streaming.assemblyai.com/v3/token",
            headers={"Authorization": config.ASSEMBLYAI_API_KEY},
            params={"expires_in_seconds": 600},
            timeout=10,
        )
        resp.raise_for_status()
        return jsonify({"token": resp.json().get("token")})
    except Exception as exc:
        app.logger.error("AssemblyAI token error: %s", type(exc).__name__)
        return jsonify({"error": "stt_token_failed"}), 502


@app.route("/api/display-name", methods=["POST"])
def api_set_display_name():
    """AJAX endpoint used by solo mode to set or rename a display name.

    Couple/group modes use the set_display_name / rename socket events instead.
    Request JSON: {session_id, display_name}
    Response JSON: {display_name} on success, {error} on conflict/validation error.
    """
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Not authenticated"}), 401

    data = request.get_json(silent=True) or {}
    session_id = data.get("session_id", "").strip()
    name = data.get("display_name", "").strip()

    if not name:
        return jsonify({"error": "Display name cannot be empty."}), 400
    if len(name) > 40:
        return jsonify({"error": "Display name must be 40 characters or fewer."}), 400

    if _is_name_taken(session_id, user_id, name):
        return jsonify({"error": f"'{name}' is already taken in this session. Please choose another."}), 409

    _claim_display_name(session_id, user_id, name)
    return jsonify({"display_name": name}), 200


@app.route("/api/translate-check", methods=["POST"])
@limiter.limit("120 per hour")
def api_translate_check():
    """Detect language; if non-English, translate to English.

    Returns:
      {"is_english": true} — text is English; client sends as-is
      {"is_english": false, "translation": "<English>"} — show user the
        translation and have them confirm before the message proceeds

    On any error: returns is_english=true so the user is never blocked.
    Crisis-signal preservation matters: uses Sonnet 4.6 with a prompt that
    explicitly preserves emotional intensity and clinical idioms (e.g.,
    "I want to disappear" must keep its suicidal-ideation connotation in the
    English output, not flatten to "I want to leave").
    """
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "Not authenticated"}), 401

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Empty text"}), 400
    if len(text) > config.MAX_MESSAGE_LENGTH:
        return jsonify({"error": "Text too long"}), 413

    try:
        from ai_therapist import _get_claude_client, claude_create, claude_text
        client = _get_claude_client()
        result = claude_create(
            client,
            model=config.CLAUDE_MODEL_SMART,
            max_tokens=600,
            messages=[{
                "role": "user",
                "content": (
                    "Detect the language of the message below.\n"
                    "If it is in English, reply with EXACTLY the two letters: EN\n"
                    "Otherwise, reply with ONLY the English translation. "
                    "Preserve emotional intensity and any culturally specific idioms "
                    "in their clinical sense (for example, '消えたい' or "
                    "'me quiero morir' must convey suicidal ideation, not be flattened "
                    "to 'I want to leave'). Do not add explanations, prefixes, or quotes.\n\n"
                    "Message:\n" + text
                )
            }]
        )
        reply = claude_text(result)
        if not reply:
            raise ValueError("empty reply from the model")   # fail open, as before
        if reply.upper() == "EN":
            return jsonify({"is_english": True}), 200
        return jsonify({"is_english": False, "translation": reply}), 200
    except Exception as exc:
        app.logger.error("translate-check failed for user %s: %s", user_id, exc)
        # Fail open — never block the user from sending due to a translate error.
        return jsonify({"is_english": True, "fallback": True}), 200


# ---------------------------------------------------------------------------
# Feedback form — email-only delivery, no DB storage, no audit log entry,
# no IP / user_id / PII captured. Per FEEDBACK_FORM_PLAN.md.
# ---------------------------------------------------------------------------

_FEEDBACK_TEXT_MAX = 1000
_FEEDBACK_PLATFORMS = {"web", "android_twa", "ios_pwa", "mobile_browser"}
_FEEDBACK_MODES = {"solo", "couple", "group", None}
_FEEDBACK_PAY = {"yes", "maybe", "no", None}
_FEEDBACK_RATINGS = {1, 2, 3, 4, 5, None}
_FEEDBACK_OS = {"windows", "macos", "linux", "android", "ios", "unknown", None}

# In-memory cooldown keyed by Flask session cookie (NOT IP).
# Resets on process restart — acceptable for an anti-spam guard.
_feedback_last_submit: dict = {}   # session_key -> last unix epoch
_feedback_daily_count: dict = {}   # (session_key, utc_date_iso) -> count

_FEEDBACK_COOLDOWN_SECONDS = 60
_FEEDBACK_DAILY_MAX = 10


def _feedback_session_key() -> str:
    """Stable per-session key used for rate limiting. Creates a server-side
    token in the Flask session if one is missing — no IP, no user_id."""
    key = session.get("_fb_key")
    if not key:
        key = secrets.token_urlsafe(16)
        session["_fb_key"] = key
    return key


def _send_feedback_email(subject: str, plain_body: str, html_body: str) -> None:
    """Send feedback via Gmail SMTP as multipart/alternative (text + HTML).
    Raises on failure — caller maps to 503."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.FEEDBACK_FROM_EMAIL or config.FEEDBACK_SMTP_USER
    msg["To"] = ", ".join(config.FEEDBACK_TO_EMAILS)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(config.FEEDBACK_SMTP_HOST, config.FEEDBACK_SMTP_PORT, timeout=5) as smtp:
        smtp.starttls()
        smtp.login(config.FEEDBACK_SMTP_USER, config.FEEDBACK_SMTP_PASSWORD)
        smtp.send_message(msg)


def _send_email(to_emails, subject: str, plain_body: str, html_body: str) -> None:
    """Send a multipart/alternative email to an arbitrary recipient list via the
    same Gmail SMTP path. Raises on failure (callers decide how to handle)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    # Display name so clinician-facing mail reads as the product, not personal mail
    # from whoever owns the SMTP account.
    msg["From"] = formataddr(
        ("FamilyCareCam", config.FEEDBACK_FROM_EMAIL or config.FEEDBACK_SMTP_USER))
    msg["To"] = ", ".join(to_emails)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(config.FEEDBACK_SMTP_HOST, config.FEEDBACK_SMTP_PORT, timeout=5) as smtp:
        smtp.starttls()
        smtp.login(config.FEEDBACK_SMTP_USER, config.FEEDBACK_SMTP_PASSWORD)
        smtp.send_message(msg)


# ---------------------------------------------------------------------------
# Annual ICD code-refresh reminder — emailed from the app every March 1.
# WHO ships ~annual ICD-11 releases; this nudges a refresh of the therapist
# co-pilot's ICD grounding (clinical_data/icd_corpus.json) and carries the full
# runbook so the steps don't have to be remembered. Reuses the feedback SMTP
# path and admin inbox (config.FEEDBACK_TO_EMAILS).
# ---------------------------------------------------------------------------

def _icd_refresh_reminder_content():
    """Return (subject, plain_body, html_body) for the annual ICD-refresh email."""
    subject = "FamilyCareCam — Annual ICD code refresh due (co-pilot grounding)"

    steps = [
        ("Why", "WHO publishes ICD-11 on a roughly annual release cycle. Refresh the therapist "
                "co-pilot's ICD grounding so the ICD-11 deep links point at the current release."),
        ("1. Credentials", "The WHO ICD-API is free (registration only). Client credentials are "
                "WHO_ICD_ClientId / WHO_ICD_ClientSecret, stored in the local .env (gitignored) AND "
                "in Google Secret Manager. Make sure .env has them before running the script."),
        ("2. Harvest (dry run)", "Run: python scripts/harvest_icd11_entities.py — this authenticates "
                "to the ICD-API, prints the latest MMS release, and resolves each ICD-11 code in "
                "clinical_data/icd_corpus.json to its WHO Foundation entity id + deep-link URL."),
        ("3. Apply", "Re-run with --write: python scripts/harvest_icd11_entities.py --write — this "
                "writes the refreshed icd11_url deep links back into clinical_data/icd_corpus.json."),
        ("4. Verify", "Spot-check a few resolved entity titles match the corpus labels, then run: "
                "pytest tests/test_clinical_reference.py tests/test_copilot.py"),
        ("5. Commit", "Commit & push the updated clinical_data/icd_corpus.json (never commit .env)."),
        ("ICD-10 note", "ICD-10 links are search-by-code and need no refresh — they don't break on a "
                "new release. The ICD-11 deep links are the thing this reminder is about."),
    ]

    plain = (
        "Annual ICD code refresh for the therapist co-pilot.\n\n"
        + "\n\n".join(f"{label}:\n  {text}" for label, text in steps)
        + "\n\nSee project memory: project_who_icd_api.\n"
    )

    from html import escape as h
    rows = "".join(
        f'<h3 style="color:#388E3C;font-size:15px;margin:18px 0 4px;">{h(label)}</h3>'
        f'<div style="line-height:1.5;color:#212121;">{h(text)}</div>'
        for label, text in steps
    )
    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;">'
        '<h2 style="color:#2e7d32;">Annual ICD code refresh due</h2>'
        '<p style="color:#555;">A yearly nudge to refresh the therapist co-pilot\'s ICD grounding.</p>'
        f"{rows}"
        '<p style="color:#888;font-size:12px;margin-top:20px;">Sent automatically by TogetherMindsAI on March 1.</p>'
        "</div>"
    )
    return subject, plain, html_body


_ICD_REMINDER_KEY = "icd_refresh"
_ICD_REMINDER_START_YEAR = 2027


def _claim_notification(key: str, year: int) -> bool:
    """Atomically claim (key, year) in the notification ledger.

    Returns True iff this caller inserted the row — i.e. won the right to send.
    The unique (key, year) constraint makes this exactly-once across instances
    and restarts. Assumes an active app context.
    """
    from sqlalchemy.exc import IntegrityError
    try:
        db.session.add(NotificationLog(key=key, year=year))
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()          # someone else already claimed this year
        return False


def _release_notification(key: str, year: int) -> None:
    """Release a previously-claimed (key, year) so a later run can retry."""
    try:
        NotificationLog.query.filter_by(key=key, year=year).delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


def _deliver_icd_reminder(year: int) -> None:
    """Send the ICD-refresh reminder for `year` exactly once. Never raises.

    Claims the year first; on send failure the claim is released so a later
    startup/cron run retries rather than silently losing the year.
    """
    if year < _ICD_REMINDER_START_YEAR:
        return
    if not (config.FEEDBACK_SMTP_USER and config.FEEDBACK_SMTP_PASSWORD):
        app.logger.warning("ICD refresh reminder skipped — SMTP creds not configured.")
        return
    with app.app_context():
        if not _claim_notification(_ICD_REMINDER_KEY, year):
            return                     # already sent for this year
        try:
            subject, plain, html_body = _icd_refresh_reminder_content()
            _send_feedback_email(subject, plain, html_body)
            app.logger.info("ICD refresh reminder email sent for %d.", year)
        except Exception:
            # Don't log the body — it could echo SMTP server detail.
            _release_notification(_ICD_REMINDER_KEY, year)
            app.logger.warning("ICD refresh reminder email failed; claim released for retry.")


def _send_icd_refresh_reminder() -> None:
    """Cron target — fires March 1 (UTC). Delegates to the exactly-once delivery."""
    _deliver_icd_reminder(datetime.now(timezone.utc).year)


def _icd_reminder_catchup() -> None:
    """Startup catch-up: if we're on/after March 1 and this year's reminder has
    not gone out yet, send it now (late is better than never). The (key, year)
    claim guarantees it won't duplicate the cron send or another instance."""
    now = datetime.now(timezone.utc)
    if (now.month, now.day) >= (3, 1):
        _deliver_icd_reminder(now.year)


# Wire the annual ICD-refresh reminder now that its functions are defined. This
# runs during import AFTER the main startup block above, so `_scheduler` and
# `threading` (both module globals created there) already exist. Keeping these
# two references below the defs avoids the import-order NameError that would
# occur if they were registered up in the main startup block.
if not config.IS_TESTING:
    # Annual reminder, emailed to the admin inbox every March 1 (UTC).
    _scheduler.add_job(
        _send_icd_refresh_reminder, "cron",
        month=3, day=1, hour=9, timezone="UTC", id="icd_refresh_reminder",
    )
    # Catch-up if the app was scaled to zero / down on March 1 (exactly-once via ledger).
    threading.Thread(target=_icd_reminder_catchup, daemon=True).start()


@app.route("/feedback")
def feedback_page():
    """Standalone feedback form. Public — no login required."""
    return render_template("feedback.html")


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    """Receive feedback, send via email. Stateless — no DB, no audit, no IP."""
    payload = request.get_json(silent=True) or {}

    # --- Validation ---------------------------------------------------------
    rating = payload.get("rating")
    if rating is not None:
        # bool is a subclass of int — reject explicitly. Reject floats and
        # strings outright so the contract is "rating is int|null".
        if isinstance(rating, bool) or not isinstance(rating, int):
            return jsonify({"error": "Invalid rating"}), 400
    if rating not in _FEEDBACK_RATINGS:
        return jsonify({"error": "Invalid rating"}), 400

    would_pay = payload.get("would_pay")
    if would_pay == "":
        would_pay = None
    if would_pay is not None and not isinstance(would_pay, str):
        return jsonify({"error": "Invalid would_pay"}), 400
    if would_pay not in _FEEDBACK_PAY:
        return jsonify({"error": "Invalid would_pay"}), 400

    platform = payload.get("platform")
    if not isinstance(platform, str) or platform not in _FEEDBACK_PLATFORMS:
        return jsonify({"error": "Invalid platform"}), 400

    os_name = payload.get("os")
    if os_name == "":
        os_name = None
    if os_name is not None and not isinstance(os_name, str):
        return jsonify({"error": "Invalid os"}), 400
    if os_name not in _FEEDBACK_OS:
        return jsonify({"error": "Invalid os"}), 400

    mode = payload.get("mode")
    if mode == "":
        mode = None
    if mode is not None and not isinstance(mode, str):
        return jsonify({"error": "Invalid mode"}), 400
    if mode not in _FEEDBACK_MODES:
        return jsonify({"error": "Invalid mode"}), 400

    text_fields = ("what_worked", "what_to_improve", "desired_features", "other")
    cleaned = {}
    for f in text_fields:
        val = payload.get(f, "") or ""
        if not isinstance(val, str):
            return jsonify({"error": f"Invalid {f}"}), 400
        if len(val) > _FEEDBACK_TEXT_MAX:
            return jsonify({"error": f"{f} too long (max {_FEEDBACK_TEXT_MAX} chars)"}), 400
        cleaned[f] = val.strip()

    has_content = (
        rating is not None
        or would_pay is not None
        or any(cleaned[f] for f in text_fields)
    )
    if not has_content:
        return jsonify({"error": "Empty submission"}), 400

    # --- Rate limiting (cookie-based, no IP) --------------------------------
    key = _feedback_session_key()
    now = time.time()
    today_iso = datetime.now(timezone.utc).date().isoformat()

    last = _feedback_last_submit.get(key, 0)
    if now - last < _FEEDBACK_COOLDOWN_SECONDS:
        return jsonify({"error": "Please wait a moment before submitting again."}), 429

    daily_key = (key, today_iso)
    # Drop stale daily entries (different date)
    stale_keys = [k for k in _feedback_daily_count if k[0] == key and k[1] != today_iso]
    for k in stale_keys:
        _feedback_daily_count.pop(k, None)
    if _feedback_daily_count.get(daily_key, 0) >= _FEEDBACK_DAILY_MAX:
        return jsonify({"error": "Daily feedback limit reached."}), 429

    # --- Build & send -------------------------------------------------------
    subject, plain_body, html_body = feedback_email.format_feedback_email({
        "rating": rating,
        "would_pay": would_pay,
        "platform": platform,
        "os": os_name,
        "mode": mode,
        **cleaned,
    })

    if not (config.FEEDBACK_SMTP_USER and config.FEEDBACK_SMTP_PASSWORD):
        return jsonify({"error": "Feedback service not configured"}), 503

    try:
        _send_feedback_email(subject, plain_body, html_body)
    except Exception:
        # Intentionally do not log the exception body — it could echo SMTP
        # auth or the email content. A generic warning suffices.
        app.logger.warning("Feedback SMTP send failed")
        return jsonify({"error": "Could not send feedback right now. Please try again later."}), 503

    _feedback_last_submit[key] = now
    _feedback_daily_count[daily_key] = _feedback_daily_count.get(daily_key, 0) + 1
    return jsonify({"ok": True}), 200


@app.route("/progress/<user_id>/<therapy_mode>")
def progress(user_id, therapy_mode):
    # Access control: a user may only view their OWN progress page. Without this,
    # the page (which exposes the session ID + activity data + download links) was
    # an IDOR — any user_id in the URL would render it.
    if session.get("user_id") != user_id:
        abort(403)
    exercises = (
        Exercise.query
        .filter_by(user_id=user_id)
        .order_by(Exercise.timestamp.asc())
        .all()
    )

    week_counts = {}
    for ex in exercises:
        iso = ex.timestamp.isocalendar()
        week_label = f"{iso[0]}-W{iso[1]:02d}"
        week_counts[week_label] = week_counts.get(week_label, 0) + 1

    chart_data = [{"week": w, "count": c} for w, c in sorted(week_counts.items())]

    # Find the user's most recent session (the session_id of their latest
    # message). Used for the transcript download links — without this the
    # template would have to guess which session to download.
    latest_session_id = (
        db.session.query(ChatMessage.session_id)
        .filter_by(user_id=user_id)
        .order_by(ChatMessage.timestamp.desc())
        .limit(1)
        .scalar()
    )

    # embed=1 renders inside the live-session Progress modal (iframe): a stripped
    # layout with no navbar/crisis bar/footer, and the "Back to therapy" button
    # hidden (the modal has its own close). The IDOR check above still applies.
    embed = request.args.get("embed") == "1"

    return render_template(
        "progress.html",
        chart_data=chart_data,
        user_id=user_id,
        therapy_mode=therapy_mode,
        session_id=latest_session_id,
        # The clinician owns the clinical record, so "Hide my data" is a client-only
        # control — never shown to a logged-in clinician viewing their own progress.
        is_clinician=bool(session.get("clinician_id")),
        embed=embed,
        layout="base_embed.html" if embed else "base.html",
    )


# ---------------------------------------------------------------------------
# Routes — session resumption
# ---------------------------------------------------------------------------

def _join_template(**kwargs):
    """Render join_session.html with format hint context always populated."""
    return render_template(
        "join_session.html",
        rejoin_hint=rejoin_format_hint(),
        rejoin_placeholder=rejoin_placeholder(),
        **kwargs,
    )


@app.route("/session/join", methods=["GET"])
def session_join_get():
    return _join_template()


@app.route("/session/join", methods=["POST"])
def session_join_post():
    raw = request.form.get("session_id", "").strip()
    if not raw:
        return _join_template(error="Please enter a Session ID.")

    # Accept the Session ID, the "SessionID-FriendlyName" combined form, or the
    # (unique) friendly name on its own. Case-insensitive throughout.
    from sqlalchemy import func as sa_func
    from session_id import SESSION_ID_LENGTH
    ts = TherapySession.query.filter(
        sa_func.upper(TherapySession.id) == raw.upper()
    ).first()
    if not ts and len(raw) > SESSION_ID_LENGTH:
        # Pasted "SessionID-FriendlyName" → try the fixed-length ID prefix.
        ts = TherapySession.query.filter(
            sa_func.upper(TherapySession.id) == raw[:SESSION_ID_LENGTH].upper()
        ).first()
    if not ts:
        # Try the unique friendly name on its own (matched via its deterministic
        # HMAC key, since friendly_name itself is encrypted).
        ts = TherapySession.query.filter(
            TherapySession.friendly_name_key == friendly_name_key(raw)
        ).first()
    if not ts:
        return _join_template(error="Session not found. Check the ID or name and try again.")

    session_id = ts.id  # always use the real ID from DB

    if ts.mode == "solo":
        # Solo sessions are therapist-led only on this branch; a solo row without a
        # therapist_id is a stale/invalid record and is treated as not found.
        if not ts.therapist_id:
            return _join_template(error="Session not found. Check the ID and try again.")
        # Therapist-led 1:1 — the joiner is a CLIENT and must get their OWN identity
        # (never the therapist's). Mirror the couple/group join flow.
        user_id = session.get("user_id")
        if not user_id:
            session["pending_solo_session"] = session_id
            return redirect(url_for("auth_get", therapy_mode="solo"))
        return redirect(url_for("therapy_solo", session_id=session_id))

    user_id = session.get("user_id")
    if not user_id:
        # Stash the real session_id so auth_post can redirect back to the right room
        if ts.mode == "couple":
            session["pending_couple_session"] = session_id
        else:
            session["pending_group_session"] = session_id
        return redirect(url_for("auth_get", therapy_mode=ts.mode))

    if ts.mode == "couple":
        return redirect(url_for("therapy_couple", session_id=session_id))
    else:
        return redirect(url_for("therapy_group", session_id=session_id))




# ---------------------------------------------------------------------------
# Routes — GDPR data deletion
# ---------------------------------------------------------------------------

@app.route("/user/<user_id>", methods=["DELETE"])
def delete_user(user_id):
    """Handle a user's "delete my data" request.

    A therapist-led session is a CLINICAL RECORD the clinician must retain under
    medical-record law — neither participant may erase it. So for those sessions
    we HIDE them from the requesting user's own view (the clinician's copy is
    untouched). Genuinely non-clinical data (consumer sessions, exercises, the
    account row when there is no clinical footprint) is still permanently erased.
    """
    if session.get("user_id") != user_id:
        return jsonify({"error": "Forbidden"}), 403

    affected = {
        sid for (sid,) in db.session.query(ChatMessage.session_id)
        .filter_by(user_id=user_id).distinct()
    } | {
        sid for (sid,) in db.session.query(SessionParticipant.session_id)
        .filter_by(user_id=user_id).distinct()
    }

    hidden_clinical, erasable, owns_clinical = [], [], False
    for sid in affected:
        ts = db.session.get(TherapySession, sid)
        if ts and ts.therapist_id:                 # clinical record — must be retained
            if ts.therapist_id == user_id:
                owns_clinical = True                # the clinician: retain, untouched
            else:
                hidden_clinical.append(sid)         # a client: hide from their own view
        else:
            erasable.append(sid)                    # non-clinical — may be erased

    now = datetime.now(timezone.utc)
    for sid in hidden_clinical:
        if not db.session.query(SessionHidden.id).filter_by(session_id=sid, user_id=user_id).first():
            db.session.add(SessionHidden(session_id=sid, user_id=user_id, hidden_at=now))

    for sid in erasable:
        ChatMessage.query.filter_by(session_id=sid, user_id=user_id).delete(synchronize_session=False)
        SessionParticipant.query.filter_by(session_id=sid, user_id=user_id).delete(synchronize_session=False)

    # Non-clinical account metadata is always erasable.
    Exercise.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    RateLimitEntry.query.filter_by(user_id=user_id).delete(synchronize_session=False)

    # Fully remove the account only when the user has NO clinical footprint at all
    # (their identity must persist while they appear in a retained clinical record).
    has_clinical = bool(hidden_clinical) or owns_clinical
    if not has_clinical:
        SessionParticipant.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        User.query.filter_by(id=user_id).delete(synchronize_session=False)
    db.session.commit()

    log_event("data_deletion_request", user_id=user_id, trigger="user_request",
              hidden=len(hidden_clinical), erased_sessions=len(erasable))
    for sid in hidden_clinical:
        log_event("session_hidden_by_user", session_id=sid, user_id=user_id, trigger="user_request")

    session.clear()
    return jsonify({"hidden": len(hidden_clinical), "erased": len(erasable)}), 200


# ---------------------------------------------------------------------------
# Routes — transcript download
# ---------------------------------------------------------------------------

def _transcript_data(session_id):
    """Return (messages, mode, generated_at) for a given session_id."""
    messages = (
        ChatMessage.query
        .filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp.asc())
        .all()
    )
    ts = db.session.get(TherapySession, session_id)
    # Use the session's own mode (authoritative). The creator of a therapist-led
    # session is a Clinician, not a User row, so deriving mode from User.therapy_mode
    # yielded "Unknown" for those sessions.
    mode = ts.mode.capitalize() if ts and ts.mode else "Unknown"
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return messages, mode, generated_at


_FONT_DIR = os.path.join(os.path.dirname(__file__), "static", "fonts")
_FONT_REGULAR = os.path.join(_FONT_DIR, "DejaVuSans.ttf")
_FONT_BOLD    = os.path.join(_FONT_DIR, "DejaVuSans-Bold.ttf")


def _user_can_access_session(session_id: str, user_id: str) -> bool:
    """Whether a user may download a session's transcript.

    Clinician-led session: ONLY the clinician may download it — clients never
    download a clinician-led session's record (the record stays the clinician's).
    Non-clinician (legacy / self-directed) session: the creator or any
    participant who posted a message may download it."""
    if not user_id:
        return False
    ts = db.session.get(TherapySession, session_id)
    if not ts:
        return False
    # Clinician-led session — clients are never allowed; only the clinician.
    if ts.therapist_id:
        return ts.therapist_id == user_id
    if ts.created_by == user_id:
        return True
    # A participant who hid this session can no longer retrieve it (their own view
    # only — the clinician's record is untouched).
    if db.session.query(SessionHidden.id).filter_by(session_id=session_id, user_id=user_id).first():
        return False
    return ChatMessage.query.filter_by(session_id=session_id, user_id=user_id).first() is not None


# ---------------------------------------------------------------------------
# Therapist-only session summary (clinical recap + grounded ICD codes for
# billing reference + a plain-language draft the therapist MAY share). Never
# reaches the client through the system.
# ---------------------------------------------------------------------------

def _session_transcript_text(messages, ts) -> str:
    """Full speaker-labelled transcript for the summary model."""
    therapist_id = ts.therapist_id if ts else None
    lines = []
    for m in messages:
        if m.user_id == therapist_id:
            who = "Therapist"
        elif m.user_id == "AI":
            who = "AI"
        else:
            who = m.display_name or "Client"
        lines.append(f"{who}: {m.text}")
    return "\n".join(lines)


def _surfaced_codes(session_id: str) -> list:
    """Distinct ICD reference codes that actually surfaced in this session.

    Read from the persisted reference cards (grounded — the codes came from the
    curated corpus, never the model), deduped by code, in first-seen order.

    Empty for any role that does not do clinical coding. Reference cards should
    never have been created for them, but a role can change, so this is checked
    at read time as well — otherwise codes banked under an old role would keep
    appearing in documents.
    """
    import json as _json
    if not _has_icd_codes(_session_clinician(session_id)):
        return []
    rows = (
        CopilotCard.query
        .filter_by(session_id=session_id, card_type="reference")
        .order_by(CopilotCard.id.asc())
        .all()
    )
    seen, out = set(), []
    for r in rows:
        code = source = ""
        try:
            payload = _json.loads(r.payload)
            code = payload.get("code", "")
            source = payload.get("source", "")
        except Exception:
            pass
        if not code or code in seen:
            continue
        seen.add(code)
        match = re.search(r"associated with (.+?)\.", r.text or "")
        out.append({"label": match.group(1) if match else "", "code": code, "source": source})
    return out


def _session_copilot_cards(session_id: str) -> list:
    """Every persisted co-pilot card for the record (safety/risk alerts, ICD
    references and AI suggestions), oldest first — so the downloaded files hold the
    full alert history even when the live panel was throttled or stopped."""
    import json as _json
    rows = (CopilotCard.query
            .filter_by(session_id=session_id)
            .order_by(CopilotCard.created_at.asc(), CopilotCard.id.asc())
            .all())
    show_codes = _has_icd_codes(_session_clinician(session_id))
    out = []
    for r in rows:
        code = ""
        try:
            code = (_json.loads(r.payload) or {}).get("code", "")
        except Exception:
            pass
        if not show_codes:
            if (r.card_type or "") == "reference":
                continue          # a reference card IS a code — drop it entirely
            code = ""
        out.append({"type": r.card_type or "observation", "text": r.text or "", "code": code})
    return out


def _session_duration_minutes(session_id: str) -> "float | None":
    """How long the session ran, from the span of its own transcript. Not an
    added timestamp — the transcript IS a record of when people were talking
    (AssemblyAI writes therapist-led speech into ChatMessage as it happens),
    so its first-to-last span is a real measurement, not a guess. None when
    there is nothing to measure (no messages at all), rather than a fabricated
    duration."""
    from sqlalchemy import func as _sa_func
    bounds = (db.session.query(_sa_func.min(ChatMessage.timestamp),
                               _sa_func.max(ChatMessage.timestamp))
             .filter(ChatMessage.session_id == session_id).first())
    if not bounds or bounds[0] is None or bounds[1] is None:
        return None
    return (bounds[1] - bounds[0]).total_seconds() / 60.0


def _session_at_home(session_id: str) -> "bool | None":
    """The client's most recent home/not-home attestation for this session, or
    None when none was ever recorded (e.g. no licence gate applied, so the
    question was never asked)."""
    row = (SessionLocation.query
           .filter_by(session_id=session_id)
           .order_by(SessionLocation.attested_at.desc())
           .first())
    return row.at_home if row else None


def _session_summary_payload(session_id: str, ts) -> dict:
    """Therapist-only summary payload, cached per session and reused while the
    conversation is unchanged (keyed on message count) — generation is a slow LLM
    call, so this keeps repeat console views and downloads instant. The grounded
    codes list is always present; the AI narrative is best-effort."""
    import json as _json
    msg_count = ChatMessage.query.filter_by(session_id=session_id).count()

    cached = db.session.get(SessionSummary, session_id)
    if cached is not None and cached.message_count == msg_count:
        try:
            data = _json.loads(cached.payload)
            data["cached"] = True
            return data
        except Exception:
            pass  # corrupt cache → fall through and regenerate

    messages, _mode, generated_at = _transcript_data(session_id)
    transcript = _session_transcript_text(messages, ts)
    codes = _surfaced_codes(session_id)
    summary = clinical_summary.generate(transcript, codes, mode=ts.mode if ts else "solo") or {}
    clinical = summary.get("clinical", "")
    log_event("session_summary_generated", session_id=session_id,
              user_id=ts.therapist_id if ts else None,
              codes=len(codes), narrative=bool(clinical))
    payload = {
        "session_id": session_id,
        "generated_at": generated_at,
        "disclaimer": clinical_summary.DISCLAIMER,
        "codes": codes,
        "clinical": clinical,
        "codes_rationale": summary.get("codes_rationale", ""),
        "client_recap": summary.get("client_recap", ""),
        "narrative_available": bool(clinical),
        "cpt_suggestion": billing_codes.psychotherapy_cpt(
            ts.mode if ts else "solo", _session_duration_minutes(session_id)),
        "pos": billing_codes.place_of_service(_session_at_home(session_id)),
        "cached": False,
    }
    # Only cache once the clinical narrative succeeded, so a transient LLM
    # failure retries on the next download instead of being frozen empty.
    if clinical:
        _store_summary(session_id, payload, msg_count)
    return payload


def _store_summary(session_id: str, payload: dict, msg_count: int) -> None:
    """Upsert the cached summary. Best-effort — a cache write must never break the
    console request or the download."""
    import json as _json
    try:
        row = db.session.get(SessionSummary, session_id)
        if row is None:
            row = SessionSummary(session_id=session_id)
            db.session.add(row)
        row.payload = _json.dumps(payload)
        row.message_count = msg_count
        row.generated_at = datetime.now(timezone.utc)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.error("session summary cache store failed: %s", type(e).__name__)


def _is_session_therapist(session_id: str):
    """Return the TherapySession iff the current user is its therapist, else None."""
    ts = db.session.get(TherapySession, session_id)
    if ts and ts.therapist_id and ts.therapist_id == session.get("user_id"):
        return ts
    return None


def _therapist_gate_or_login(session_id: str):
    """Gate a therapist-only download link. Returns None when the current user is
    the session's clinician (allow). When NOBODY is signed in (e.g. an email link
    opened on a phone), returns a redirect to sign in and come back to this exact
    URL. When someone else is signed in, it's a genuine 403."""
    if _is_session_therapist(session_id) is not None:
        return None
    if not session.get("user_id"):
        return redirect(url_for("login", next=request.full_path))
    abort(403)


@app.route("/session/<session_id>/heartbeat", methods=["POST"])
def session_heartbeat(session_id):
    """Therapist presence heartbeat. The therapist's page POSTs this every ~15s;
    it stamps therapist_last_seen so clients are admitted from the waiting room
    only while the clinician is actually present. Therapist-only."""
    if _is_session_therapist(session_id) is None:
        abort(403)
    _mark_therapist_seen(session_id)
    # Piggyback the licensure prompt on the existing presence heartbeat: any U.S.
    # states of clients waiting for a licensure decision, so the clinician can
    # certify them — no separate socket or poll.
    return jsonify({"pending_states": _pending_states(session_id)})


@app.route("/session/<session_id>/summary")
def session_summary(session_id):
    """Therapist-only: generate and return the private session summary as JSON."""
    ts = _is_session_therapist(session_id)
    if ts is None:
        return jsonify({"error": "Forbidden"}), 403
    if not _has_ai_analysis(_session_clinician(session_id)):
        return jsonify({
            "locked": True,
            "message": "The AI session summary is part of the Pro plan.",
            "upgrade_url": url_for("pricing_page"),
        }), 402
    return jsonify(_session_summary_payload(session_id, ts))


@app.route("/session/summary/<token>")
def session_summary_page(token):
    """The readable, therapist-only AI summary page for one session.

    This is where a chart note filed from an EHR launch points ("for the full
    analysis, open ..."), so it is keyed by the session's opaque download token and
    the Session ID never appears in a chart. Only the clinician who led the session
    can open it: signed out goes to sign-in and back here, anyone else gets a 403.
    The summary is created on first view (a few seconds) and saved after that."""
    ts = TherapySession.query.filter_by(download_token=token).first() if token else None
    if ts is None:
        abort(404)
    gate = _therapist_gate_or_login(ts.id)
    if gate is not None:
        return gate
    clinician = _session_clinician(ts.id)
    if not _has_ai_analysis(clinician):
        return render_template("session_summary_page.html", ts=ts, locked=True,
                               payload=None, pricing_url=url_for("pricing_page"))
    payload = _session_summary_payload(ts.id, ts)
    log_event("session_summary_viewed", session_id=ts.id,
              user_id=session.get("user_id"), via="session_token")
    return render_template("session_summary_page.html", ts=ts, locked=False,
                           payload=payload, pricing_url=None)


# ---------------------------------------------------------------------------
# Phase 4 — session recording (therapist-only, behind RECORDING_ENABLED flag).
# Records the live room via self-hosted LiveKit Egress → MP4 in the recordings
# bucket. Step 2 adds the all-party consent gate; Step 3 adds 30-day retention.
# ---------------------------------------------------------------------------

@app.route("/session/<session_id>/record-authorise", methods=["POST"])
def record_authorise(session_id):
    """A caregiver attests they may record the person in this session.

    Stored, not kept in the cookie: this is a legal attestation, so who confirmed
    it and when has to survive a sign-out and a server restart.
    """
    ts = _is_session_therapist(session_id)
    if ts is None:
        return jsonify({"error": "Forbidden"}), 403
    if not request.form.get("authorised"):
        flash("Tick the box to confirm before recording.", "warning")
        return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))
    existing = RecordAuthorisation.query.filter_by(session_id=session_id).first()
    if existing is None:
        db.session.add(RecordAuthorisation(
            session_id=session_id, clinician_id=session.get("user_id") or "",
            confirmed_at=datetime.now(timezone.utc)))
        db.session.commit()
        log_event("record_authorised", session_id=session_id,
                  user_id=session.get("user_id"))
    return redirect(url_for(f"therapy_{ts.mode}", session_id=session_id))


@app.route("/session/<session_id>/recording/start", methods=["POST"])
def recording_start(session_id):
    if not config.RECORDING_ENABLED:
        return jsonify({"error": "recording_disabled"}), 403
    if _is_session_therapist(session_id) is None:
        return jsonify({"error": "Forbidden"}), 403
    _clin = _session_clinician(session_id)
    if not _has_recording(_clin):
        return jsonify({"error": "recording_requires_premium"}), 402
    if not _has_recording_time(_clin):
        return jsonify({"error": "no_recording_time",
                        "message": "You have used all your recording hours. "
                                   "Add 40 more for $9.99."}), 402
    if _needs_record_authorisation(session_id):
        return jsonify({"error": "authorisation_required",
                        "message": "Confirm you are authorised to record this "
                                   "person before starting."}), 403
    # NOTE: all-party consent gating is added in Phase 4 Step 2.
    now = datetime.now(timezone.utc)
    filepath = f"{session_id}/{now.strftime('%Y%m%dT%H%M%SZ')}.mp4"
    egress_id = recording.start_recording(session_id, filepath)
    row = SessionRecording(
        session_id=session_id, egress_id=egress_id, gcs_object=filepath,
        status="active" if egress_id else "failed",
        started_by=session.get("user_id"), started_at=now,
        download_token=secrets.token_urlsafe(32),
    )
    db.session.add(row)
    db.session.commit()
    if not egress_id:
        return jsonify({"error": "recording_start_failed"}), 502
    log_event("recording_started", session_id=session_id, user_id=session.get("user_id"))
    return jsonify({"recording_id": row.id, "status": "active"}), 200


@app.route("/session/<session_id>/recording/stop", methods=["POST"])
def recording_stop(session_id):
    if not config.RECORDING_ENABLED:
        return jsonify({"error": "recording_disabled"}), 403
    if _is_session_therapist(session_id) is None:
        return jsonify({"error": "Forbidden"}), 403
    row = (
        SessionRecording.query
        .filter_by(session_id=session_id, status="active")
        .order_by(SessionRecording.id.desc())
        .first()
    )
    if row is None:
        return jsonify({"error": "no_active_recording"}), 404
    ok = recording.stop_recording(row.egress_id)
    if ok:
        row.status = "stopped"
        row.stopped_at = datetime.now(timezone.utc)
        db.session.commit()
        _finalize_stopped_recording(row)   # stamp 30-day retention + email the link
        _charge_recording_hours(row)       # metered roles only
        log_event("recording_stopped", session_id=session_id, user_id=session.get("user_id"))
    return jsonify({"stopped": ok}), 200


# ---------------------------------------------------------------------------
# Recording retention (Phase 4 Step 3) — 30-day lifecycle.
#   • On stop: stamp retention_expires_at and email the clinician the link.
#   • Daily sweep: 24h-before-deletion reminder, then delete the object at expiry.
# All paths are no-ops unless RECORDING_ENABLED. None of these ever raise into
# their callers (a notification problem must never break a live session).
# ---------------------------------------------------------------------------

RECORDING_RETENTION_DAYS = 30
# Two warnings before deletion, each sent at most once. The sweep runs hourly, so
# these land close to their nominal times instead of drifting a whole day.
RECORDING_EARLY_WARNING_DAYS  = 7     # "about a week left"
RECORDING_FINAL_WARNING_HOURS = 48    # final notice
# A recording is never deleted until its final notice has been out this long, so a
# warning issued late still gives the clinician a real window to download.
RECORDING_WARNING_GRACE_HOURS = 24
# Backstop: delete this far past expiry even if no warning could be sent (no email
# on file, SMTP down). Without it, an undeliverable warning would retain session
# video indefinitely, against the 30-day retention we promise.
RECORDING_DELETE_BACKSTOP_DAYS = 7


_EASTERN = ZoneInfo("America/New_York")


def _eastern(dt: datetime) -> datetime:
    """A UTC timestamp as US Eastern. Values read back from the DB come out naive,
    so treat a naive value as the UTC it was stored as rather than as local time."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_EASTERN)


def _sent_at_line() -> str:
    """Footer stamp: when this email was sent, in US Eastern. Written out as
    'US Eastern time' rather than EDT/EST so it reads the same year-round."""
    now = _eastern(datetime.now(timezone.utc))
    return ("Sent automatically by FamilyCareCam at "
            f"{now.strftime('%d %b %Y')}, {now.strftime('%I:%M %p').lstrip('0')} "
            "US Eastern time.")


def _recording_download_url(row) -> str:
    """Absolute link to the in-app, therapist-gated download route. Keyed on the
    recording's opaque token (NOT the session id), so the session id never appears
    in the URL/email. Still requires the clinician to be logged in."""
    return f"{config.PUBLIC_BASE_URL}/recording/download/{row.download_token}"


def _recording_email_content(row, kind: str):
    """Return (subject, plain, html) for the 'ready' or 'reminder' email."""
    from html import escape as h
    # Wording follows the practitioner's role: a coach's file is "session notes",
    # not a clinical record, and calling it one would overstate what it is.
    _role = roles.role_of(_session_clinician(row.session_id))
    _w = roles.words(_role)
    video_url = _recording_download_url(row)
    pdf_url   = f"{config.PUBLIC_BASE_URL}/recording/download/{row.download_token}/pdf"
    docx_url  = f"{config.PUBLIC_BASE_URL}/recording/download/{row.download_token}/docx"
    expires = row.retention_expires_at
    # Dates are shown in US Eastern and carry no zone label. The stamp is UTC, so it
    # MUST be converted: 09 Aug 02:00 UTC is still the 8th in Eastern, and an
    # unconverted date would name a day the reader has not reached yet.
    expires_str = (_eastern(expires).strftime("%d %b %Y") if expires
                   else "30 days from recording")
    if kind == "reminder":
        # Name the date, never "tomorrow" — the deadline can be the same calendar day
        # as this email. "Final notice" distinguishes it from the earlier warning.
        subject = f"FamilyCareCam — final notice: your audio/video session will be deleted on {expires_str}"
        heading = f"Final notice: your audio/video session will be deleted on {expires_str}"
        lead = ("This is a final reminder: the recording below is scheduled to be "
                f"permanently deleted on {expires_str}. Download it now if you still need it.")
    elif kind == "early":
        subject = f"FamilyCareCam — your audio/video session will be deleted on {expires_str}"
        heading = f"Your audio/video session will be deleted on {expires_str}"
        lead = (f"The recording below is scheduled to be permanently deleted on {expires_str}. "
                "Download it while you still can — we will send one final notice before it goes.")
    else:
        subject = "FamilyCareCam — your audio/video session is ready"
        heading = "Your audio/video session is ready"
        # "30 days" is counted from the session's LAST recording, not from this
        # email — say so, or a mail sent days later reads as if the clock starts now.
        lead = ("Your audio/video session is ready to download. The recording is kept "
                f"for {RECORDING_RETENTION_DAYS} days after this session's last "
                f"recording, then permanently deleted on or about {expires_str}.")
    # Retention / download guidance — shown as bullets on BOTH the ready and reminder
    # emails, right under the lead. The video expires (30 days); the transcript +
    # analysis are the long-lived clinical record — spelled out so it's unambiguous.
    _delete_bullet = (f"The recording will be permanently deleted on or about {expires_str}. "
                      "Once deleted, it cannot be recovered and the download links below will stop "
                      "working — download it before then.")
    if _role == roles.CAREGIVER:
        # A caregiver has a video only: no transcript, no analysis, no clinical record,
        # and no practice whose requirements apply.
        bullets = [
            "We recommend you download the video if you want to keep it.",
            _delete_bullet,
            "Please store any downloaded copy securely, because it shows someone you care for.",
        ]
    else:
        bullets = [
            "We recommend you download both the video and the transcript for your permanent record.",
            _delete_bullet,
            (f"The transcript and AI analysis are the {_w['record']}, and are retained for "
             "six years, or longer if prevailing US law requires it."),
            "Please store any downloaded copies securely, in line with your practice's requirements.",
        ]
    # Friendly session name (if the clinician set one) shown alongside the ID, so they
    # can tell which client/session this is at a glance. Best-effort: never break the
    # email if the lookup/decryption fails.
    friendly = ""
    try:
        _ts = db.session.get(TherapySession, row.session_id)
        friendly = (_ts.friendly_name if _ts else "") or ""
    except Exception:
        friendly = ""
    session_label_txt = f"{friendly}  (ID: {row.session_id})" if friendly else row.session_id
    _holder = ("the account that started this session" if _role == roles.CAREGIVER
               else f"this session's {_w['practitioner']}")
    access_note = (f"Only you, signed in to FamilyCareCam as {_holder}, "
                   "can open these links. No one else can download this recording or the "
                   "documents, even if they receive this email.")

    sent_at = _sent_at_line()
    plain = (
        f"{lead}\n\n"
        + "".join(f"  • {b}\n" for b in bullets)
        + "\n"
        f"Session: {session_label_txt}\n"
        f"PRIVATE — {access_note}\n\n"
        "Open the links below (sign in first):\n"
        f"  • Video recording: {video_url}\n"
        f"  • Transcript + AI analysis + ICD codes (PDF): {pdf_url}\n"
        f"  • Transcript + AI analysis + ICD codes (Word): {docx_url}\n"
        f"\n{sent_at}\n"
    )
    _link = "color:#2e7d32;text-decoration:none;font-weight:600;"
    _mono = "font-family:ui-monospace,Consolas,monospace;"
    if friendly:
        _session_line = (f'<strong>Session:</strong> {h(friendly)} '
                         f'<span style="color:#666;{_mono}font-size:13px;">(ID: {h(row.session_id)})</span>')
    else:
        _session_line = f'<strong>Session ID:</strong> <span style="{_mono}">{h(row.session_id)}</span>'
    # Prominent access-control callout: which session, and that ONLY the clinician can
    # download — placed right above the download links so it's read first.
    access_box = (
        '<div style="margin:18px 0;padding:14px 16px;border:1px solid #b9d9cf;'
        'border-radius:10px;background:#f2f9f6;">'
        f'<div style="font-size:15px;color:#212121;">{_session_line}</div>'
        '<div style="font-size:14px;color:#2e7d32;font-weight:700;margin-top:8px;">'
        '&#128274; Private &mdash; only you can open these links.</div>'
        f'<div style="font-size:13px;color:#444;line-height:1.5;margin-top:4px;">{h(access_note)}</div>'
        '</div>'
    )
    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;">'
        f'<h2 style="color:#2e7d32;">{h(heading)}</h2>'
        f'<p style="color:#212121;line-height:1.5;">{h(lead)}</p>'
        '<ul style="color:#212121;line-height:1.6;padding-left:20px;margin:12px 0;">'
        + "".join(f'<li>{h(b)}</li>' for b in bullets)
        + '</ul>'
        + access_box
        + f'<p style="margin:18px 0 6px;"><a href="{h(video_url)}" '
        'style="background:#2e7d32;color:#fff;text-decoration:none;padding:10px 18px;'
        'border-radius:8px;display:inline-block;">▶ Download video</a></p>'
        f'<p style="margin:6px 0;"><a href="{h(pdf_url)}" style="{_link}">📄 Transcript, AI analysis &amp; ICD codes (PDF)</a></p>'
        f'<p style="margin:6px 0;"><a href="{h(docx_url)}" style="{_link}">📝 Transcript, AI analysis &amp; ICD codes (Word)</a></p>'
        f'<p style="color:#888;font-size:12px;margin-top:20px;">{h(sent_at)}</p>'
        "</div>"
    )
    return subject, plain, html_body


def _email_recording(row, kind: str) -> bool:
    """Email the owning clinician the 'ready' or 'reminder' notice. Returns True
    on a successful send, False if skipped (no email/SMTP) or on failure. Assumes
    an active app context. Never raises."""
    try:
        if not (config.FEEDBACK_SMTP_USER and config.FEEDBACK_SMTP_PASSWORD):
            return False
        clinician = db.session.get(Clinician, row.started_by) if row.started_by else None
        email = getattr(clinician, "email", None)
        if not email:
            return False
        subject, plain, html_body = _recording_email_content(row, kind)
        _send_email([email], subject, plain, html_body)
        return True
    except Exception:
        app.logger.warning("recording %s email failed (id=%s)", kind, getattr(row, "id", "?"))
        return False


def _combine_session_segments(session_id: str):
    """Join a session's recording segments into ONE file and return the combined row.

    Sessions longer than RECORDING_MAX_MINUTES roll over to a new file, so they end
    up as several objects. Without this the end-of-session email could only link one
    of them and the rest were unreachable.

    Returns None when there is nothing to combine (the common case — a session under
    the rollover threshold has a single segment) or when the join failed, so callers
    fall back to emailing the segment they already had. Never raises.
    """
    segments = (SessionRecording.query
                .filter(SessionRecording.session_id == session_id,
                        SessionRecording.status == "stopped",
                        SessionRecording.gcs_object.isnot(None))
                .order_by(SessionRecording.started_at.asc())
                .all())
    if len(segments) < 2:
        return None

    now = datetime.now(timezone.utc)
    dest = f"{session_id}/combined-{now.strftime('%Y%m%dT%H%M%SZ')}.mp4"
    if not recording.concat_objects([s.gcs_object for s in segments], dest):
        app.logger.warning("segment join failed (sid=%s, %d segments) — "
                           "segments left intact", session_id, len(segments))
        return None

    combined = SessionRecording(
        session_id=session_id, egress_id=None, gcs_object=dest, status="stopped",
        started_by=segments[0].started_by,
        started_at=segments[0].started_at,
        stopped_at=segments[-1].stopped_at or now,
        download_token=secrets.token_urlsafe(32),
    )
    db.session.add(combined)
    db.session.commit()
    _finalize_stopped_recording(combined)      # its own 30-day retention deadline

    # Only now, with the combined object verified as present and non-empty by
    # concat_objects, is it safe to drop the segments. Rows are kept (status
    # "merged") so the history of the session survives for audit.
    for seg in segments:
        if recording.delete_object(seg.gcs_object):
            seg.status = "merged"
            seg.gcs_object = None
    db.session.commit()

    log_event("recording_segments_joined", session_id=session_id,
              user_id=combined.started_by, recording_id=combined.id,
              segments=len(segments))
    return combined


def _dispatch_recording_ready(rec_id: int) -> None:
    """Join any rolled-over segments, then send the 'ready' email — both off the
    request path, since a join streams gigabytes and SMTP can take seconds."""
    if not config.RECORDING_ENABLED:
        return

    def _run():
        with app.app_context():
            row = db.session.get(SessionRecording, rec_id)
            if not (row and row.status == "stopped"):
                return
            try:
                combined = _combine_session_segments(row.session_id)
            except Exception:
                db.session.rollback()
                app.logger.warning("segment join errored (sid=%s)", row.session_id)
                combined = None
            _email_recording(combined or row, "ready")

    threading.Thread(target=_run, daemon=True).start()


def _charge_recording_hours(row) -> None:
    """Deduct a finished recording's length from a metered account's balance.

    Charged on STOP, not on start: the length is only known once it ends. That
    means someone can finish slightly past zero — a recording already running is
    never cut off mid-session. The overspend leaves the balance at zero and the
    NEXT start is refused.

    Emits the warning thresholds as they are crossed. Never raises: a counting
    problem must not disturb a session that has already ended.
    """
    try:
        clin = db.session.get(Clinician, row.started_by) if row.started_by else None
        if clin is None or not _hours_metered(clin):
            return
        started, stopped = row.started_at, row.stopped_at
        if not (started and stopped):
            return
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if stopped.tzinfo is None:
            stopped = stopped.replace(tzinfo=timezone.utc)
        minutes = max(0, int((stopped - started).total_seconds() // 60))
        if minutes <= 0:
            return

        hours.ensure_monthly_grant(db, HoursGrant, clin.id)
        before = hours.remaining_minutes(HoursGrant, clin.id)
        unpaid = hours.consume(db, HoursGrant, clin.id, minutes)
        after = hours.remaining_minutes(HoursGrant, clin.id)

        log_event("recording_hours_charged", session_id=row.session_id,
                  user_id=clin.id, minutes=minutes, remaining=after,
                  over=unpaid)

        threshold = hours.crossed_warning(before, after)
        if threshold is not None or after <= 0:
            _warn_recording_hours(clin, after, threshold)
    except Exception:
        db.session.rollback()
        app.logger.warning("recording hours charge failed (id=%s)",
                           getattr(row, "id", "?"))


def _warn_recording_hours(clinician, minutes_left: int, threshold) -> None:
    """Tell a caregiver their recording time is running out.

    Emailed as well as shown on screen, because the person watching a baby
    overnight is asleep — an on-screen banner alone would be found hours late.
    Only the first warning and the run-out are emailed; the 1-hour and 10-minute
    steps are on screen only, so a long night does not fill their inbox.
    """
    try:
        left = hours.describe(minutes_left)
        socketio.emit("recording_hours", {"minutes_left": minutes_left,
                                          "text": left},
                      to=_therapist_room_for_clinician(clinician.id))
        email = getattr(clinician, "email", None)
        if not email:
            return
        first_warning = threshold == hours.WARN_AT_MINUTES[0]
        if not (first_warning or minutes_left <= 0):
            return
        if minutes_left <= 0:
            subject = "FamilyCareCam — your recording time has run out"
            lead = ("Recording has stopped because you have used all your hours. "
                    "Add 40 more hours for $9.99 to start recording again.")
        else:
            subject = f"FamilyCareCam — {left} of recording time"
            lead = (f"You have {left} of recording time this month. "
                    "You can add 40 more hours for $9.99 at any time.")
        url = f"{config.PUBLIC_BASE_URL}/pricing"
        plain = f"{lead}\n\nManage your plan: {url}\n\n{_sent_at_line()}\n"
        html = ('<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;">'
                f'<p style="font-size:15px;">{lead}</p>'
                f'<p><a href="{url}" style="background:#2e7d32;color:#fff;'
                'text-decoration:none;padding:10px 18px;border-radius:8px;'
                'display:inline-block;">Add recording hours</a></p>'
                f'<p style="color:#888;font-size:12px;">{_sent_at_line()}</p></div>')
        _send_email([email], subject, plain, html)
    except Exception:
        app.logger.warning("recording hours warning failed")


def _therapist_room_for_clinician(clinician_id: str) -> str:
    """The private room for whichever session this practitioner is running. Falls
    back to their own id so an emit never goes to a public room by accident."""
    for sid, tid in list(session_therapist_id.items()):
        if tid == clinician_id:
            return _therapist_room(sid)
    return f"user:{clinician_id}"


def _finalize_stopped_recording(row) -> None:
    """Stamp the 30-day retention deadline across the WHOLE session, counted from
    this stop — the latest one.

    Per-recording deadlines meant a session recorded over several sittings had its
    earliest file expire first, while the session was still going: "kept for 30
    days" was only true of the last recording. One shared deadline, measured from
    the most recent stop, makes it true of all of them. A session is not expected
    to span more than a week, so the extra retention is bounded at ~37 days rather
    than being open-ended.

    Only ever extends, never shortens: an out-of-order stop must not cut short a
    deadline already granted. Does NOT email — the email is sent once, when the
    session ends. Never raises.
    """
    try:
        base = row.stopped_at or datetime.now(timezone.utc)
        expires = base + timedelta(days=RECORDING_RETENTION_DAYS)
        (SessionRecording.query
         .filter(SessionRecording.session_id == row.session_id,
                 SessionRecording.status != "deleted",
                 db.or_(SessionRecording.retention_expires_at.is_(None),
                        SessionRecording.retention_expires_at < expires))
         .update({SessionRecording.retention_expires_at: expires},
                 synchronize_session=False))
        # The session row must outlive its recordings: the daily purge deletes the
        # session's recording records along with it. Only ever extends, so a
        # 6-year clinical session is untouched.
        keep_until = expires + timedelta(days=RECORDING_DELETE_BACKSTOP_DAYS)
        (TherapySession.query
         .filter(TherapySession.id == row.session_id,
                 TherapySession.retention_expires_at.isnot(None),
                 TherapySession.retention_expires_at < keep_until)
         .update({TherapySession.retention_expires_at: keep_until},
                 synchronize_session=False))
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.warning("finalize recording failed (id=%s)", getattr(row, "id", "?"))


def _recording_rollover_sweep() -> None:
    """Roll long recordings over to a fresh file, so no single MP4 grows unbounded.

    Egress writes on the LiveKit VM and uploads only when it stops, so the file
    can't be measured while it's being written. With the bitrate pinned
    (config.RECORDING_*_KBPS) size is arithmetic instead: ~9.7 MB/min, so a time
    cap is a size cap.

    Stops the current segment and hands back to _evaluate_recording, which starts
    the next one only if the session is still recording and everyone still
    consents — so a rollover can never resume a recording consent has withdrawn.
    Never raises.
    """
    if not config.RECORDING_ENABLED:
        return
    try:
        with app.app_context():
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(minutes=config.RECORDING_MAX_MINUTES)
            due = (SessionRecording.query
                   .filter(SessionRecording.status == "active",
                           SessionRecording.started_at <= cutoff)
                   .all())
            for row in due:
                if row.egress_id:
                    recording.stop_recording(row.egress_id)
                row.status = "stopped"
                row.stopped_at = now
                db.session.commit()
                _finalize_stopped_recording(row)     # stamp retention; no email per segment
                _charge_recording_hours(row)         # metered roles only
                session_recording_active[row.session_id] = None
                log_event("recording_rolled_over", session_id=row.session_id,
                          user_id=row.started_by, recording_id=row.id,
                          minutes=config.RECORDING_MAX_MINUTES)
                # Start the next segment if the session is still live and consented.
                _evaluate_recording(row.session_id)
    except Exception as exc:
        db.session.rollback()
        app.logger.error("recording rollover sweep error: %s", type(exc).__name__)


def _recording_retention_sweep() -> None:
    """Hourly: send the two due warnings, then delete recordings that are past their
    deadline AND have had their final notice long enough to act on. Idempotent and
    safe to run repeatedly. Never raises."""
    if not config.RECORDING_ENABLED:
        return
    try:
        with app.app_context():
            now = datetime.now(timezone.utc)

            # 1) Early warning — "about a week left", once.
            early_due = (SessionRecording.query
                         .filter(SessionRecording.status == "stopped",
                                 SessionRecording.retention_expires_at.isnot(None),
                                 SessionRecording.retention_expires_at <=
                                     now + timedelta(days=RECORDING_EARLY_WARNING_DAYS),
                                 SessionRecording.early_reminder_sent_at.is_(None))
                         .all())
            for row in early_due:
                if _email_recording(row, "early"):
                    row.early_reminder_sent_at = now
                    db.session.commit()

            # 2) Final notice — once. Deliberately NO "not yet expired" condition: a
            # recording whose deadline slipped past between sweeps must still get its
            # warning rather than being deleted silently. Step 3 then holds off on it.
            final_due = (SessionRecording.query
                         .filter(SessionRecording.status == "stopped",
                                 SessionRecording.retention_expires_at.isnot(None),
                                 SessionRecording.retention_expires_at <=
                                     now + timedelta(hours=RECORDING_FINAL_WARNING_HOURS),
                                 SessionRecording.reminder_sent_at.is_(None))
                         .all())
            for row in final_due:
                if _email_recording(row, "reminder"):
                    row.reminder_sent_at = now
                    db.session.commit()

            # 3) Deletions — past the deadline, and either the final notice has been
            # out long enough to act on, or we have hit the backstop (no warning was
            # ever deliverable, and we will not retain session video indefinitely).
            warned_by = now - timedelta(hours=RECORDING_WARNING_GRACE_HOURS)
            backstop  = now - timedelta(days=RECORDING_DELETE_BACKSTOP_DAYS)
            expired = (SessionRecording.query
                       .filter(SessionRecording.status == "stopped",
                               SessionRecording.retention_expires_at.isnot(None),
                               SessionRecording.retention_expires_at <= now,
                               db.or_(SessionRecording.reminder_sent_at <= warned_by,
                                      SessionRecording.retention_expires_at <= backstop))
                       .all())
            for row in expired:
                if recording.delete_object(row.gcs_object):
                    unwarned = row.reminder_sent_at is None
                    row.status = "deleted"
                    db.session.commit()
                    if unwarned:
                        app.logger.warning(
                            "recording %s deleted by backstop with no warning sent "
                            "(check clinician email / SMTP)", row.id)
                    log_event("recording_deleted", session_id=row.session_id,
                              user_id=row.started_by, recording_id=row.id,
                              trigger="retention_backstop" if unwarned else "retention_expired")
    except Exception as exc:
        db.session.rollback()
        app.logger.error("recording retention sweep error: %s", type(exc).__name__)


@app.route("/recording/download/<token>")
def recording_download(token):
    """Therapist-only streamed download of a session recording, keyed on an opaque
    token so the session id never appears in the URL. The object is streamed
    through the app so the existing login/authorization applies (no raw signed URL
    is ever handed out)."""
    if not config.RECORDING_ENABLED:
        abort(404)
    row = SessionRecording.query.filter_by(download_token=token).first() if token else None
    if row is None:
        abort(404)
    # Still therapist-gated: the logged-in user must be the session's clinician.
    # If nobody is signed in (email link on a phone), bounce to sign-in and back.
    _gate = _therapist_gate_or_login(row.session_id)
    if _gate is not None:
        return _gate
    if row.status == "deleted" or not row.gcs_object:
        abort(410)   # Gone — past its 30-day retention
    # Hand the browser a short-lived signed URL and redirect to it, so the video
    # downloads DIRECTLY from storage. Routing 78 MB through the app hit Cloud Run's
    # ~32 MiB response cap ("Response size was too large") — a direct download has
    # no such limit. Access is still gated above (must be the session's clinician).
    ts = db.session.get(TherapySession, row.session_id)
    url = recording.signed_download_url(row.gcs_object, minutes=15,
                                        filename=_download_name(ts, "recording", "mp4"))
    if not url:
        abort(502)   # see the 'signed_download_url failed' log line for the cause
    log_event("recording_downloaded", session_id=row.session_id,
              user_id=session.get("user_id"), recording_id=row.id)
    return redirect(url)


# Wire the daily recording-retention sweep now that its function is defined (the
def _promo_alert_sweep():
    """Ask Stripe how many times each live discount code has been used, and email
    the partner and the admins when one is nearly spent, spent, or being used
    unusually fast.

    Polling rather than a webhook: Stripe counts redemptions on the code itself,
    so asking for that number cannot be wrong about a payload's shape. One small
    call per live code, once an hour.

    Never raises into the scheduler — a failed sweep must not stop the next one.
    """
    try:
        with app.app_context():
            import admin_access
            import billing

            def _send(to, subject, body):
                _send_email(to, subject, body, f"<p>{body}</p>".replace("\n\n", "</p><p>"))

            sent = admin_access.sweep_promo_alerts(
                db, PromoCode,
                send=_send,
                now=datetime.now(timezone.utc),
                nearly_pct=config.PROMO_ALERT_NEARLY_SPENT_PCT,
                burst_per_sweep=config.PROMO_ALERT_BURST_PER_SWEEP,
                admin_emails=config.ADMIN_EMAILS,
                uses_of=lambda row: billing.promotion_code_uses(row.promo_id),
            )
            for code, kind in sent:
                log_event("promo_code_alert", code=code, alert=kind)
                app.logger.info("promo alert sent: %s (%s)", code, kind)
    except Exception:
        app.logger.exception("promo alert sweep failed")


# `_scheduler` global was created in the startup block above). Registered here,
# not in that block, because the sweep is defined further down this module.
if not config.IS_TESTING:
    # Hourly, not daily: the warning windows are 7 days and 48 hours wide, and a
    # daily tick drifted enough that a recording could pass its deadline between
    # runs and be deleted having never been warned.
    _scheduler.add_job(
        _recording_retention_sweep, "interval", hours=1, id="recording_retention_sweep",
    )
    # Rollover runs far more often than retention: the cap is only as tight as this
    # interval (RECORDING_MAX_MINUTES + this is the real worst case).
    _scheduler.add_job(
        _recording_rollover_sweep, "interval",
        minutes=config.RECORDING_ROLLOVER_CHECK_MINUTES,
        id="recording_rollover_sweep",
    )
    # Catch up on any reminders/deletions that came due while the app was down.
    threading.Thread(target=_recording_retention_sweep, daemon=True).start()

    _scheduler.add_job(
        _promo_alert_sweep, "interval",
        minutes=config.PROMO_ALERT_SWEEP_MINUTES, id="promo_alert_sweep",
    )


def _session_friendly_label(session_id: str):
    """The therapist-set friendly name for a session, if any — DB first, then the
    ephemeral in-memory label. Shown on downloaded documents alongside the id."""
    ts = db.session.get(TherapySession, session_id)
    name = (getattr(ts, "friendly_name", None) if ts else None) \
        or session_friendly_name.get(session_id)
    return name or None


def _transcript_summary(session_id: str):
    """The therapist-only clinical summary payload to prepend to a downloaded
    transcript, or None when the current viewer isn't the clinician / has no AI
    analysis. Depends on the request session (who is asking), so it is gathered
    here in the app, not in the pure renderer."""
    _ts_therapist = _is_session_therapist(session_id)
    if _ts_therapist is None or not _has_ai_analysis(_session_clinician(session_id)):
        return None
    summary = _session_summary_payload(session_id, _ts_therapist)
    summary["copilot_cards"] = _session_copilot_cards(session_id)   # full alert record
    return summary


def _transcript_pdf_buf(session_id: str) -> io.BytesIO:
    """Gather the transcript data + therapist summary and render a PDF. The pure
    rendering lives in documents.transcript_pdf_buf."""
    messages, mode, generated_at = _transcript_data(session_id)
    return documents.transcript_pdf_buf(
        session_id, messages, mode, generated_at,
        friendly_label=_session_friendly_label(session_id),
        summary=_transcript_summary(session_id),
        font_regular=_FONT_REGULAR, font_bold=_FONT_BOLD,
        record_label=roles.words(roles.role_of(_session_clinician(session_id)))["record"],
    )


@app.route("/transcript/<session_id>/pdf")
def download_transcript_pdf(session_id):
    if not _user_can_access_session(session_id, session.get("user_id")):
        return jsonify({"error": "Forbidden"}), 403
    # PHI disclosure — record it (HIPAA § 164.312(b) access logging).
    log_event("transcript_downloaded", session_id=session_id,
              user_id=session.get("user_id"), format="pdf")
    ts = db.session.get(TherapySession, session_id)
    filename = _download_name(ts, "transcript", "pdf")
    # send_file streams via the WSGI file wrapper and supports range/conditional
    # requests, so the browser's ranged download completes instead of resetting.
    return send_file(_transcript_pdf_buf(session_id), mimetype="application/pdf",
                     as_attachment=True, download_name=filename)


def _transcript_docx_buf(session_id: str) -> io.BytesIO:
    """Gather the transcript data + therapist summary and render a DOCX. The pure
    rendering lives in documents.transcript_docx_buf."""
    messages, mode, generated_at = _transcript_data(session_id)
    return documents.transcript_docx_buf(
        session_id, messages, mode, generated_at,
        friendly_label=_session_friendly_label(session_id),
        summary=_transcript_summary(session_id),
        record_label=roles.words(roles.role_of(_session_clinician(session_id)))["record"],
    )


@app.route("/transcript/<session_id>/docx")
def download_transcript_docx(session_id):
    if not _user_can_access_session(session_id, session.get("user_id")):
        return jsonify({"error": "Forbidden"}), 403
    # PHI disclosure — record it (HIPAA § 164.312(b) access logging).
    log_event("transcript_downloaded", session_id=session_id,
              user_id=session.get("user_id"), format="docx")
    ts = db.session.get(TherapySession, session_id)
    filename = _download_name(ts, "transcript", "docx")
    return send_file(
        _transcript_docx_buf(session_id),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        as_attachment=True, download_name=filename)


@app.route("/recording/download/<token>/<fmt>")
def recording_download_doc(token, fmt):
    """Token-keyed transcript download (PDF/Word) tied to a recording, so the
    recording email can link the documents without exposing the session id.
    Therapist-gated, same as the video download."""
    if fmt not in ("pdf", "docx"):
        abort(404)
    if not config.RECORDING_ENABLED:
        abort(404)
    row = SessionRecording.query.filter_by(download_token=token).first() if token else None
    if row is None:
        abort(404)
    _gate = _therapist_gate_or_login(row.session_id)
    if _gate is not None:
        return _gate
    log_event("transcript_downloaded", session_id=row.session_id,
              user_id=session.get("user_id"), format=fmt, via="recording_token")
    ts = db.session.get(TherapySession, row.session_id)
    if fmt == "pdf":
        return send_file(_transcript_pdf_buf(row.session_id), mimetype="application/pdf",
                         as_attachment=True, download_name=_download_name(ts, "transcript", "pdf"))
    return send_file(
        _transcript_docx_buf(row.session_id),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        as_attachment=True, download_name=_download_name(ts, "transcript", "docx"))


@app.route("/session/transcript/<token>/<fmt>")
def session_transcript_doc(token, fmt):
    """Token-keyed transcript download (PDF/Word) for a session that was NOT
    recorded, used by the end-session email so the link carries no session id.
    Therapist-gated, mirrors recording_download_doc."""
    if fmt not in ("pdf", "docx"):
        abort(404)
    ts = TherapySession.query.filter_by(download_token=token).first() if token else None
    if ts is None:
        abort(404)
    _gate = _therapist_gate_or_login(ts.id)
    if _gate is not None:
        return _gate
    log_event("transcript_downloaded", session_id=ts.id,
              user_id=session.get("user_id"), format=fmt, via="session_token")
    if fmt == "pdf":
        return send_file(_transcript_pdf_buf(ts.id), mimetype="application/pdf",
                         as_attachment=True, download_name=_download_name(ts, "transcript", "pdf"))
    return send_file(
        _transcript_docx_buf(ts.id),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        as_attachment=True, download_name=_download_name(ts, "transcript", "docx"))


# ---------------------------------------------------------------------------
# Download file naming — every emailed/downloaded file is prefixed with the
# therapist's chosen session name (slugified) or the session id.
# ---------------------------------------------------------------------------

# Path-/header-unsafe and control characters barred from a session friendly name.
_FRIENDLY_NAME_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _friendly_name_is_valid(name: str) -> bool:
    """A session friendly name may not contain path/header-unsafe or control
    characters, and must include at least one alphanumeric character (any
    language). Display-friendly punctuation, spaces and accents are allowed;
    the filename is slugified separately (see _session_file_prefix)."""
    if _FRIENDLY_NAME_BAD.search(name):
        return False
    return any(ch.isalnum() for ch in name)


def _session_file_prefix(ts) -> str:
    """Safe filename prefix for a session's downloads: the therapist's chosen
    friendly name (slugified) if set, else the session id."""
    name = (getattr(ts, "friendly_name", None) or "") if ts else ""
    fallback = (getattr(ts, "id", None) if ts else None) or "session"
    return filename_slug(name, fallback=fallback)


def _download_name(ts, kind: str, ext: str) -> str:
    """Build '<prefix>_<kind>_<YYYYMMDD>.<ext>' for an attachment/download."""
    date = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"{_session_file_prefix(ts)}_{kind}_{date}.{ext}"


def _ensure_session_token(ts) -> str:
    """Lazily mint the session's opaque download token (used in the end-session
    transcript email). Persisted so the link stays valid."""
    if not ts.download_token:
        ts.download_token = secrets.token_urlsafe(32)
        db.session.commit()
    return ts.download_token


def _session_email_content(ts):
    """Return (subject, plain, html) for the end-session transcript email — the
    transcript-only counterpart of _recording_email_content (no video)."""
    from html import escape as h
    _role = roles.role_of(_session_clinician(ts.id))
    _w = roles.words(_role)
    token    = ts.download_token
    pdf_url  = f"{config.PUBLIC_BASE_URL}/session/transcript/{token}/pdf"
    docx_url = f"{config.PUBLIC_BASE_URL}/session/transcript/{token}/docx"
    subject = "FamilyCareCam — your session transcript is ready"
    # A caregiver's session has a transcript only: no AI analysis and no ICD codes.
    _what = "Transcript" if _role == roles.CAREGIVER else "Transcript + AI analysis + ICD codes"
    _what_html = "Transcript" if _role == roles.CAREGIVER else "Transcript, AI analysis &amp; ICD codes"
    lead = ("Your session has ended. The transcript is ready to download." if _role == roles.CAREGIVER
            else "Your session has ended. The transcript, AI analysis and ICD codes are "
                 "ready to download.")
    _holder = ("the account that started this session" if _role == roles.CAREGIVER
               else f"this session's {_w['practitioner']}")
    sent_at = _sent_at_line()
    plain = (
        f"{lead}\n\n"
        f"Sign in as {_holder} to open these:\n"
        f"  • {_what} (PDF): {pdf_url}\n"
        f"  • {_what} (Word): {docx_url}\n\n"
        f"Only you, signed in as {_holder}, can open these links.\n"
        f"\n{sent_at}\n"
    )
    _link = "color:#2e7d32;text-decoration:none;font-weight:600;"
    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;">'
        '<h2 style="color:#2e7d32;">Your session transcript is ready</h2>'
        f'<p style="color:#212121;line-height:1.5;">{h(lead)}</p>'
        f'<p style="margin:6px 0;"><a href="{h(pdf_url)}" style="{_link}">📄 {_what_html} (PDF)</a></p>'
        f'<p style="margin:6px 0;"><a href="{h(docx_url)}" style="{_link}">📝 {_what_html} (Word)</a></p>'
        '<p style="color:#555;font-size:13px;margin-top:14px;">'
        f'Only you, signed in as {h(_holder)}, can open these links.</p>'
        f'<p style="color:#888;font-size:12px;margin-top:20px;">{h(sent_at)}</p>'
        "</div>"
    )
    return subject, plain, html_body


def _email_session_transcript(session_id) -> bool:
    """Email the owning clinician the end-session transcript links. Returns True on
    a successful send, False if skipped (no email/SMTP). Assumes an app context."""
    try:
        if not (config.FEEDBACK_SMTP_USER and config.FEEDBACK_SMTP_PASSWORD):
            return False
        ts = db.session.get(TherapySession, session_id)
        if ts is None:
            return False
        clinician = db.session.get(Clinician, ts.therapist_id) if ts.therapist_id else None
        email = getattr(clinician, "email", None)
        if not email:
            return False
        _ensure_session_token(ts)
        subject, plain, html_body = _session_email_content(ts)
        _send_email([email], subject, plain, html_body)
        return True
    except Exception:
        app.logger.warning("session transcript email failed (sid=%s)", session_id)
        return False


def _dispatch_session_transcript(session_id) -> None:
    """Send the end-session transcript email off the request path."""
    def _run():
        with app.app_context():
            _email_session_transcript(session_id)
    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------------------
# Routes — public-key authentication API
# ---------------------------------------------------------------------------

@app.route("/api/auth/register", methods=["POST"])
@limiter.limit("10 per hour")
def api_auth_register():
    data = request.get_json()
    if not data:
        return jsonify({"error": "Invalid request"}), 400

    public_key_b64 = (data.get("public_key") or "").strip()
    therapy_mode   = (data.get("therapy_mode") or "solo").strip()

    if not public_key_b64:
        return jsonify({"error": "public_key required"}), 400
    if therapy_mode not in ("solo", "couple", "group"):
        return jsonify({"error": "Invalid therapy_mode"}), 400
    try:
        base64.b64decode(public_key_b64, validate=True)
    except Exception:
        return jsonify({"error": "Invalid public_key encoding"}), 400

    # Registration only JOINS a clinician-led session that /session/join stashed as
    # pending_*. It never creates a new self-directed session (the sole creator is a
    # logged-in clinician via POST /therapist/start/<mode>).
    pending_couple = session.pop("pending_couple_session", None)
    pending_group  = session.pop("pending_group_session",  None)
    pending_solo   = session.pop("pending_solo_session",   None)
    joined_sid = pending_solo or pending_couple or pending_group
    if not joined_sid:
        return jsonify({"error": "No session to join"}), 400

    user_id = str(uuid.uuid4())
    db.session.add(User(id=user_id, therapy_mode=therapy_mode, public_key=public_key_b64))
    db.session.commit()
    session["user_id"] = user_id

    return jsonify({
        "user_id": user_id,
        "therapy_mode": therapy_mode,
        "session_id": joined_sid,
    }), 201


@app.route("/api/auth/challenge", methods=["POST"])
def api_auth_challenge():
    data = request.get_json()
    if not data:
        return jsonify({"error": "Invalid request"}), 400

    user_id = (data.get("user_id") or "").strip()
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404
    if not user.public_key:
        return jsonify({"error": "No public key registered for this user"}), 400

    nonce = secrets.token_hex(32)
    user.challenge = nonce
    user.challenge_expires_at = time.time() + 300   # 5-minute window
    db.session.commit()

    return jsonify({"challenge": nonce}), 200


@app.route("/api/auth/verify", methods=["POST"])
def api_auth_verify():
    data = request.get_json()
    if not data:
        return jsonify({"error": "Invalid request"}), 400

    user_id       = (data.get("user_id") or "").strip()
    signature_b64 = (data.get("signature") or "").strip()

    user = db.session.get(User, user_id)
    if not user:
        return jsonify({"error": "User not found"}), 404
    if not user.challenge or not user.challenge_expires_at:
        return jsonify({"error": "No active challenge"}), 401
    if time.time() > user.challenge_expires_at:
        user.challenge = None
        user.challenge_expires_at = None
        db.session.commit()
        return jsonify({"error": "Challenge expired"}), 401

    try:
        pub_key_bytes = base64.b64decode(user.public_key)
        public_key    = load_der_public_key(pub_key_bytes)
        sig_bytes     = base64.b64decode(signature_b64)
        public_key.verify(sig_bytes, user.challenge.encode("utf-8"), ECDSA(SHA256()))
    except (InvalidSignature, Exception):
        return jsonify({"error": "Invalid signature"}), 401

    user.challenge = None
    user.challenge_expires_at = None
    db.session.commit()

    session["user_id"] = user_id

    ts = TherapySession.query.filter_by(created_by=user_id, mode=user.therapy_mode).first()
    session_id = ts.id if ts else None

    return jsonify({
        "ok": True,
        "user_id": user_id,
        "therapy_mode": user.therapy_mode,
        "session_id": session_id,
    }), 200


# ---------------------------------------------------------------------------
# SocketIO Events
# ---------------------------------------------------------------------------

def _socket_user_id():
    """The authenticated identity for a SocketIO event, taken from the signed
    Flask session established at the socket handshake — NEVER from the event
    payload. Returns None for an unauthenticated socket (no session identity).

    Binding identity to the session (not `data["user_id"]`) is what stops a
    client from impersonating the therapist, spoofing message authorship, or
    driving therapist-only controls."""
    return session.get("user_id")


@socketio.on("connect")
def on_connect():
    """Refuse any socket whose handshake carries no authenticated session.

    Every event handler binds identity to the session, so an anonymous socket
    has no identity to act as — reject it up front. The room page only opens a
    socket after the HTTP entry has set session['user_id'], so this never blocks
    a legitimate participant."""
    if not session.get("user_id"):
        return False   # returning False makes Flask-SocketIO reject the connection


@socketio.on("join")
def on_join(data):
    try:
        session_id = data.get("session_id")
        user_id    = _socket_user_id()
        mode       = data.get("mode", "solo")
        if not user_id:
            emit("error", {"message": "Please sign in and rejoin the session."})
            return

        ts = db.session.get(TherapySession, session_id)
        therapist_id = ts.therapist_id if ts else None
        eff_mode = ts.mode if (ts and ts.mode) else mode
        # Remember the clinician early (before any waiting-room early return) so the
        # send_message guard and presence checks always know this is therapist-led.
        if therapist_id:
            session_therapist_id[session_id] = therapist_id

        # Admission gate: a client must have cleared the SAME consent + licensure
        # gates the HTTP room render enforces. Closes the socket bypass where a
        # client turned away at the gate still emits 'join' and receives the
        # transcript history. The clinician leading the session is never gated.
        is_therapist = bool(therapist_id and user_id == therapist_id)
        if not is_therapist and not _may_enter_room(session_id, user_id):
            emit("error", {"message":
                 "You're not admitted to this session yet. Please refresh."})
            return

        # Hard capacity gate: reject a client that would exceed the mode's cap
        # (solo=1, couple=2, group=unlimited). The therapist is never blocked. This is
        # the AUTHORITY (checked with live presence at join time, not the stale HTTP
        # render) — a dedicated `session_full` event sends the client to the
        # acknowledgement modal rather than an inline error.
        if _session_is_full(session_id, eff_mode, user_id, therapist_id):
            cap = _MODE_CLIENT_CAP.get(eff_mode)
            emit("session_full", {
                "cap": cap,
                "message": "This session is full — it allows up to %d participant%s."
                           % (cap, "" if cap == 1 else "s"),
            })
            return

        # Waiting room: a client may not be in a live therapist-led session unless
        # the clinician is present. Presence is the DB heartbeat (not socket state),
        # so it survives restarts and doesn't flap on reconnects. Held clients are
        # admitted via 'session_open' once the therapist is seen again.
        if therapist_id and user_id != therapist_id \
                and not _therapist_present(session_id):
            join_room(session_id)                       # so they receive 'session_open'
            sid_to_user[request.sid]    = user_id
            sid_to_session[request.sid] = session_id
            session_waiting[session_id].add(user_id)
            _record_participation(session_id, user_id)  # still counts for "my sessions"
            emit("waiting_room",
                 {"message": "Please wait — your clinician will start the session."})
            return

        # Self-recovery: a client whose page is showing the waiting room re-tries
        # join with `from_waiting` every few seconds. If we reach here the gate
        # passed (the clinician is now present), so tell that page to reload into
        # the live session — no manual refresh. (Covers a deploy/restart that wiped
        # in-memory presence, or a missed session_open.)
        if user_id != therapist_id and data.get("from_waiting"):
            session_waiting.get(session_id, set()).discard(user_id)
            emit("session_open", {})
            return

        join_room(session_id)
        room_mode[session_id] = mode

        # Track presence
        room_participants[session_id].add(user_id)
        sid_to_user[request.sid]    = user_id
        sid_to_session[request.sid] = session_id

        # Durable participation link (so "my sessions" finds it even if the
        # participant never sends a message).
        _record_participation(session_id, user_id)

        # Therapist co-pilot: if this session is therapist-led, remember who the
        # therapist is and — when the joiner IS the therapist — add them to the
        # private console room. Clients are never added to this room, so the
        # suggestion cards emitted there can never reach them. (ts loaded above.)
        is_therapist_led = bool(ts and ts.therapist_id)
        if is_therapist_led:
            session_therapist_id[session_id] = ts.therapist_id
            if user_id == ts.therapist_id:
                _mark_therapist_seen(session_id)   # presence is immediate on arrival
                join_room(_therapist_room(session_id))
                emit("console_init", {"mode": mode})
                # Replay any stored cards so the console shows full history, not
                # just whatever arrived live since this connection opened.
                _emit_card_history(session_id)
                # The clinician has arrived — admit anyone in the waiting room.
                # include_self=False so the therapist's own page doesn't reload.
                if session_waiting.get(session_id):
                    session_waiting.pop(session_id, None)
                    emit("session_open", {}, to=session_id, include_self=False)

        # Assign join position (used for default display names)
        joined = session_joined_users.setdefault(session_id, [])
        if user_id not in joined:
            joined.append(user_id)
        join_position = joined.index(user_id) + 1
        # The person leading the session is named for what they ARE, so their role is
        # clear to everyone; clients keep the mode-based name. A caregiver monitoring
        # a baby was labelled "Therapist" on the video tile, which is simply wrong.
        # Uses the role's own word (roles.WORDING), so a role added later is named
        # correctly without touching this.
        if therapist_id and user_id == therapist_id:
            default_name = roles.words(
                roles.role_of(_session_clinician(session_id)))["practitioner"].capitalize()
        else:
            default_name = _default_display_name(mode, join_position)

        messages = (
            ChatMessage.query
            .filter_by(session_id=session_id)
            .order_by(ChatMessage.timestamp.asc())
            .all()
        )
        _restore_display_names(session_id)   # rehydrate persisted names (post-restart)
        current_display_name = session_display_names.get(session_id, {}).get(user_id)
        emit("history", {
            "messages": [m.to_dict() for m in messages],
            "join_position": join_position,
            "default_name": default_name,
            "current_display_name": current_display_name,
        })
        emit("participant_list",
             {"participants": list(room_participants[session_id])},
             to=session_id)
        emit("participant_joined", {"user_id": user_id}, to=session_id)

        # If a recording is in progress/requested, a newcomer must consent too —
        # prompt them, and re-evaluate (an unconsented newcomer pauses recording).
        if session_recording_requested.get(session_id):
            emit("recording_consent_prompt", {"requested_by": "Therapist"})
            _evaluate_recording(session_id)
        _emit_recording_state(session_id)

        # Sync the shared session friendly name to this newcomer (silent — no popup).
        _fn = (ts.friendly_name if ts else None) or session_friendly_name.get(session_id)
        if _fn:
            emit("friendly_name_set", {"name": _fn, "silent": True})
    except Exception as e:
        app.logger.error("on_join error: %s", type(e).__name__)
        emit("error", {"message": "Failed to join session. Please refresh."})


def _user_still_connected(user_id, session_id) -> bool:
    """True if any live socket still maps this user to this session."""
    return any(
        sid_to_user.get(s) == user_id and sid_to_session.get(s) == session_id
        for s in list(sid_to_session)
    )


@socketio.on("disconnect")
def on_disconnect():
    user_id    = sid_to_user.pop(request.sid, None)
    session_id = sid_to_session.pop(request.sid, None)
    if user_id and session_id:
        # Another device/tab of the same person is still connected: they have not
        # left. Only the LAST connection closing counts as leaving.
        if _user_still_connected(user_id, session_id):
            return
        room_participants[session_id].discard(user_id)
        session_waiting.get(session_id, set()).discard(user_id)
        # session_display_names is intentionally NOT cleared on disconnect.
        # Socket.IO long-polling causes frequent disconnect/reconnect cycles;
        # clearing the name here causes the display name modal to re-appear
        # on every reconnect. session_taken_names permanently blocks reuse,
        # so keeping session_display_names across reconnects is safe.
        emit("participant_left",
             {"user_id": user_id},
             to=session_id)
        emit("participant_list",
             {"participants": list(room_participants[session_id])},
             to=session_id)
        # Drop their consent and re-evaluate: if the person who was blocking
        # recording just left, the remaining all-consenting participants resume.
        session_recording_consent.get(session_id, {}).pop(user_id, None)
        _evaluate_recording(session_id)
        _emit_recording_state(session_id)


@socketio.on("send_message")
def on_send_message(data):
    try:
        session_id = data.get("session_id")
        user_id    = _socket_user_id()
        text       = data.get("text", "").strip()

        if not user_id:
            return
        if not text:
            return
        if len(text) > _MAX_MSG_LEN:
            emit("error", {"message": (
                f"Your message is too long ({len(text):,} characters). "
                f"Please keep it under {_MAX_MSG_LEN:,} characters."
            )})
            return
        if not _check_rate_limit(user_id):
            emit("rate_limited", {"message": "You're sending messages too quickly. Please slow down."})
            return

        now  = datetime.now(timezone.utc)
        mode = room_mode.get(session_id, "solo")

        # ---- Therapist-led sessions: the AI never replies to the room. It acts
        # as a private co-pilot, emitting suggestion cards to the therapist only.
        therapist_id = session_therapist_id.get(session_id)
        if therapist_id is not None:
            # No client-only conversation: drop a client's message if the clinician
            # is not currently present (heartbeat-based, same rule as the gate).
            if user_id != therapist_id and not _therapist_present(session_id):
                emit("waiting_room",
                     {"message": "Please wait — your clinician isn't in the session yet."})
                return
            display_name = session_display_names.get(session_id, {}).get(user_id)
            user_msg = ChatMessage(
                session_id=session_id, user_id=user_id, text=text,
                timestamp=now, display_name=display_name,
            )
            db.session.add(user_msg)
            db.session.add(Exercise(
                user_id=user_id, type="realtime_chat", mode=mode, timestamp=now,
            ))
            db.session.commit()

            # The conversation itself is shared with everyone in the room.
            # `id` lets the therapist console highlight the source message a
            # co-pilot card was triggered by.
            emit("new_message",
                 {"id": user_msg.id, "user_id": user_id, "text": text,
                  "display_name": display_name,
                  "timestamp": now.strftime("%Y-%m-%d %H:%M:%S")},
                 to=session_id)
            log_event("message_sent", session_id=session_id, user_id=user_id,
                      mode=mode, message_length=len(text))

            # Every utterance drives the co-pilot — including the therapist's own,
            # so they get feedback on their interventions, not just the client's words.
            if user_id != therapist_id:
                # CLIENT spoke. The clinician is present and leads the session; the
                # AI never addresses the client. On crisis language we log it and
                # alert the therapist with a keyword RISK card (via _run_copilot's
                # trigger_text below). We do NOT post a message to the transcript —
                # the client does not see the transcript, so it would reach no one.
                if detect_crisis(text):
                    session_crisis_seen.add(session_id)
                    session_crisis_ack.discard(session_id)   # NEW crisis re-arms flagging
                    log_event("crisis_detected", session_id=session_id, user_id=user_id,
                              layer="keyword", recipient="therapist")
                _run_copilot(session_id, mode, trigger_text=text, trigger_user_id=user_id,
                             trigger_msg_id=user_msg.id)
            else:
                # THERAPIST spoke. Reflect on the intervention too. No client crisis
                # net and no keyword risk card from the therapist's own words.
                _run_copilot(session_id, mode, trigger_text=None, trigger_user_id=user_id,
                             trigger_msg_id=user_msg.id)
            return
    except Exception as e:
        app.logger.error("on_send_message error: %s", type(e).__name__)
        db.session.rollback()
        emit("error", {"message": "Failed to send message. Please try again."})


@socketio.on("therapist_note")
def on_therapist_note(data):
    """Private note from the therapist that steers the co-pilot.

    The note is NOT broadcast to clients. It is appended to the co-pilot context
    and triggers a fresh round of suggestion cards. Rejected unless the sender is
    the session's therapist.
    """
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    text       = (data.get("text") or "").strip()
    if not user_id or not text:
        return
    therapist_id = session_therapist_id.get(session_id)
    if therapist_id is None or user_id != therapist_id:
        return   # only the session therapist may add notes
    if len(text) > _MAX_MSG_LEN:
        return

    notes = session_therapist_notes.setdefault(session_id, [])
    notes.append(text)
    del notes[:-20]   # keep the most recent notes only
    # Deterministic crisis stand-down: if a safety concern was flagged this
    # session and the therapist now says they handled it / to stop raising it,
    # mark the session acknowledged so the co-pilot stops re-surfacing it.
    if session_id in session_crisis_seen and copilot.detect_crisis_ack(text):
        session_crisis_ack.add(session_id)
        log_event("crisis_acknowledged_by_therapist", session_id=session_id, user_id=user_id)
    # The note still steers the suggestion cards (existing behaviour)...
    _run_copilot(session_id, room_mode.get(session_id, "solo"), trigger_text=None,
                 trigger_user_id=user_id)
    # ...and the co-pilot now also replies to the therapist directly.
    _answer_therapist_note(session_id, user_id, text)


@socketio.on("copilot_cadence")
def on_copilot_cadence(data):
    """Therapist sets how chatty the co-pilot is LIVE: more / less / stop. Alerts
    are still always saved to the record (see _run_copilot). Therapist-only."""
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    mode       = (data.get("mode") or "").lower()
    if not user_id or mode not in ("more", "less", "stop"):
        return
    if session_therapist_id.get(session_id) != user_id:
        return   # only the session therapist may change the cadence
    session_copilot_cadence[session_id] = mode
    session_copilot_emit_counter[session_id] = 0
    log_event("copilot_cadence_set", session_id=session_id, user_id=user_id, mode=mode)
    emit("copilot_cadence_set", {"mode": mode})   # back to the therapist console


@socketio.on("set_display_name")
def on_set_display_name(data):
    """First-time display name assignment for couple/group participants.

    The client emits this after the name prompt modal is confirmed.
    On success emits name_set back to the caller.
    On conflict emits name_error back to the caller only.
    """
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    name       = data.get("display_name", "").strip()

    if not user_id:
        return
    if not name or len(name) > 40:
        emit("name_error", {"message": "Display name must be between 1 and 40 characters."})
        return

    if _is_name_taken(session_id, user_id, name):
        emit("name_error", {"message": f"'{name}' is already taken in this session. Please choose another."})
        return

    old_name = session_display_names.get(session_id, {}).get(user_id, "")
    _claim_display_name(session_id, user_id, name)
    emit("name_set", {"user_id": user_id, "display_name": name})   # caller: close modal + own banner
    # Tell everyone else, using the SAME event the rename flow uses (every client
    # already handles it) so this user's chat bubbles + video tile relabel for them.
    emit("name_changed", {"user_id": user_id, "old_name": old_name, "new_name": name},
         to=session_id, include_self=False)


@socketio.on("rename")
def on_rename(data):
    """Rename a display name mid-session.

    On success emits name_changed to the entire room (so all bubbles update).
    On conflict emits name_error back to the caller only.
    """
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    new_name   = data.get("new_name", "").strip()

    if not user_id:
        return
    if not new_name or len(new_name) > 40:
        emit("name_error", {"message": "Display name must be between 1 and 40 characters."})
        return

    old_name = session_display_names.get(session_id, {}).get(user_id, "")

    # No-op if same name (case-insensitive)
    if new_name.lower() == old_name.lower():
        emit("name_set", {"user_id": user_id, "display_name": new_name})
        return

    if _is_name_taken(session_id, user_id, new_name):
        emit("name_error", {"message": f"'{new_name}' is already taken in this session. Please choose another."})
        return

    _claim_display_name(session_id, user_id, new_name)
    # old_name stays in taken_names — it can never be reclaimed
    emit("name_changed", {"user_id": user_id, "old_name": old_name, "new_name": new_name}, to=session_id)


# ---------------------------------------------------------------------------
# Phase 4 — recording consent (all-party, reactive). Recording runs ONLY while
# every current participant consents; it stops the instant anyone declines,
# withdraws, or an unconsented participant is present — and resumes when all
# consent again. The clinician initiates; the AI/egress never records silently.
# ---------------------------------------------------------------------------

def _recording_state(session_id: str) -> dict:
    participants = list(room_participants.get(session_id, set()))
    consent = session_recording_consent.get(session_id, {})
    return {
        "requested": bool(session_recording_requested.get(session_id)),
        "active": bool(session_recording_active.get(session_id)),
        "awaiting": [u for u in participants if consent.get(u) is not True],
    }


def _emit_recording_state(session_id: str) -> None:
    socketio.emit("recording_state", _recording_state(session_id), to=session_id)


def _evaluate_recording(session_id: str) -> None:
    """Start/stop egress to match the live consent state. Records only while every
    current participant consents; never raises into the caller."""
    try:
        requested = bool(session_recording_requested.get(session_id))
        participants = set(room_participants.get(session_id, set()))
        consent = session_recording_consent.get(session_id, {})
        all_consent = bool(participants) and all(consent.get(u) is True for u in participants)
        active_id = session_recording_active.get(session_id)
        # Entitlement is the ultimate guard: recording never starts unless the
        # session's clinician holds the Premium plan (a no-op while billing is off).
        entitled = _has_recording(_session_clinician(session_id))

        if requested and all_consent and entitled and not active_id:
            session_recording_active[session_id] = -1   # pending — blocks re-entry
            now = datetime.now(timezone.utc)
            filepath = f"{session_id}/{now.strftime('%Y%m%dT%H%M%SZ')}.mp4"
            egress_id = recording.start_recording(session_id, filepath)
            row = SessionRecording(
                session_id=session_id, egress_id=egress_id, gcs_object=filepath,
                status="active" if egress_id else "failed",
                started_by=session_therapist_id.get(session_id), started_at=now,
                download_token=secrets.token_urlsafe(32),
            )
            db.session.add(row)
            db.session.commit()
            session_recording_active[session_id] = row.id if egress_id else None
            if egress_id:
                log_event("recording_started", session_id=session_id,
                          user_id=session_therapist_id.get(session_id), trigger="all_consented")
        elif active_id and active_id != -1 and (not requested or not all_consent):
            row = db.session.get(SessionRecording, active_id)
            if row and row.egress_id:
                recording.stop_recording(row.egress_id)
                row.status = "stopped"
                row.stopped_at = datetime.now(timezone.utc)
                db.session.commit()
                _finalize_stopped_recording(row)   # stamp retention + email the link
                _charge_recording_hours(row)       # metered roles only
            session_recording_active[session_id] = None
            log_event("recording_stopped", session_id=session_id,
                      user_id=session_therapist_id.get(session_id),
                      trigger="stopped_or_consent_withdrawn")
    except Exception as e:
        db.session.rollback()
        app.logger.error("recording evaluate error: %s", type(e).__name__)


@socketio.on("recording_request")
def on_recording_request(data):
    """Clinician asks to record — everyone is then prompted to consent."""
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    if not config.RECORDING_ENABLED:
        emit("recording_unavailable", {"message": "Recording is not available for this service."})
        return
    if not user_id or session_therapist_id.get(session_id) != user_id:
        return   # only the session's clinician may start recording
    # These two name the billing page, so they carry a link to it. Without one the
    # message told the clinician what was wrong and left them stuck: the room hides
    # the nav on purpose, so there is no way to reach billing from here. The link
    # opens in a new tab — navigating away would drop the call.
    #
    # Only ever sent back to the clinician who pressed the button (a bare emit
    # replies to the caller), and only that session's clinician can get this far,
    # so no client ever sees an upgrade prompt during their own session.
    _clin = _session_clinician(session_id)
    if not _has_recording(_clin):
        emit("recording_unavailable",
             {"message": "Recording is a Premium-plan feature.",
              "action": {"text": "See Pricing", "url": "/pricing"}})
        return
    if not _has_recording_time(_clin):
        emit("recording_unavailable",
             {"message": "You have used all your recording hours.",
              "action": {"text": "Add 40 more for $9.99 on the Pricing page",
                         "url": "/pricing"}})
        return
    if _needs_record_authorisation(session_id):
        emit("recording_unavailable",
             {"message": "Confirm you are authorised to record this person first."})
        return
    session_recording_requested[session_id] = True
    session_recording_consent[session_id][user_id] = True   # the clinician consents by requesting
    emit("recording_consent_prompt", {"requested_by": "Therapist"}, to=session_id)
    _evaluate_recording(session_id)
    _emit_recording_state(session_id)


@socketio.on("recording_consent")
def on_recording_consent(data):
    """A participant grants or withdraws consent (can change at any time)."""
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    if not user_id or user_id not in room_participants.get(session_id, set()):
        return
    session_recording_consent[session_id][user_id] = bool(data.get("consent"))
    _evaluate_recording(session_id)
    _emit_recording_state(session_id)


@socketio.on("recording_cancel")
def on_recording_cancel(data):
    """Clinician turns recording off entirely (stops it and clears the request)."""
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    if not user_id or session_therapist_id.get(session_id) != user_id:
        return
    session_recording_requested[session_id] = False
    _evaluate_recording(session_id)
    _emit_recording_state(session_id)


def _finish_session(session_id: str, user_id: str, trigger: str) -> None:
    """Shared end-of-session work after the caller has verified the clinician:
    log it, stop any recording, and email the session record exactly once. The
    caller handles client notification (it differs by socket vs HTTP)."""
    log_event("session_ended", session_id=session_id, user_id=user_id, trigger=trigger)
    try:
        # Stop an active recording (no email here — the email is sent once, below).
        active = session_recording_active.get(session_id)
        if config.RECORDING_ENABLED and active and active != -1:
            session_recording_requested[session_id] = False
            _evaluate_recording(session_id)
            _emit_recording_state(session_id)
        # Email exactly once, only on end: the recording (video + PDF/Word) if one
        # was made this session, otherwise the transcript-only PDF/Word.
        rec = None
        if config.RECORDING_ENABLED:
            rec = (SessionRecording.query
                   .filter_by(session_id=session_id, status="stopped")
                   .order_by(SessionRecording.id.desc()).first())
        if rec is not None:
            _dispatch_recording_ready(rec.id)
        else:
            _dispatch_session_transcript(session_id)
    except Exception:
        app.logger.warning("end_session post-steps failed (sid=%s)", session_id)


@app.route("/session/<session_id>/end", methods=["POST"])
def end_session_http(session_id):
    """End the session via a plain HTML form POST — reaches the server directly,
    with NO dependency on JavaScript, the live socket, or the service-worker cache
    (the service worker ignores non-GET requests). Cookie-authenticated. Notifies
    clients over their sockets, stops recording, and emails the clinician."""
    ts = _is_session_therapist(session_id)
    if ts is None:
        abort(403)
    # Notify clients over their live sockets (receiving works fine).
    socketio.emit("session_ended", {"by": "Therapist"}, to=session_id)
    _finish_session(session_id, session.get("user_id"), "therapist_http")
    # Land the therapist on a lasting "Session ended" confirmation (mirrors the
    # clients' popup) instead of bouncing straight to the dashboard.
    return redirect(url_for("session_ended_page"))


@app.route("/session-ended")
def session_ended_page():
    """Lasting confirmation shown to the therapist after they end a session. Static
    (no session data); it auto-returns to the dashboard after 5 minutes."""
    if not _current_clinician_id():
        return redirect(url_for("login"))
    return render_template("session_ended.html")


def _friendly_name_owner(name: str):
    """session_id that currently owns this friendly name (case-insensitive), or None."""
    if not name:
        return None
    row = (TherapySession.query
           .filter(TherapySession.friendly_name_key == friendly_name_key(name))
           .first())
    return row.id if row else None


def _suggest_friendly_name(base: str) -> str:
    """First available 'baseN' (base1, base2, …) so the suggestion is never taken."""
    base = (base or "session")[:55]
    for n in range(1, 1000):
        cand = f"{base}{n}"
        if _friendly_name_owner(cand) is None:
            return cand
    return f"{base}{secrets.token_hex(3)}"


@socketio.on("set_friendly_name")
def on_set_friendly_name(data):
    """Clinician sets the shared session friendly name. It must be UNIQUE across
    sessions; on a collision the app SUGGESTS a bumped name (it does not auto-apply
    — the therapist accepts it or picks another). Persisted on the session row so a
    participant can rejoin by it. Therapist-only."""
    session_id = data.get("session_id", "")
    user_id    = _socket_user_id()
    if not user_id or session_therapist_id.get(session_id) != user_id:
        return
    name = (data.get("name") or "").strip()[:60]
    if name and not _friendly_name_is_valid(name):
        emit("friendly_name_invalid", {"message":
             'A name can\'t contain \\ / : * ? " < > | and must include a letter or number.'})
        return
    ts = db.session.get(TherapySession, session_id)
    if ts is None:
        return
    if name:
        owner = _friendly_name_owner(name)
        if owner is not None and owner != session_id:
            emit("friendly_name_taken", {"name": name, "suggestion": _suggest_friendly_name(name)})
            return
    try:
        ts.friendly_name = name or None
        ts.friendly_name_key = friendly_name_key(name) if name else None
        db.session.commit()
    except Exception:
        db.session.rollback()
        emit("friendly_name_taken", {"name": name, "suggestion": _suggest_friendly_name(name)})
        return
    session_friendly_name[session_id] = name
    log_event("friendly_name_set", session_id=session_id, user_id=user_id)
    emit("friendly_name_set", {"name": name, "by": "Therapist"}, to=session_id)


# ---------------------------------------------------------------------------
# OAuth login routes — defined in routes_oauth.py, attached here with their
# ORIGINAL endpoint names (login, oauth_login, oauth_callback, logout,
# client_login, client_oauth_login, client_oauth_callback) so every url_for /
# template link is unchanged. Registered at the bottom because the route bodies
# use this module's shared OAuth plumbing (oauth, _oauth_start, …) at request
# time.
# ---------------------------------------------------------------------------
import routes_oauth
routes_oauth.register_oauth_routes(app)

# Billing routes — same pattern: defined in routes_billing.py, attached here with
# their original endpoint names (pricing_page, billing_checkout, billing_portal,
# stripe_webhook). The Stripe logic stays in billing.py.
import routes_billing
routes_billing.register_billing_routes(app)

# Admin comp-access console — same pattern. Unreachable (404) unless ADMIN_EMAILS
# is configured AND the caller is signed in as one of those addresses AND they
# have passed the 2-of-3 challenge.
import routes_admin
routes_admin.register_admin_routes(app)

# SMART on FHIR launch out of an EHR (Epic, Oracle Health) — same pattern. Both
# routes 404 unless EHR_ENABLED is on, so this is invisible in production until it
# is switched on deliberately. Phase 1 stores nothing: no patient identifier
# reaches the database.
import routes_ehr
routes_ehr.register_ehr_routes(app)


if __name__ == "__main__":
    _debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"

    _cert = os.path.join(os.path.dirname(__file__), "certs", "cert.pem")
    _key  = os.path.join(os.path.dirname(__file__), "certs", "key.pem")
    _ssl  = (_cert, _key) if os.path.exists(_cert) and os.path.exists(_key) else None
    if _ssl:
        app.logger.info("TLS enabled — https://localhost:5001  |  https://192.168.1.88:5001")
    else:
        app.logger.warning("certs/cert.pem or key.pem not found — running without TLS")

    socketio.run(app, debug=_debug, use_reloader=False, host="0.0.0.0", port=5001,
                 ssl_context=_ssl)
