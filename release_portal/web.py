"""Public status and GitHub-authenticated release requests. No publishing token lives here."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request

from flask import Flask, abort, redirect, render_template, request, session, url_for
from werkzeug.exceptions import SecurityError

from .common import PUBLIC_STATUS, engine_branch, manager_ids, manifest, scheduler_request, secret, stable_version, validate_request


SESSION_LIFETIME = 60 * 60
OAUTH_LIFETIME = 5 * 60
AUTHORIZE = "https://github.com/login/oauth/authorize"
TOKEN = "https://github.com/login/oauth/access_token"
USER = "https://api.github.com/user"
LATEST_RELEASE = "https://api.github.com/repos/NostrGameEngine/ngengine/releases/latest"
ENGINE_BRANCHES = "https://api.github.com/repos/NostrGameEngine/ngengine/branches?per_page=100"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github_json(url, *, data=None, token=None):
    headers = {"Accept": "application/json", "User-Agent": "NGE-release-dashboard"}
    if token:
        headers.update(Authorization=f"Bearer {token}")
    payload = urllib.parse.urlencode(data).encode() if data is not None else None
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(urllib.request.Request(url, data=payload, headers=headers), timeout=10) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError("Invalid GitHub response")
    return json.loads(raw)


def read_status():
    try:
        return json.loads(PUBLIC_STATUS.read_text())
    except FileNotFoundError:
        return {"current": None, "last_release": None, "real_enabled": False, "can_resume": False}


def create_app(settings=None):
    if settings is None:
        settings = dict(origin=os.environ.get("PUBLIC_BASE_URL", "https://release.ngengine.org"),
                        public_only=os.environ.get("RELEASE_PUBLIC_ONLY") == "true")
        if not settings["public_only"]:
            settings.update(allowed=manager_ids(), client_id=os.environ["GITHUB_OAUTH_CLIENT_ID"],
                            oauth_secret=secret("GITHUB_OAUTH_CLIENT_SECRET"), session_key=secret("SESSION_KEY"))
    public_only = settings.get("public_only", False)
    origin = settings["origin"].rstrip("/")
    authority = urllib.parse.urlsplit(origin)
    if (authority.scheme != "https" or not authority.hostname or authority.username is not None
            or authority.query or authority.fragment or authority.path or "*" in authority.netloc):
        raise ValueError("PUBLIC_BASE_URL must be an HTTPS origin without a path")
    if not public_only and (len(settings["session_key"].encode()) < 32 or not settings["client_id"]):
        raise ValueError("Configure the GitHub OAuth client and a randomly generated session key")

    app = Flask(__name__)
    app.config.update(SECRET_KEY=settings.get("session_key"), SESSION_COOKIE_NAME="__Host-nge-release",
                      SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_PATH="/", PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
                      SESSION_REFRESH_EACH_REQUEST=False, TRUSTED_HOSTS=[authority.hostname],
                      MAX_CONTENT_LENGTH=10000, MAX_FORM_MEMORY_SIZE=10000, MAX_FORM_PARTS=12)
    allowed = settings.get("allowed", frozenset())
    config = manifest()
    repositories = config["repositories"]
    release_branch = repositories[config["root"]]["branch"]
    callback = origin + "/auth/callback"
    public_cache = dict(next_check=0, latest=None)
    public_fetch_lock = threading.Lock()
    login_slots = threading.BoundedSemaphore(2)
    branch_cache = dict(next_check=0, branches=(release_branch,))

    def branches():
        if branch_cache["next_check"] <= time.monotonic() and public_fetch_lock.acquire(blocking=False):
            try:
                branch_cache["next_check"] = time.monotonic() + 120
                names = {row["name"] for row in github_json(ENGINE_BRANCHES) if engine_branch(row.get("name"))}
                if names:
                    branch_cache["branches"] = sorted(names, key=lambda name: (name != release_branch, name))
            except (OSError, ValueError, KeyError, TypeError):
                app.logger.warning("Could not load engine branches")
            finally:
                public_fetch_lock.release()
        return branch_cache["branches"]

    def dashboard_status():
        if not public_only:
            return read_status()
        if public_cache["next_check"] <= time.monotonic() and public_fetch_lock.acquire(blocking=False):
            try:
                public_cache["next_check"] = time.monotonic() + 300
                release = github_json(LATEST_RELEASE)
                if stable_version(release["tag_name"].removeprefix("v")):
                    public_cache["latest"] = dict(tag=release["tag_name"], published=release["published_at"])
            except (OSError, ValueError, KeyError, TypeError):
                app.logger.warning("Could not refresh the latest public engine release")
            finally:
                public_fetch_lock.release()
        return {"current": None, "last_release": public_cache["latest"], "real_enabled": False, "can_resume": False}

    def manager():
        if session.get("actor") not in allowed or session.get("expires", 0) <= time.time():
            return None
        return session["actor"]

    @app.after_request
    def security(response):
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                                        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
            "Cross-Origin-Opener-Policy": "same-origin",
            "Referrer-Policy": "same-origin",
            "Strict-Transport-Security": "max-age=31536000",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        })
        return response

    def authorize_post():
        actor = manager()
        if not actor:
            abort(403, "Sign in as a release manager")
        expected = session.get("csrf", "")
        supplied = request.form.get("csrf", "")
        if (request.headers.get("Origin") != origin or not expected or not supplied.isascii()
                or not hmac.compare_digest(supplied, expected)):
            abort(403, "Invalid request origin or session token")
        return actor

    def dispatch(data):
        try:
            validate_request(data, allowed, repositories)
            result = scheduler_request(data)
        except ValueError as error:
            abort(400, str(error))
        except OSError:
            abort(503, "The release scheduler is not responding")
        if result.get("status") != 202:
            abort(result.get("status", 503), result.get("error", "The release scheduler is unavailable"))
        return redirect(url_for("index"), 303)

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(409)
    @app.errorhandler(413)
    @app.errorhandler(503)
    def error_page(error):
        if isinstance(error, SecurityError):
            return "Untrusted host\n", 400
        return render_template("error.html", message=error.description, code=error.code), error.code

    @app.get("/")
    def index():
        actor = manager()
        return render_template("index.html", status=dashboard_status(), public_only=public_only,
                               login=session.get("login") if actor else None, csrf=session.get("csrf") if actor else None,
                               branches=branches() if actor else ())

    @app.get("/activity")
    def activity():
        return render_template("activity.html", status=dashboard_status())

    @app.get("/healthz")
    def health():
        return ("ok\n", 200) if public_only or PUBLIC_STATUS.is_file() else ("waiting for scheduler\n", 503)

    @app.get("/auth/start")
    def auth_start():
        if public_only:
            abort(403, "Manager sign-in is not enabled on this server")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        session.clear()
        session["oauth"] = dict(state=state, verifier=verifier, expires=time.time() + OAUTH_LIFETIME)
        query = urllib.parse.urlencode(dict(client_id=settings["client_id"], redirect_uri=callback, state=state,
                                           code_challenge=challenge, code_challenge_method="S256", scope=""))
        return redirect(f"{AUTHORIZE}?{query}")

    @app.get("/auth/callback")
    def auth_callback():
        if public_only:
            abort(403, "Manager sign-in is not enabled on this server")
        pending = session.pop("oauth", None)
        state = request.args.get("state", "")
        code = request.args.get("code", "")
        if (not pending or pending["expires"] <= time.time() or not state.isascii() or not code or len(code) > 256
                or not hmac.compare_digest(state, pending["state"])):
            abort(403, "GitHub login expired or state did not match")
        if not login_slots.acquire(blocking=False):
            abort(503, "GitHub login is busy; try again shortly")
        try:
            access = github_json(TOKEN, data=dict(client_id=settings["client_id"], client_secret=settings["oauth_secret"],
                                                  code=code, code_verifier=pending["verifier"], redirect_uri=callback))
            if access.get("scope") or not access.get("access_token"):
                abort(403, "GitHub did not issue an unscoped login token")
            user = github_json(USER, token=access["access_token"])
        except (OSError, ValueError):
            abort(503, "GitHub login is temporarily unavailable")
        finally:
            login_slots.release()
        actor = str(user.get("id"))
        if actor not in allowed:
            abort(403, "This GitHub account is not on the release manager list")
        session.clear()
        session.permanent = True
        session.update(actor=actor, login=user["login"], csrf=secrets.token_urlsafe(32), expires=time.time() + SESSION_LIFETIME)
        return redirect(url_for("index"), 303)

    @app.post("/auth/logout")
    def logout():
        authorize_post()
        session.clear()
        return redirect(url_for("index"), 303)

    @app.post("/release")
    def release():
        actor = authorize_post()
        branch = request.form.get("branch", release_branch)
        if branch not in branches():
            abort(400, "Choose an available engine branch")
        return dispatch(dict(actor=actor, action="preview", branch=branch, dry_run=request.form.get("dry_run") == "yes"))

    @app.post("/release/<action>")
    def advance(action):
        actor = authorize_post()
        if action not in {"stage", "promote", "cancel", "resume"}:
            abort(400, "Unknown release action")
        data = dict(actor=actor, action=action, job=request.form.get("job", ""))
        if action == "stage":
            data["overrides"] = {name.removeprefix("version-"): value.strip() for name, value in request.form.items()
                                 if name.startswith("version-") and value.strip()}
        return dispatch(data)

    return app
