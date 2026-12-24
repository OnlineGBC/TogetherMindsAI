"""
tests/test_auth_oauth.py
------------------------
Clinician OAuth login (Google / Microsoft) and the logged-in therapist-start flow:
  - Clinician account is unique per (provider, subject)
  - /therapist and /therapist/start/<mode> require login
  - starting a session creates a clinician-owned session with clinical-record retention
  - the owning clinician can access the session transcript
  - the OAuth callback (mocked) creates the account and logs in
"""
import os
import sys
import uuid
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest
from unittest.mock import patch, MagicMock
from datetime import datetime, timezone
from urllib.parse import unquote
from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlalchemy.exc import IntegrityError

os.environ["TESTING"] = "1"
os.environ.setdefault("SECRET_KEY", "test-secret-oauth")
os.environ.setdefault("CORS_ALLOWED_ORIGINS", "http://localhost:5001")
os.environ["FIELD_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

import TogetherMindsAI as tm
from TogetherMindsAI import app, socketio
from models import db, Clinician, ClientAccount, ChatMessage, TherapySession, SessionParticipant, SessionStateCert, init_encryption
from tests.socket_utils import authed_socket, certify_state

init_encryption(os.environ["FIELD_ENCRYPTION_KEY"])


@pytest.fixture
def client():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    db._app_engines[app] = {None: eng}
    app.config["TESTING"] = True
    with app.app_context():
        db.create_all()
        with app.test_client() as c:
            yield c
        db.session.remove()
        db.drop_all()


def test_clinician_unique_provider_subject(client):
    db.session.add(Clinician(id="a", provider="google", provider_subject="sub1",
                             created_at=datetime.now(timezone.utc)))
    db.session.commit()
    db.session.add(Clinician(id="b", provider="google", provider_subject="sub1",
                             created_at=datetime.now(timezone.utc)))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_therapist_page_requires_login(client):
    rv = client.get("/therapist")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


def test_start_requires_login(client):
    rv = client.post("/therapist/start/solo")
    assert rv.status_code == 302
    assert "/login" in rv.headers["Location"]


def test_start_creates_clinician_owned_session_with_clinical_retention(client):
    cid = "clin-1"
    with client.session_transaction() as s:
        s["clinician_id"] = cid
        s["user_id"] = cid

    rv = client.post("/therapist/start/solo")
    assert rv.status_code == 302
    loc = rv.headers["Location"]
    assert "/therapy/solo/" in loc

    sid = unquote(loc.rsplit("/", 1)[-1])
    ts = db.session.get(TherapySession, sid)
    assert ts is not None
    assert ts.therapist_id == cid
    assert ts.created_by == cid
    # Clinical-record retention (~6 years), not the 30-day consumer purge.
    assert (ts.retention_expires_at - ts.created_at).days > 2000


def test_owning_clinician_can_access_transcript(client):
    cid = "clin-2"
    sid = tm.generate_session_id()
    db.session.add(TherapySession(
        id=sid, mode="solo", created_by=cid,
        created_at=datetime.now(timezone.utc), therapist_id=cid,
    ))
    db.session.commit()
    assert tm._user_can_access_session(sid, cid) is True
    assert tm._user_can_access_session(sid, "a-different-user") is False


def test_oauth_callback_creates_clinician_and_logs_in(client):
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "subj-xyz"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        rv = client.get("/auth/google/callback")

    assert rv.status_code == 302
    assert "/therapist" in rv.headers["Location"]

    clin = Clinician.query.filter_by(provider="google", provider_subject="subj-xyz").first()
    assert clin is not None
    with client.session_transaction() as s:
        assert s.get("clinician_id") == clin.id
        assert s.get("user_id") == clin.id


def test_failed_callback_logs_why_the_saved_state_was_missing(client, caplog):
    """A state mismatch must leave a diagnostic line saying whether the browser
    sent a session cookie and held any saved state — and never print the state."""
    fake_client = MagicMock()
    fake_client.authorize_access_token.side_effect = Exception("mismatching_state")
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        with caplog.at_level("ERROR"):
            rv = client.get("/auth/google/callback?state=SECRETSTATE123&code=x")
    assert rv.status_code == 302 and "/login" in rv.headers["Location"]
    diag = [r.getMessage() for r in caplog.records if "OAUTH-DIAG" in r.getMessage()]
    assert len(diag) == 1
    assert "provider=google" in diag[0]
    assert "cookie_sent=False" in diag[0]
    assert "saved_states=0" in diag[0]
    assert "state_in_session=False" in diag[0]
    assert "SECRETSTATE123" not in diag[0]


def test_oauth_callback_existing_clinician_reused(client):
    existing = Clinician(id="existing-id", provider="microsoft", provider_subject="ms-1",
                         created_at=datetime.now(timezone.utc))
    db.session.add(existing)
    db.session.commit()

    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "ms-1"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/auth/microsoft/callback")

    # No duplicate account created; the same id is reused.
    assert Clinician.query.filter_by(provider="microsoft", provider_subject="ms-1").count() == 1
    with client.session_transaction() as s:
        assert s.get("clinician_id") == "existing-id"


def test_oauth_callback_captures_clinician_email(client):
    """Phase 4 Step 3: the clinician's email claim is captured (encrypted) so we
    can send them their own recording links + retention notices."""
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {
        "userinfo": {"sub": "subj-email", "email": "Dr.Smith@Example.com"}
    }
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/auth/google/callback")

    clin = Clinician.query.filter_by(provider="google", provider_subject="subj-email").first()
    assert clin is not None
    assert clin.email == "dr.smith@example.com"   # normalised to lower-case


def test_oauth_callback_backfills_email_for_existing_clinician(client):
    existing = Clinician(id="existing-2", provider="google", provider_subject="g-2",
                         created_at=datetime.now(timezone.utc))
    db.session.add(existing)
    db.session.commit()
    assert existing.email is None

    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {
        "userinfo": {"sub": "g-2", "email": "back@fill.com"}
    }
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/auth/google/callback")

    refreshed = db.session.get(Clinician, "existing-2")
    assert refreshed.email == "back@fill.com"


# ---------------------------------------------------------------------------
# Microsoft multi-tenant issuer validation
# ---------------------------------------------------------------------------

def test_ms_issuer_accepts_tenant_substituted_issuer():
    """Regression: Azure 'common' returns a real per-tenant issuer; the default
    Authlib check (iss == templated metadata issuer) rejected every Microsoft
    sign-in. The validator must accept the issuer that matches the token's tid."""
    tid = "9188040d-6c67-4c5b-b112-36a304b66dad"
    claims = {"tid": tid}
    good = f"https://login.microsoftonline.com/{tid}/v2.0"
    assert tm._validate_ms_issuer(claims, good) is True


def test_ms_issuer_rejects_mismatched_tenant():
    claims = {"tid": "11111111-1111-1111-1111-111111111111"}
    wrong = "https://login.microsoftonline.com/22222222-2222-2222-2222-222222222222/v2.0"
    assert tm._validate_ms_issuer(claims, wrong) is False


def test_ms_issuer_without_tid_accepts_well_formed_tenant_issuer():
    good = "https://login.microsoftonline.com/72f988bf-86f1-41af-91ab-2d7cd011db47/v2.0"
    assert tm._validate_ms_issuer({}, good) is True
    assert tm._validate_ms_issuer({}, "https://evil.example.com/x/v2.0") is False
    assert tm._validate_ms_issuer({}, "") is False


def test_callback_passes_iss_validator_for_microsoft_only(client):
    """The Microsoft callback must pass the custom iss validator to
    authorize_access_token; the Google callback must not."""
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "subj-ms"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/auth/microsoft/callback")
    ms_kwargs = fake_client.authorize_access_token.call_args.kwargs
    assert "claims_options" in ms_kwargs
    assert callable(ms_kwargs["claims_options"]["iss"]["validate"])

    fake_client.reset_mock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "subj-g"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/auth/google/callback")
    assert "claims_options" not in fake_client.authorize_access_token.call_args.kwargs


# ---------------------------------------------------------------------------
# Optional client login — separate account type, find your own past sessions
# ---------------------------------------------------------------------------

def test_client_account_unique_provider_subject(client):
    db.session.add(ClientAccount(id="a", provider="google", provider_subject="csub1",
                                 created_at=datetime.now(timezone.utc)))
    db.session.commit()
    db.session.add(ClientAccount(id="b", provider="google", provider_subject="csub1",
                                 created_at=datetime.now(timezone.utc)))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_client_callback_creates_client_account_not_clinician(client):
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "csub-xyz"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        rv = client.get("/client/auth/google/callback")

    assert rv.status_code == 302
    assert "/me/sessions" in rv.headers["Location"]

    acct = ClientAccount.query.filter_by(provider="google", provider_subject="csub-xyz").first()
    assert acct is not None
    # A client sign-in must NOT mint a clinician account.
    assert Clinician.query.filter_by(provider="google", provider_subject="csub-xyz").first() is None
    with client.session_transaction() as s:
        assert s.get("client_account_id") == acct.id
        assert s.get("user_id") == acct.id
        assert s.get("clinician_id") is None


def test_client_callback_existing_account_reused(client):
    existing = ClientAccount(id="existing-client", provider="microsoft", provider_subject="cms-1",
                             created_at=datetime.now(timezone.utc))
    db.session.add(existing)
    db.session.commit()

    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "cms-1"}}
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        client.get("/client/auth/microsoft/callback")

    assert ClientAccount.query.filter_by(provider="microsoft", provider_subject="cms-1").count() == 1
    with client.session_transaction() as s:
        assert s.get("client_account_id") == "existing-client"


def test_my_sessions_requires_login(client):
    rv = client.get("/me/sessions")
    assert rv.status_code == 302
    assert "/client/login" in rv.headers["Location"]


def test_my_sessions_lists_only_own_participated_sessions(client):
    account_id = "client-77"
    # A session the client took part in (has a message), and one they did not.
    mine = TherapySession(id="SESS-MINE", mode="couple", created_by="therapist-1",
                          created_at=datetime.now(timezone.utc), therapist_id="therapist-1")
    other = TherapySession(id="SESS-OTHER", mode="couple", created_by="therapist-1",
                           created_at=datetime.now(timezone.utc), therapist_id="therapist-1")
    db.session.add_all([mine, other])
    db.session.add(ChatMessage(session_id="SESS-MINE", user_id=account_id,
                               display_name="Partner1", text="hello"))
    db.session.add(ChatMessage(session_id="SESS-OTHER", user_id="someone-else",
                               display_name="Partner2", text="not mine"))
    db.session.commit()

    with client.session_transaction() as s:
        s["client_account_id"] = account_id
        s["user_id"] = account_id

    rv = client.get("/me/sessions")
    assert rv.status_code == 200
    body = rv.data.decode()
    assert "SESS-MINE" in body
    assert "SESS-OTHER" not in body


def test_my_sessions_list_shows_shared_friendly_name(client):
    account_id = "client-fn"
    db.session.add(TherapySession(id="SESS-CFN", mode="couple", created_by="therapist-1",
                                  created_at=datetime.now(timezone.utc),
                                  therapist_id="therapist-1", friendly_name="GroupAlpha"))
    db.session.add(ChatMessage(session_id="SESS-CFN", user_id=account_id,
                               display_name="P1", text="hi"))
    db.session.commit()
    with client.session_transaction() as s:
        s["client_account_id"] = account_id; s["user_id"] = account_id
    rv = client.get("/me/sessions")
    assert rv.status_code == 200
    assert "GroupAlpha" in rv.data.decode()


def test_therapist_sessions_list_shows_shared_friendly_name(client):
    cid = "clin-fn"
    db.session.add(TherapySession(id="SESS-FN", mode="couple", created_by=cid,
                                  created_at=datetime.now(timezone.utc),
                                  therapist_id=cid, friendly_name="CoupleTest"))
    db.session.commit()
    with client.session_transaction() as s:
        s["clinician_id"] = cid; s["user_id"] = cid
    rv = client.get("/therapist")
    assert rv.status_code == 200
    assert "CoupleTest" in rv.data.decode()


def test_client_login_safe_next_rejects_open_redirect(client):
    # An absolute off-site "next" must not be stored / honoured.
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "csub-redir"}}
    client.get("/client/login?next=https://evil.example.com/phish")
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        rv = client.get("/client/auth/google/callback")
    # Falls back to the safe default, never the off-site URL.
    assert rv.headers["Location"].endswith("/me/sessions")


def test_client_login_safe_next_honours_relative_path(client):
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "csub-rel"}}
    client.get("/client/login?next=/therapy/couple/ABC123")
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        rv = client.get("/client/auth/google/callback")
    assert rv.headers["Location"].endswith("/therapy/couple/ABC123")


def test_clinician_oauth_login_stashes_return_target(client):
    # A download link opened on a phone sends them to /login?next=... — that target
    # is stashed at the OAuth-login step (survives the provider round-trip).
    with patch.object(tm, "_oauth_start", return_value="redirect-to-provider"):
        client.get("/auth/google/login?next=/session/transcript/stok/pdf")
    with client.session_transaction() as s:
        assert s.get("post_login_next") == "/session/transcript/stok/pdf"


def test_clinician_oauth_callback_returns_to_stashed_target(client):
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = {"userinfo": {"sub": "sub-next"}}
    with client.session_transaction() as s:
        s["post_login_next"] = "/session/transcript/stok/pdf"
    with patch.object(tm.oauth, "create_client", return_value=fake_client):
        rv = client.get("/auth/google/callback")
    assert rv.status_code == 302
    assert rv.headers["Location"].endswith("/session/transcript/stok/pdf")


def test_clinician_oauth_login_ignores_offsite_next(client):
    with patch.object(tm, "_oauth_start", return_value="redirect-to-provider"):
        client.get("/auth/google/login?next=https://evil.example.com")
    with client.session_transaction() as s:
        assert s.get("post_login_next") is None   # open-redirect rejected


def test_clinician_oauth_login_drops_an_old_login_first(client):
    # Starting a sign-in must not run on top of an earlier login cookie.
    with client.session_transaction() as s:
        s["user_id"] = "old-user"
        s["clinician_id"] = "old-user"
        s["something_else"] = "stale"
    with patch.object(tm, "_oauth_start", return_value="redirect-to-provider"):
        client.get("/auth/google/login?next=/session/transcript/stok/pdf")
    with client.session_transaction() as s:
        assert s.get("user_id") is None
        assert s.get("clinician_id") is None
        assert s.get("something_else") is None
        assert s.get("post_login_next") == "/session/transcript/stok/pdf"   # still kept


def test_client_oauth_login_drops_an_old_login_but_keeps_the_return_target(client):
    with client.session_transaction() as s:
        s["user_id"] = "old-user"
        s["client_account_id"] = "old-user"
        s["client_login_next"] = "/therapy/couple/ABC123"
    with patch.object(tm, "_oauth_start", return_value="redirect-to-provider"):
        client.get("/client/auth/google/login")
    with client.session_transaction() as s:
        assert s.get("user_id") is None
        assert s.get("client_account_id") is None
        assert s.get("client_login_next") == "/therapy/couple/ABC123"


def _fake_provider_client():
    fake = MagicMock()
    fake.authorize_redirect.side_effect = lambda *a, **k: tm.redirect("https://accounts.example/auth")
    return fake


@pytest.mark.parametrize("path", ["/auth/google/login", "/client/auth/google/login"])
def test_oauth_login_cookie_has_an_expiry_so_android_keeps_it(client, path):
    # The saved sign-in state rides in this cookie while the user is on Google's
    # page. A session-only cookie (no Expires) can be dropped by Android Chrome
    # during a slow Google step, so the callback arrives with no cookie.
    with patch.object(tm.oauth, "create_client", return_value=_fake_provider_client()):
        rv = client.get(path)
    cookies = rv.headers.getlist("Set-Cookie")
    assert cookies, "sign-in start must set the session cookie"
    assert "expires=" in cookies[0].lower()


@pytest.mark.parametrize("path", ["/auth/google/login", "/client/auth/google/login"])
def test_google_sign_in_asks_for_the_account_picker(client, path):
    # After Logout, Google must show the account picker instead of silently
    # signing the same account straight back in.
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get(path)
    assert fake.authorize_redirect.call_args.kwargs.get("prompt") == "select_account"


def test_microsoft_sign_in_is_left_unchanged(client):
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/microsoft/login")
    assert "prompt" not in fake.authorize_redirect.call_args.kwargs


def _failing_provider_client():
    fake = MagicMock()
    fake.authorize_access_token.side_effect = Exception("mismatching_state")
    return fake


@pytest.mark.parametrize("callback,login", [
    ("/auth/google/callback", "/auth/google/login?retry=1"),
    ("/client/auth/google/callback", "/client/auth/google/login?retry=1"),
])
def test_callback_with_no_cookie_restarts_sign_in_once_automatically(client, callback, login):
    with patch.object(tm.oauth, "create_client", return_value=_failing_provider_client()):
        rv = client.get(callback + "?state=abc123&code=xyz")
    assert rv.status_code == 302
    assert rv.headers["Location"].endswith(login)


@pytest.mark.parametrize("callback,failed_to", [
    ("/auth/google/callback", "/login"),
    ("/client/auth/google/callback", "/client/login"),
])
def test_retried_sign_in_that_fails_again_does_not_loop(client, callback, failed_to):
    with patch.object(tm.oauth, "create_client", return_value=_failing_provider_client()):
        rv = client.get(callback + "?state=r1.abc123&code=xyz")
    assert rv.headers["Location"].endswith(failed_to)   # error page, not another retry


def test_no_retry_when_the_user_cancelled_at_the_provider(client):
    with patch.object(tm.oauth, "create_client", return_value=_failing_provider_client()):
        rv = client.get("/auth/google/callback?state=abc123&error=access_denied")
    assert rv.headers["Location"].endswith("/login")


def test_no_retry_when_the_cookie_did_arrive(client):
    with client.session_transaction() as s:
        s["something"] = "x"        # makes the test client send a session cookie
    with patch.object(tm.oauth, "create_client", return_value=_failing_provider_client()):
        rv = client.get("/auth/google/callback?state=abc123&code=xyz")
    assert rv.headers["Location"].endswith("/login")


def test_retry_start_tags_the_state_and_skips_the_account_picker(client):
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/google/login?retry=1")
    kwargs = fake.authorize_redirect.call_args.kwargs
    assert kwargs["state"].startswith("r1.") and len(kwargs["state"]) > 20
    assert "prompt" not in kwargs


def test_normal_start_has_no_retry_tag(client):
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/google/login")
    assert "state" not in fake.authorize_redirect.call_args.kwargs


def _signed_in_callback(client, provider="google", userinfo=None):
    fake = MagicMock()
    fake.authorize_access_token.return_value = {
        "userinfo": userinfo or {"sub": "sub-hint", "email": "Doc@Example.com"}}
    with patch.object(tm.oauth, "create_client", return_value=fake):
        return client.get(f"/auth/{provider}/callback?state=abc&code=xyz")


def test_successful_google_sign_in_remembers_the_account_in_its_own_cookie(client):
    rv = _signed_in_callback(client)
    hint = [c for c in rv.headers.getlist("Set-Cookie") if c.startswith("tm_login_hint=")]
    assert hint, "a successful Google sign-in must save the account hint"
    assert "doc@example.com" in hint[0].lower().replace("%40", "@")
    assert "HttpOnly" in hint[0] and "SameSite=Lax" in hint[0]
    assert "Max-Age=31536000" in hint[0]


def test_no_hint_cookie_without_an_email_or_for_other_providers(client):
    rv = _signed_in_callback(client, userinfo={"sub": "sub-no-email"})
    assert not any(c.startswith("tm_login_hint=") for c in rv.headers.getlist("Set-Cookie"))
    rv = _signed_in_callback(client, provider="microsoft",
                             userinfo={"sub": "ms-sub", "email": "a@b.com"})
    assert not any(c.startswith("tm_login_hint=") for c in rv.headers.getlist("Set-Cookie"))


def test_retry_start_passes_the_saved_account_to_google(client):
    client.set_cookie("tm_login_hint", "doc@example.com")
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/google/login?retry=1")
    assert fake.authorize_redirect.call_args.kwargs["login_hint"] == "doc@example.com"


def test_hint_is_used_only_on_the_retry_and_only_when_it_looks_like_an_email(client):
    client.set_cookie("tm_login_hint", "doc@example.com")
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/google/login")                    # normal start: picker, no hint
    assert "login_hint" not in fake.authorize_redirect.call_args.kwargs
    client.set_cookie("tm_login_hint", "not an email")
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/auth/google/login?retry=1")            # junk value ignored
    assert "login_hint" not in fake.authorize_redirect.call_args.kwargs


def test_client_sign_in_retry_never_gets_a_clinician_hint(client):
    client.set_cookie("tm_login_hint", "doc@example.com")
    fake = _fake_provider_client()
    with patch.object(tm.oauth, "create_client", return_value=fake):
        client.get("/client/auth/google/login?retry=1")
    assert "login_hint" not in fake.authorize_redirect.call_args.kwargs


def test_oauth_callback_failure_log_says_where_the_browser_came_from(client, caplog):
    fake = MagicMock()
    fake.authorize_access_token.side_effect = Exception("mismatching_state")
    with patch.object(tm.oauth, "create_client", return_value=fake):
        with caplog.at_level("ERROR"):
            client.get("/auth/google/callback?state=abc",
                       headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                "Sec-Fetch-Dest": "document", "Referer": "https://accounts.google.com/"})
    diag = [r.getMessage() for r in caplog.records if "OAUTH-DIAG" in r.getMessage()]
    assert diag and "sec_fetch=cross-site/navigate/document" in diag[0]
    assert "referer_host=accounts.google.com" in diag[0]
    assert "any_cookie=False" in diag[0]


# ---------------------------------------------------------------------------
# Join-time participation tracking (silent attendees still get their session)
# ---------------------------------------------------------------------------

def test_session_participant_unique(client):
    now = datetime.now(timezone.utc)
    db.session.add(SessionParticipant(session_id="S1", user_id="u1", joined_at=now))
    db.session.commit()
    db.session.add(SessionParticipant(session_id="S1", user_id="u1", joined_at=now))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def _make_therapist_led_session(sid="SESS-JOIN", mode="couple"):
    db.session.add(TherapySession(
        id=sid, mode=mode, created_by="therapist-1",
        created_at=datetime.now(timezone.utc), therapist_id="therapist-1",
    ))
    db.session.commit()
    return sid


def test_join_records_participation_idempotently(client):
    sid = _make_therapist_led_session()
    certify_state(db, SessionStateCert, sid, "therapist-1", state="CA")
    sio = authed_socket(app, socketio, "cli-join", session_id=sid, state="CA")
    # Join twice (reconnects happen constantly) — must not duplicate or error.
    sio.emit("join", {"session_id": sid, "mode": "couple"})
    sio.emit("join", {"session_id": sid, "mode": "couple"})
    sio.disconnect()

    rows = SessionParticipant.query.filter_by(session_id=sid, user_id="cli-join").all()
    assert len(rows) == 1


def test_my_sessions_lists_silent_attendee_session(client):
    """A client who joined but never sent a message must still see the session."""
    sid = _make_therapist_led_session(sid="SESS-SILENT")
    with client.session_transaction() as s:
        s["client_account_id"] = "cli-silent"; s["user_id"] = "cli-silent"
    certify_state(db, SessionStateCert, sid, "therapist-1", state="CA")
    sio = authed_socket(app, socketio, "cli-silent", session_id=sid, state="CA")
    sio.emit("join", {"session_id": sid, "mode": "couple"})
    sio.disconnect()

    # No ChatMessage exists for this client — only a participation row.
    assert ChatMessage.query.filter_by(session_id=sid, user_id="cli-silent").count() == 0
    rv = client.get("/me/sessions")
    assert rv.status_code == 200
    assert b"SESS-SILENT" in rv.data


def test_navbar_account_menu_shows_login_id_and_provider(client):
    """A signed-in clinician sees their email + sign-in provider in the account
    menu, and Sign out lives there now."""
    # role is required: a clinician without one is redirected to the role picker
    # before any page renders, so the navbar would never be reached.
    db.session.add(Clinician(id="doc-nav", provider="google", provider_subject="g-nav",
                             email="easton@example.com", role="psychotherapist",
                             created_at=datetime.now(timezone.utc)))
    db.session.commit()
    with client.session_transaction() as s:
        s["clinician_id"] = "doc-nav"; s["user_id"] = "doc-nav"
    html = client.get("/therapist").get_data(as_text=True)
    assert "easton@example.com" in html            # login ID shown
    assert "Signed in with Google" in html         # provider shown
    assert "bi-google" in html                      # provider icon
    assert "/logout" in html                         # sign out folded into the menu


def test_navbar_shows_the_epic_subject_when_there_is_no_email(client):
    """An Epic-login account has no email (see routes_ehr._login_via_epic) —
    the account menu falls back to the practitioner subject id instead of
    showing a blank line where Google/Microsoft would show an email."""
    db.session.add(Clinician(id="doc-epic", provider="epic",
                             provider_subject="Practitioner/e123",
                             role="psychotherapist",
                             created_at=datetime.now(timezone.utc)))
    db.session.commit()
    with client.session_transaction() as s:
        s["clinician_id"] = "doc-epic"; s["user_id"] = "doc-epic"
    html = client.get("/therapist").get_data(as_text=True)
    assert "Practitioner/e123" in html
    assert "Signed in with Epic" in html


def test_navbar_no_account_menu_when_logged_out(client):
    html = client.get("/welcome").get_data(as_text=True)
    assert 'id="acctMenu"' not in html
    assert "Clinician sign-in" not in html      # no nav links in the baby cam header


def test_oauth_routes_extracted_to_module(client):
    """The login routes now live in routes_oauth.py but are attached with their
    ORIGINAL endpoint names, so url_for(...) and templates are unchanged."""
    for ep in ("login", "oauth_login", "oauth_callback", "logout",
               "client_login", "client_oauth_login", "client_oauth_callback"):
        assert ep in app.view_functions, ep
        assert app.view_functions[ep].__module__ == "routes_oauth", ep
    # Endpoints still resolve to their original URLs.
    assert app.url_map.is_endpoint_expecting("oauth_callback", "provider")


def _start_as(client, role):
    cid = f"clin-{role}"
    db.session.add(Clinician(id=cid, provider="google", provider_subject=f"sub-{role}",
                             created_at=datetime.now(timezone.utc), role=role))
    db.session.commit()
    with client.session_transaction() as s:
        s["clinician_id"] = cid
        s["user_id"] = cid
    rv = client.post("/therapist/start/solo")
    assert rv.status_code == 302
    sid = unquote(rv.headers["Location"].rsplit("/", 1)[-1])
    return db.session.get(TherapySession, sid)


def test_caregiver_session_is_kept_30_days(client):
    """A caregiver room holds video only, so it follows the privacy page's 30 days."""
    ts = _start_as(client, "caregiver")
    assert (ts.retention_expires_at - ts.created_at).days == 30


def test_other_roles_keep_the_clinical_retention(client):
    for role in ("psychotherapist", "hypnotherapist"):
        ts = _start_as(client, role)
        assert (ts.retention_expires_at - ts.created_at).days > 2000, role
