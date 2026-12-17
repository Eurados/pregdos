from flask import (
    Flask,
    Response,
    g,
    jsonify,
    request,
    render_template,
    send_from_directory,
    redirect,
    flash,
    session,
    url_for,
    stream_with_context,
)
from markupsafe import Markup, escape
import importlib.metadata
import json
import re
import pydicom

import argparse
from contextlib import ExitStack, nullcontext
import datetime
from functools import partial
import logging
import time
import zipfile
import os
import secrets
import ssl
from werkzeug.utils import secure_filename
from pathlib import Path
import subprocess
import sys
import shutil

from . import (audit, auth, config, ct_table, dicom_intake, executor, overrides, partitions, portable, report_pdf,
               reporting, results, rtdose, structure_metrics, studies, versions)
from .models import ConversionParameters, ConversionResult
from .studies import StudyError
from .topas_scorer import SCORER_DEFS, append_scorers, scorer_config_from_form


# How long a run is expected to survive on the server before the OS janitor reaps it.  This
# is only a *notice* to users -- the actual deletion is done by systemd-tmpfiles, either the
# distro's default `/var/tmp` policy or the drop-in shipped in packaging/tmpfiles.d/.  Keep
# this value in sync with that drop-in's age field.
RUN_RETENTION_DAYS = 30

def _resolve_work_dir() -> str:
    """The studies root: ``PREGDOS_WORK_DIR`` if set, else ``[paths] work_dir``.

    The default and the reason it is ``/var/tmp`` rather than ``/tmp`` live on
    :class:`pregdos.config.Paths`.
    """
    return os.environ.get("PREGDOS_WORK_DIR") or config.load().paths.work_dir


def _apply_config() -> None:
    """(Re-)derive app state from the config file and the environment.

    ``WORK_DIR`` is the only config-derived value captured at import time; everything else
    resolves per call.  ``main()`` calls this again after ``--config`` has been parsed, which
    is necessarily *after* this module was imported to reach ``main`` at all.
    """
    app.config["WORK_DIR"] = _resolve_work_dir()

    # Session cookie hygiene.  Set here rather than at import so that a test which calls
    # _apply_config() again gets these restored along with everything else.
    #
    # The NAME is not cosmetic.  Cookies are scoped by host and ignore the port, so a second
    # Flask app on the same machine -- the DCPT host already runs one -- would share the
    # default `session` cookie with PregDos and the two would clobber each other.
    app.config.update(
        SESSION_COOKIE_NAME="pregdos_session",
        SESSION_COOKIE_HTTPONLY=True,
        # Folder uploads contain one multipart part per DICOM instance, plus controls.
        # Flask's default of 1,000 is too small for large CT studies. File bytes spool
        # through Werkzeug's upload streams; no aggregate upload byte limit is imposed.
        MAX_FORM_PARTS=20_000,
    )

    # The rest depends on whether the cookie confers authority or merely carries a flash.
    #
    # SameSite=Strict costs exactly one thing: a link from an email lands on the login page
    # the first time, and a reload then works.  Worth it for a server holding patient data.
    #
    # Secure is the subtle one.  It is safe on loopback -- browsers treat that as a secure
    # context -- and wrong on a plain-HTTP LAN address, where it produces the nastiest symptom
    # available: a sign-in that appears to succeed and bounces straight back to the form.
    # `allow_insecure_http` is precisely that case, a proxy terminating TLS ahead of this port.
    cfg = config.load()
    enabled = auth.is_enabled(cfg)
    app.config.update(
        SESSION_COOKIE_SAMESITE="Strict" if enabled else "Lax",
        SESSION_COOKIE_SECURE=enabled and not cfg.auth.allow_insecure_http,
        # The idle anchor in the session is ours; letting Flask also re-sign on every response
        # would rewrite the cookie 12 times a minute per open task page.
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=cfg.auth.session_hours),
    )


# ---------------------------------------------------------------------------
# The session signing key
# ---------------------------------------------------------------------------

def _secret_key_path() -> Path:
    """Where the persistent Flask session key lives: ``[auth] secret_key_file``, else the
    state directory.  See :func:`pregdos.config.state_dir`."""
    try:
        configured = config.load().auth.secret_key_file
    except config.ConfigError:
        configured = ""      # a broken config is main()'s error to report, not this function's
    return Path(configured) if configured else config.state_dir() / "secret_key"


def _stored_secret_key() -> str:
    """The persisted key if one exists and is safe to use, else ``""``.

    Never raises.  This runs at *import* time, where the only sensible response to a problem
    is to fall back to a per-process key -- which fails closed, since a key nobody else knows
    is never worse than one they might.  :func:`ensure_secret_key` is the strict version and
    reports instead.
    """
    try:
        path = _secret_key_path()
        if portable.readable_by_others(path):
            return ""
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        # UnicodeDecodeError is a ValueError, not an OSError, and both mean the same thing
        # here: no usable persisted key, so fall back to a per-process one.
        return ""


def configure_logging() -> None:
    """Send the package's logging to stderr at INFO.

    Nothing else configures the root logger, so without this every ``log.info`` in the package
    is dropped -- including :mod:`pregdos.audit`, which is the whole record of who saw which
    patient's study.  Both entry points must call it: ``pregdos-web`` and :mod:`pregdos.wsgi`.

    stderr is journald under systemd -- already timestamped, already rotated, already
    ``journalctl -u pregdos`` -- so there is no log file for PregDos to own.  ``force``
    because Flask, Werkzeug or gunicorn may have installed a handler first.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )


def ensure_secret_key() -> str:
    """Load the persistent session key, creating it on first start.  Returns a one-line note.

    Called from :func:`main` only.  A long-running server wants a key that survives restart
    and is shared by every worker; a bare import -- pytest, ``flask --app pregdos.webserver``
    -- must not write to a state directory, so it keeps the per-process fallback below.

    ``$PREGDOS_SECRET_KEY`` still wins, for the container, which has no state to persist.
    """
    if key := os.environ.get("PREGDOS_SECRET_KEY"):
        app.secret_key = key        # assigned, not merely reported
        return "session key from $PREGDOS_SECRET_KEY"

    path = _secret_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # The whole create-or-read is inside the lock, not just the create: O_EXCL makes the path
    # exist before the winner has written into it, so a worker importing pregdos.wsgi at the
    # same moment could read an empty file and fail startup on a key it only arrived too early
    # for.
    with portable.lock_file(path):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            created = False
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(secrets.token_urlsafe(64) + "\n")
            created = True

        if mode := portable.readable_by_others(path):
            raise RuntimeError(
                f"{path}: mode {mode} lets other accounts read the session signing key, and "
                f"anyone who can read it can forge a signed session. chmod 0600."
            )
        try:
            key = path.read_text(encoding="utf-8").strip()
        except UnicodeDecodeError as exc:
            # Not an OSError, so main() cannot turn it into a parser error on its own.
            raise RuntimeError(
                f"{path}: session signing key file is not valid UTF-8, so it is not a key "
                f"this server wrote. Delete it and restart to have a new one generated."
            ) from exc
        if not key:
            raise RuntimeError(
                f"{path}: session signing key file is empty. Delete it and restart."
            )

    app.secret_key = key
    note = f"session key {'created at' if created else 'read from'} {path}"
    if caveat := portable.permission_check_note():
        note = f"{note} ({caveat})"
    return note


def _import_time_secret_key() -> str:
    """The best key available without writing anything.  See :func:`ensure_secret_key`.

    A per-process random key is the fallback, not the goal: it invalidates every signed cookie
    on restart, and -- worse -- gives each worker of a multi-process WSGI server a *different*
    one, so a cookie signed by one is rejected by the next.  ``pregdos-web`` upgrades this in
    ``main()``; :mod:`pregdos.wsgi` does it at import for a WSGI server.

    Importing ``pregdos.webserver:app`` directly reaches neither, so this says so rather than
    letting a fresh deployment fail as an intermittent, unexplained sign-out.
    """
    if key := os.environ.get("PREGDOS_SECRET_KEY"):
        return key
    if key := _stored_secret_key():
        return key

    try:
        needs_a_stable_key = auth.is_enabled(config.load())
    except config.ConfigError:
        needs_a_stable_key = False      # main() reports the bad config; do not shout twice
    if needs_a_stable_key:
        logging.getLogger(__name__).error(
            "[auth] is enabled but no persistent session key was found, and importing this "
            "module cannot create one. Sessions will break across a restart, and across the "
            "workers of a WSGI server. Serve `pregdos.wsgi:app` rather than "
            "`pregdos.webserver:app`, or set $PREGDOS_SECRET_KEY."
        )
    return secrets.token_urlsafe(32)


app = Flask(__name__)
_apply_config()
app.secret_key = _import_time_secret_key()

# Templates render doses with a shared SI prefix (e.g. "3.8 mSv") via this helper.
app.jinja_env.globals["fmt_dose"] = results.humanize_dose
app.jinja_env.globals["fmt_uncertainty"] = results.one_significant_digit
# So the UI can warn that runs are transient and must be downloaded before they are reaped.
app.jinja_env.globals["run_retention_days"] = RUN_RETENTION_DAYS


class UploadRejected(Exception):
    """The uploaded DICOM study cannot be converted.  Carries one message per problem."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


def studies_root() -> str:
    """The configured studies root.  Read through app.config so tests can override it."""
    return app.config["WORK_DIR"]


def ensure_studies_root() -> str | None:
    """Return an error string if the studies root can't be used, else None."""
    return studies.ensure_root(studies_root())


# ---------------------------------------------------------------------------
# Beam models and CT-number-to-material tables: the site's dicomexport config dir
# ---------------------------------------------------------------------------

BEAM_MODELS = "beam_models"
CT_TO_MATERIAL = "ct_to_material"
_LIST_CONFIG_TIMEOUT = 60      # seconds; it only lists a directory


def dicomexport_listing() -> dict:
    """``dicomexport --list-config json`` for the directory every conversion is given (#128).

    Asked of the dicomexport that converts, not read in-process, so the choices offered are
    the ones that conversion will find.  Any failure is a :class:`RuntimeError` with a message
    to flash -- typically a configured directory that does not exist.
    """
    cmd = _dicomexport_cmd_prefix() + ["--list-config", "json", "--config-dir", dicomexport_config_dir()]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_LIST_CONFIG_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"dicomexport --list-config did not answer within {_LIST_CONFIG_TIMEOUT} s.") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"Cannot run dicomexport ({cmd[0]}): {e}") from e
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(message or f"dicomexport --list-config failed with exit code {proc.returncode}.")
    try:
        listing = json.loads(proc.stdout)
    except ValueError as e:
        raise RuntimeError("dicomexport --list-config json did not return JSON.") from e
    if not isinstance(listing, dict):
        raise RuntimeError("dicomexport --list-config json did not return an object.")
    return listing


def _config_choices(listing: dict, kind: str) -> list[dict]:
    """``{name, path, default}`` for each file of ``kind`` the config dir offers."""
    entries = listing.get(kind)
    if not isinstance(entries, list):
        return []
    return [
        {"name": e["name"], "path": e["path"], "default": e.get("default") is True}
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("name"), str) and isinstance(e.get("path"), str)
    ]


def _config_file(listing: dict, kind: str, name: str) -> Path:
    """The path of the file called ``name`` in the listing.

    Looked up by name in a listing taken now, never taken from the form: a path from the
    browser would let a request copy any readable file into a study.
    """
    for choice in _config_choices(listing, kind):
        if choice["name"] == name:
            return Path(choice["path"])
    raise ValueError(f"{name!r} is not in the dicomexport configuration directory.")


def _copy_into_study(source: Path, dest_dir: Path) -> str:
    """Copy a beam model / table into the study dir, so the study holds what it was converted
    with even after the site's directory changes.  Return its basename."""
    name = secure_filename(source.name)
    (dest_dir / name).write_bytes(source.read_bytes())
    return name


def _upload_context() -> dict:
    """What upload.html needs: the choices, and whether they are only dicomexport's examples."""
    try:
        listing = dicomexport_listing()
    except RuntimeError as e:
        flash(f"Cannot list the dicomexport configuration directory: {e} "
              "Only uploaded beam models and tables can be used until this is fixed.")
        listing = {}
    return {
        "beam_models": _config_choices(listing, BEAM_MODELS),
        "material_tables": _config_choices(listing, CT_TO_MATERIAL),
        "shipped_defaults": listing.get("is_shipped_defaults") is True,
    }


# ---------------------------------------------------------------------------
# Upload handling
# ---------------------------------------------------------------------------

def save_single_file(upload, folder) -> str:
    """Save one uploaded file into ``folder``.  Return its basename."""
    name = secure_filename(upload.filename)
    upload.save(os.path.join(folder, name))
    return name


def extract_zip(study_zip, dest_dir):
    """Extract an uploaded ZIP into ``dest_dir``, rejecting entries that escape it.

    The ZIP itself is written to a scratch file next to ``dest_dir`` and removed again;
    only its contents are kept, so no stray archive is left inside the study.
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    scratch = dest.parent / (secure_filename(study_zip.filename) + ".part")
    study_zip.save(str(scratch))
    try:
        with zipfile.ZipFile(scratch, "r") as zf:
            for member in zf.namelist():
                member_path = os.path.abspath(os.path.join(dest, member))
                if not member_path.startswith(os.path.abspath(dest) + os.sep):
                    raise Exception(f"Unsafe zip entry detected: {member}")
                if member.endswith("/"):
                    os.makedirs(member_path, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(member_path), exist_ok=True)
                    with zf.open(member) as source, open(member_path, "wb") as target:
                        shutil.copyfileobj(source, target)
    finally:
        scratch.unlink(missing_ok=True)
    return str(dest)


def save_uploaded_directory(files, dest_dir):
    """Save a browser directory upload into ``dest_dir``, preserving relative structure."""
    if not files:
        raise ValueError("Empty directory upload")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    for file in files:
        parts = [secure_filename(p) for p in file.filename.split("/") if p]
        if not parts:
            continue
        out_path = dest.joinpath(*parts)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        file.save(str(out_path))
    return str(dest)


def _upload_study_name(study_zip, study_dir_files) -> str:
    """Derive a human-readable study name from whichever upload form was used.

    Study names are shown in the UI and appear in URLs, so we keep the name the user
    already recognises (the ZIP stem or the dropped folder's name) rather than a UID.
    """
    if study_zip and study_zip.filename:
        return Path(study_zip.filename).stem
    if study_dir_files:
        return study_dir_files[0].filename.split("/")[0]
    raise ValueError("No study upload provided")


def _read_rtstruct(root, study_name):
    """The study's RTSTRUCT without its contours, or None if there is none.

    Only the names and the declared overrides are read: the contours are nearly all of the
    file (16 MB of an Eclipse RTSTRUCT) and nothing here needs them.
    """
    rs_path = studies.find_rtstruct(root, study_name)
    if rs_path is None:
        return None
    return pydicom.dcmread(str(rs_path),
                           specific_tags=["StructureSetROISequence", "RTROIObservationsSequence"])


def get_structures(root, study_name):
    """ROI names in the study's RTSTRUCT, or [] if there is none."""
    ds = _read_rtstruct(root, study_name)
    return [] if ds is None else [roi.ROIName for roi in ds.StructureSetROISequence]


def get_declared_overrides(root, study_name):
    """Eclipse's overrides in the study's RTSTRUCT, by structure name (#126)."""
    ds = _read_rtstruct(root, study_name)
    return {} if ds is None else overrides.declared_overrides(ds)


def _dicomexport_cmd_prefix() -> list[str]:
    """Return command prefix to invoke dicomexport.

    ``[paths] dicomexport`` wins when set -- as a plain path, deliberately not shell-split, so
    a name containing a space still works; a wrapper needing arguments belongs in a script.
    Otherwise prefer the console script installed alongside the current Python executable
    (e.g., venv/bin/dicomexport). Fall back to `python -m dicomexport.main`.
    """
    configured = config.load().paths.dicomexport.strip()
    if configured:
        return [configured]
    py_bin = os.path.dirname(sys.executable)
    console = os.path.join(py_bin, "dicomexport")
    if os.path.exists(console) and os.access(console, os.X_OK):
        return [console]
    # fallback
    return [sys.executable, "-m", "dicomexport.main"]


def dicomexport_config_dir() -> str:
    """The configuration directory every dicomexport call is given with ``--config-dir``.

    ``PREGDOS_DICOMEXPORT_CONFIG_DIR``, else ``[paths] dicomexport_config_dir``, else the
    examples shipped with the installed dicomexport.  Never empty: without ``--config-dir``
    dicomexport would search ``$DICOMEXPORT_CONFIG_DIR``, ``~/.config/dicomexport`` and
    ``/etc/dicomexport``, which belong to the service account or to another installation on
    the host, and a run could silently use another site's range shifters (#128).

    The shipped examples are those of the dicomexport *imported here*.  A ``[paths]
    dicomexport`` naming a different installation should come with its own config dir.
    """
    configured = config.env_or("PREGDOS_DICOMEXPORT_CONFIG_DIR", config.load().paths.dicomexport_config_dir)
    if not configured:
        from dicomexport.config import DEFAULTS_DIR
        return str(DEFAULTS_DIR)
    # The config file is validated at startup; the environment variable only here.
    if not Path(configured).is_absolute():
        raise RuntimeError(f"The dicomexport configuration directory {configured!r} is not an absolute path.")
    return configured


@app.context_processor
def inject_layout_context():
    """Values every page needs: the version shown in the nav, and the funding logos.

    setuptools-scm produces versions like ``0.3.0.post33+g1a87f860.d20260709``.  The local
    part after ``+`` identifies the exact commit, which is valuable in a bug report but too
    long for a nav bar, so the short form is shown and the full one hangs off the tooltip.
    """
    try:
        version = importlib.metadata.version("pregdos")
    except importlib.metadata.PackageNotFoundError:
        version = "dev"
    return {
        "pregdos_version": version,
        "pregdos_version_short": version.split("+", 1)[0],
        "funding_logos": _funding_logos(),
        # None whenever [auth] is off, so the nav renders byte-identically to before.
        "current_user": getattr(g, "current_user", None),
    }


# ---------------------------------------------------------------------------
# The login gate.  Issue #103; entirely inert while [auth] method = "none".
# ---------------------------------------------------------------------------

# Reachable without a session.  ENDPOINT NAMES, not path prefixes: request.endpoint is None
# for a URL that matched no rule, and a 404 must not become a way to probe the server.
#
# `static` and `favicon` are here because base.html requests both on EVERY page -- including
# the login page, which would otherwise render unstyled and iconless from behind its own
# redirect loop.  Neither serves anything but packaged assets.
_PUBLIC_ENDPOINTS = frozenset({"login", "logout", "static", "favicon"})

# Authenticated, but not evidence that anyone is at the keyboard.  The task pages poll these
# every 5 s for as long as a tab is open, so counting them as activity would mean an
# unattended screen never times out -- which is the one thing the idle timeout is for.
_IDLE_NEUTRAL_ENDPOINTS = frozenset({"studies_fragment", "run_progress_fragment"})

# Re-signing the cookie on every request would rewrite it 12 times a minute per open tab for
# no benefit.  The idle anchor only has to be accurate to well within idle_minutes.
_IDLE_ANCHOR_RESOLUTION = 60     # seconds


def _session_user(cfg) -> auth.Identity | None:
    """The signed-in user for this request, or None.  Enforces both timeouts.

    Clears the session on expiry rather than leaving a cookie that will be rejected on every
    later request: the user should land on the login page once, not loop.
    """
    username = session.get("u")
    if not username:
        return None

    now = int(time.time())
    started = session.get("t", 0)
    seen = session.get("s", 0)
    idle_limit = cfg.auth.idle_minutes * 60

    # One anchor period of slack in the idle test: `seen` lags real activity by up to
    # _IDLE_ANCHOR_RESOLUTION, and signing someone out that early mid-task costs more than the
    # same margin of extra session on a limit measured in minutes.
    expired = (
        now - started >= cfg.auth.session_hours * 3600
        or (idle_limit and now - seen >= idle_limit + _IDLE_ANCHOR_RESOLUTION)
    )
    if expired:
        session.clear()
        return None

    # A poll proves the tab is open, not that anyone is looking at it.
    if request.endpoint not in _IDLE_NEUTRAL_ENDPOINTS and now - seen > _IDLE_ANCHOR_RESOLUTION:
        session["s"] = now

    return auth.Identity(username=username, display_name=session.get("n", ""))


def _safe_next(target: str | None) -> str:
    """``target`` if it is a path on this server, else the dashboard.

    Only a single leading ``/`` is accepted.  ``//evil.example`` and ``/\\evil.example`` are
    both read by browsers as absolute URLs elsewhere, which would turn the login page into an
    open redirect.
    """
    if target and target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return url_for("index")


def _wants_json() -> bool:
    """True for the in-page pollers, false for a browser navigation.

    The two fragment endpoints are fetched with ``Accept: application/json``; a navigation
    always carries ``text/html``.  ``X-Requested-With`` is belt and braces, added to both
    fetch() calls in the same change.
    """
    accept = request.headers.get("Accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return True
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _unauthenticated():
    """What to send someone who is not signed in."""
    if _wants_json():
        # A redirect here would be followed by fetch(), parsed as JSON, throw, and land in the
        # poller's catch -- which retries forever and tells nobody.  Say 401 and let the page
        # reload itself.
        response = jsonify({"error": "unauthenticated", "login_url": url_for("login")})
        response.status_code = 401
        response.headers["Cache-Control"] = "no-store"
        return response
    # Only a GET is worth coming back to: a POST's body is gone by the time the user has
    # signed in, and replaying it would be worse than dropping it.
    target = request.full_path.rstrip("?") if request.method == "GET" else None
    return redirect(url_for("login", next=_safe_next(target)))


@app.before_request
def _require_login():
    cfg = config.load()
    if not auth.is_enabled(cfg):
        return None
    if request.endpoint in _PUBLIC_ENDPOINTS:
        return None
    g.current_user = _session_user(cfg)
    if g.current_user is not None:
        return None
    return _unauthenticated()


@app.before_request
def _csrf_protect():
    """Reject a state-changing request that does not carry this session's token.

    Registered after ``_require_login``, so an expired session on a POST produces the redirect
    rather than a confusing 403.

    Off entirely when [auth] is off: with no login there is nothing to forge -- anyone who can
    reach the port can already open the page and click the button -- so the requirement would
    be pure ceremony, and it would break every existing deployment and every unauthenticated
    POST in the test suite.
    """
    if not auth.is_enabled(config.load()):
        return None
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return None
    # The login form carries a token too, against login-CSRF, but it is minted for a visitor
    # who has no session yet -- so it is checked inside the view, not here.
    if request.endpoint in ("login", "static"):
        return None
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
    if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
        audit.event("csrf.rejected", endpoint=request.endpoint or "-")
        return render_template("csrf.html"), 403


def _csrf_token() -> str:
    """This session's token, minting one if the session does not have it yet.

    Per SESSION, not per request.  `studies_fragment` re-renders `_studies_list.html` every
    5 s and the client swaps it in, delete form and all -- so a per-request token would be
    stale the moment the fragment was replaced, and every delete after the first poll would
    403.  It is rotated where it matters, on sign-in and sign-out.
    """
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def _csrf_field() -> Markup:
    """``{{ csrf_field() }}`` for the forms.  Renders nothing at all when [auth] is off, so
    the existing HTML assertions in the test suite are unaffected."""
    if not auth.is_enabled(config.load()):
        return Markup("")
    return Markup(f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token())}">')


app.jinja_env.globals["csrf_field"] = _csrf_field


def _start_session(identity: auth.Identity) -> None:
    """Sign someone in.  Clears first, so neither a fixated session id nor a token from
    before the sign-in survives it."""
    now = int(time.time())
    session.clear()
    session["u"] = identity.username
    session["n"] = identity.display_name
    session["t"] = now      # when this sign-in began  -> session_hours
    session["s"] = now      # when it was last active  -> idle_minutes
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    cfg = config.load()
    if not auth.is_enabled(cfg):
        # Nothing to sign in to; showing a dead form would be worse than going home.
        return redirect(url_for("index"))

    target = _safe_next(request.args.get("next"))
    if _session_user(cfg) is not None:
        return redirect(target)

    if request.method == "POST":
        # Checked here rather than in _csrf_protect because the visitor had no session when
        # the form was rendered -- the GET below is what gave them one, carrying this token.
        sent = request.form.get("csrf_token", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            flash("Your session expired before the form was submitted. Please try again.")
            return redirect(url_for("login", next=target))

        username = request.form.get("username", "")
        result = auth.login(username, request.form.get("password", ""), cfg)
        if result.ok:
            assert result.identity is not None
            _start_session(result.identity)
            audit.event("login.ok", user=result.identity.username)
            return redirect(target)

        audit.event("login.denied", user=username or "-", reason=result.reason,
                    detail=result.detail)
        if result.reason in ("not-allowlisted", "not-authorised"):
            # Worth saying plainly: it costs a valid password to learn, and the alternative
            # is a user retyping a password that was never the problem.
            flash("That password is correct, but this account is not authorised to use "
                  "PregDos. Ask the administrator to add it.")
        elif result.reason == "backend-unavailable":
            flash("Sign-in is temporarily unavailable. The administrator will find the "
                  "reason in the server log.")
        else:
            flash("Incorrect username or password.")
        # Not a rate limiter -- see pregdos.auth -- just enough to make an online guessing
        # loop tedious without pretending to be a defence.
        time.sleep(0.5)
        return redirect(url_for("login", next=target))

    return render_template("login.html", next=target, csrf_token=_csrf_token(),
                           login_hint=auth.login_hint(cfg))


@app.route("/logout", methods=["POST"])
def logout():
    """POST only: a GET would be trivially CSRF-able, and browsers prefetch links."""
    user = session.get("u", "-")
    session.clear()
    if user != "-":
        audit.event("logout", user=user)
        flash("Signed out.")
    return redirect(url_for("index"))

@app.route("/")
def index():
    return render_template("dashboard.html")


@app.route("/favicon.ico")
def favicon():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<rect width="64" height="64" rx="12" fill="#2c7be5"/>
<text x="32" y="41" text-anchor="middle" font-family="Arial, sans-serif" font-size="30" font-weight="700" fill="#fff">P</text>
</svg>"""
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


def _setup_page(root, study_name, beam_model_name, material_table_name, form=None, structures=None):
    """Render the setup page: structure/scorer matrix, in-field scorer, histories, basename.

    Reached twice -- straight after an upload, and again when :func:`convert` refuses a
    selection that could produce nothing (#105) -- so the two renders cannot drift apart.

    On the refusal the submitted values are carried back rather than reset.  Being returned to
    the 10^6 default after deliberately asking for 10^9, and not noticing, is exactly the sort
    of quietly wrong result this project exists to avoid.
    """
    form = form if form is not None else {}
    return render_template(
        "setup.html",
        structures=get_structures(root, study_name) if structures is None else structures,
        study_name=study_name,
        beam_model_name=beam_model_name,
        material_table_name=material_table_name,
        scorer_defs=SCORER_DEFS,
        output_basename=form.get("output_basename") or "topas",
        nstat=form.get("nstat") or "1000000",
        nstat_custom=form.get("nstat_custom") or "",
        single_batch=bool(form.get("single_batch")),
        sources_mode=config.load().conversion.spot_mode == "sources",
        batches=config.BATCHES,
        # Checked by default on a fresh setup page; on a refusal, whatever was submitted -- the
        # form has to show the state the message is complaining about.
        keep_infield=bool(form.get("keep_infield")) if form else True,
        score_dlet=bool(form.get("score_dlet")),
        score_tlet=bool(form.get("score_tlet")),
        let_dose_threshold_percent=f"{config.load().export.let_dose_threshold * 100:g}",
        # The ticked structures per scorer.  Losing them on a refusal -- e.g. of an override --
        # turned the corrected resubmission into a run without out-of-field scoring.
        scored={sc["id"]: set(getattr(form, "getlist", lambda _: [])(f"score_{sc['id']}"))
                for sc in SCORER_DEFS},
        **_override_context(form, get_declared_overrides(root, study_name)),
    )


#: Shown at conversion when a run both scores structures and overrides materials, and as a hint
#: on the setup page.  Only a structure an override lies inside is affected; the report names
#: those once the structure masks exist (structure_metrics ``override_overlaps``).
OVERRIDE_SCORING_NOTE = (
    "With material overrides, a scored structure's dose (DoseToMedium) is approximate where an "
    "override lies inside it: its mass is computed from the CT numbers, not from the override's "
    "material. Affected structures are named with the results.")


def _offered_materials() -> tuple[str | None, list[str], list[str]]:
    """``(materials_file, site, offered)``: the site's materials.txt, the names it defines, and
    every material an override may use."""
    try:
        materials_file = overrides.materials_file_of(dicomexport_listing())
    except RuntimeError:
        materials_file = None
    site = overrides.site_materials(materials_file)
    return materials_file, site, [*site, *overrides.BUILTIN_MATERIALS, *overrides.GEANT4_MATERIALS]


def _override_context(form, declared) -> dict:
    """The material-override card: the materials on offer, and the rows to show.

    Without a readable config dir only TOPAS's built-in and Geant4's materials are offered; the
    upload page has already said why.  A fresh page starts with a row for each structure
    Eclipse overrides (#126); on a refusal the submitted rows come back.  Either way one spare
    row follows, and each row of an Eclipse structure says what Eclipse declared.
    """
    _, site, offered = _offered_materials()
    if "override_roi" in form:
        rows = [overrides.Row(roi, material, f"Eclipse: {declared[roi]}" if roi in declared else "")
                for roi, material in overrides.submitted_rows(form) if roi or material]
    else:
        rows = overrides.initial_rows(declared, config.load().overrides.eclipse_materials, offered)
    return {
        "site_materials": site,
        "builtin_materials": overrides.BUILTIN_MATERIALS,
        "geant4_materials": overrides.GEANT4_MATERIALS,
        "in_dropdown": set(site) | set(overrides.BUILTIN_MATERIALS),
        "other_value": overrides.OTHER,
        "override_scoring_note": OVERRIDE_SCORING_NOTE,
        "override_rows": rows + [overrides.Row()],
    }


@app.route("/upload", methods=["GET", "POST"])
def upload_files():
    folder_err = ensure_studies_root()
    if folder_err:
        flash(folder_err)
        return render_template("upload.html", **_upload_context()), 500

    if request.method == "POST":
        study_zip = request.files.get("study_zip")
        study_dir_files = [f for f in (request.files.getlist("study_dir") or []) if f and f.filename]

        # Beam model / CT-number-to-material table: a file of the site's dicomexport config
        # dir, named, or an upload.  "" is the "choose one" placeholder.
        bm_source = request.form.get("beam_model_source", "upload")
        beam_model = request.files.get("beam_model")
        material_table_source = request.form.get("material_table_source", "upload")
        material_table = request.files.get("material_table")

        # Validate input before creating anything on disk
        if not bm_source:
            flash("Choose a beam model.")
            return redirect(request.url)
        if not material_table_source:
            flash("Choose a CT-number-to-material table.")
            return redirect(request.url)
        bm_file = table_file = None
        if bm_source != "upload" or material_table_source != "upload":
            try:
                listing = dicomexport_listing()
                if bm_source != "upload":
                    bm_file = _config_file(listing, BEAM_MODELS, bm_source)
                if material_table_source != "upload":
                    table_file = _config_file(listing, CT_TO_MATERIAL, material_table_source)
            except (RuntimeError, ValueError) as e:
                flash(str(e))
                return redirect(request.url)
        if bm_source == "upload" and not (beam_model and beam_model.filename):
            flash("Beam model required — choose a built-in model or upload one.")
            return redirect(request.url)
        if material_table_source == "upload" and not (material_table and material_table.filename):
            flash("CT-number-to-material table required — choose a built-in table or upload one.")
            return redirect(request.url)
        if not study_zip and not study_dir_files:
            flash("Provide either a ZIP or a folder.")
            return redirect(request.url)
        if (study_zip and study_zip.filename) and study_dir_files:
            flash("Please choose either ZIP or Folder, not both.")
            return redirect(request.url)
        # The CT-number-to-material table decides every density.  One that TOPAS would read
        # out of bounds runs without an error and gives undefined densities, so check it now,
        # as it is chosen, not when the run is submitted (#131).
        if table_file is not None:
            table_name, table_bytes = table_file.name, table_file.read_bytes()
        elif material_table is not None:           # an upload, required above
            table_name, table_bytes = material_table.filename, material_table.read()
            material_table.stream.seek(0)          # saved into the study below
        else:
            table_name, table_bytes = "", b""
        if table_problems := ct_table.problems_in_bytes(table_bytes):
            for problem in table_problems:
                flash(f"CT-number-to-material table {table_name} cannot be used: {problem}.")
            return redirect(request.url)

        root = studies_root()
        try:
            study_name, study_path = studies.create_study(root, _upload_study_name(study_zip, study_dir_files))
        except (StudyError, ValueError) as e:
            flash(str(e))
            return redirect(request.url)

        # Everything below writes into the new study dir.  If any step fails we remove it
        # again, so a failed upload never leaves a half-populated study behind.
        try:
            dicom_dir = study_path / studies.DICOM_SUBDIR
            if study_zip and study_zip.filename:
                extract_zip(study_zip, dicom_dir)
            else:
                save_uploaded_directory(study_dir_files, dicom_dir)

            # Check the study *as uploaded*, so an error can name the real layout problem,
            # then normalise it: TOPAS reads DicomDirectory non-recursively, so every
            # modality has to sit in one directory (#52).
            intake = dicom_intake.scan(dicom_dir)
            problems = dicom_intake.validate(intake)
            if problems:
                raise UploadRejected(problems)
            notes = dicom_intake.warnings(intake)
            dicom_intake.flatten(intake)

            # Copy beam model and CT-number-to-material table into the study so it is self-contained:
            # deleting the study removes every input it depends on, and the generated
            # TOPAS file can reference the CT-number-to-material table by a relative path.
            if bm_file is None:
                beam_model_name = save_single_file(beam_model, study_path)
            else:
                beam_model_name = _copy_into_study(bm_file, study_path)
            if table_file is None:
                material_table_name = save_single_file(material_table, study_path)
            else:
                material_table_name = _copy_into_study(table_file, study_path)

            structures = get_structures(root, study_name)
            if not structures:
                raise ValueError("No RS-file or structures found!")
        # The audit line records the ATTEMPT and how many checks it failed -- deliberately not
        # the validation text.  Those messages are written for a person looking at the browser
        # and embed DICOM identifiers to be useful: `dicom_intake.validate` names the actual
        # PatientIDs when an upload mixes two patients.  Flashing that to the person holding
        # the data is right; accumulating it in the journal, which has a different retention
        # and a wider audience, is not.  The count is the audit-relevant fact; the reason is
        # already in front of whoever can act on it.
        except UploadRejected as e:
            shutil.rmtree(study_path, ignore_errors=True)
            audit.event("study.upload.rejected", study=study_name, failed_checks=len(e.problems))
            for problem in e.problems:
                flash(problem)
            return redirect(request.url)
        except Exception as e:
            shutil.rmtree(study_path, ignore_errors=True)
            audit.event("study.upload.rejected", study=study_name, error=e.__class__.__name__)
            flash(str(e) if str(e) else "Upload failed.")
            return redirect(request.url)

        # Only now is there a study on disk that survived extraction, DICOM validation and the
        # structure check.  Anything earlier would name a patient in an audit line for a
        # directory that was deleted again.
        audit.event("study.upload", study=study_name, structures=len(structures))

        for note in notes:
            flash(note)

        # Render the combined setup page (structure inclusion + scorer selection)
        return _setup_page(root, study_name, beam_model_name, material_table_name,
                           structures=structures)
    return render_template("upload.html", **_upload_context())


def run_conversion(params: ConversionParameters, selected_structures: list) -> ConversionResult:
    """Run dicomexport inside the run directory and collect the TOPAS files it wrote.

    dicomexport is invoked with ``cwd=params.run_dir`` and relative arguments, so the
    ``DicomDirectory`` path it bakes into the generated TOPAS input is relative and already
    correct for a TOPAS run started from that same directory.  The material table is pasted
    into each field (``-S``), so TOPAS never reads it from disk.  Nothing needs to be
    rewritten afterwards, and the study directory stays movable.

    Because the run directory was created empty moments ago, its ``*_field*.txt`` files
    are exactly this conversion's output -- no cross-directory search, no deduplication,
    and no way for a previous run's files to leak in (issue #41).
    """
    # -S pastes the table into each field, with its SHA-256, so the run's provenance and the
    # structure masses read what TOPAS reads (pregdos.topas_include).  It must be the first
    # -S: that is how the readers find it.  Once any -s/-S is given, dicomexport adds no
    # table of its own, so the table is always named.
    cmd = _dicomexport_cmd_prefix() + ["-b", params.beam_model_rel, "-S", params.material_table_rel]
    # Material overrides (#126): the site's materials pasted after the table -- never before
    # it, the readers take the first pasted file as the table -- then one option per
    # structure, in the order given, since TOPAS uses the first where structures overlap.
    if params.material_overrides and params.materials_file:
        cmd += ["-S", params.materials_file]
    for roi, material in params.material_overrides:
        cmd += ["--material-override", f"{roi}={material}"]
    # [conversion] spot_mode (#130) and the batch count, always passed explicitly so a change
    # of dicomexport's defaults can never change what PregDos computes.  Sources mode runs
    # BATCHES batches, whose spread is the uncertainty, or 1 when asked for a single batch.  dicomexport
    # refuses more than one in time-feature mode.  Progress, plan scaling and the uncertainty
    # read the resulting layout from the field's header.
    spot_mode = config.load().conversion.spot_mode
    batches = 1 if (spot_mode != "sources" or params.single_batch) else config.BATCHES
    cmd += ["--spot-mode", spot_mode, "--batches", str(batches)]
    cmd += ["--config-dir", dicomexport_config_dir()]
    if params.field_nr is not None:
        cmd += ["-f", str(params.field_nr)]
    if params.nstat is not None:
        cmd += ["-N", str(params.nstat)]
    # LET on the dose grid, next to the in-field dose scorer (#155).
    if params.dlet:
        cmd += ["--dlet"]
    if params.tlet:
        cmd += ["--tlet"]
    cmd += [params.dicom_rel, params.output_basename]

    # Without a timeout a hung conversion wedges this Flask worker for good.  0 means the
    # site has deliberately asked to wait forever.
    timeout = config.load().paths.dicomexport_timeout or None

    try:
        proc = subprocess.run(
            cmd, check=True, cwd=params.run_dir, env=os.environ.copy(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except subprocess.CalledProcessError as e:
        out = (e.stdout or "").strip()
        err = _without_shipped_defaults_note(e.stderr or str(e)).strip()
        msg = "".join([part for part in (err, out) if part])
        raise RuntimeError(f"Error running dicomexport: {msg}") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"dicomexport did not finish within {timeout} s and was killed. "
            f"Raise [paths] dicomexport_timeout if this study is simply large."
        ) from e
    except OSError as e:
        # A mistyped [paths] dicomexport must be a flashed message, not a 500.
        raise RuntimeError(f"Cannot run dicomexport ({cmd[0]}): {e}") from e

    out_files = sorted(p.name for p in Path(params.run_dir).glob(f"{params.output_basename}_field*.txt"))
    if not out_files:
        raise RuntimeError("No output files generated by dicomexport.")

    return ConversionResult(
        out_files=out_files,
        study_name=params.study_name,
        run_id=Path(params.run_dir).name,
        selected_structures=list(selected_structures),
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


@app.route("/convert", methods=["POST"])
def convert():
    root = studies_root()
    study_name = request.form["study_name"]
    beam_model_name = secure_filename(request.form["beam_model_name"])
    material_table_name = secure_filename(request.form["material_table_name"])

    # Any structure with at least one scorer checked is scored.  The matrix selection is
    # the selection mechanism: each checked cell becomes a scorer block carrying
    # OnlyIncludeIfInRTStructure, so TOPAS computes only the structures chosen here.
    selected_structures = sorted({
        s
        for sc_def in SCORER_DEFS
        for s in request.form.getlist(f'score_{sc_def["id"]}')
        if s
    })

    nstat_val = request.form.get("nstat", "1000000")
    try:
        nstat = int(request.form.get("nstat_custom", "").strip()) if nstat_val == "custom" else int(nstat_val)
        if nstat < 1:
            raise ValueError
    except ValueError:
        flash("Invalid number of primaries — must be a positive integer.")
        return redirect(url_for("upload_files"))

    raw_basename = (request.form.get("output_basename") or "topas").strip()
    output_basename = secure_filename(raw_basename)
    if not output_basename or output_basename != raw_basename or "." in output_basename:
        flash("Invalid output basename — use letters, digits, underscores, and hyphens only.")
        return redirect(url_for("upload_files"))
    if output_basename.lower().startswith(rtdose.FIELD_DOSE_PREFIX.removesuffix("_field").lower()):
        # The RTDOSE export writes rtdose_field<nn>.dcm, which is what TOPAS would name the
        # dose cube of field <nn> under this basename: the export would overwrite the cubes.
        # Every name starting so is reserved, since the LET exports are rtdose_dlet_field<nn>.dcm
        # and so on (#155).  Case-insensitively, since "RTDOSE" is the same file on a
        # case-insensitive file system.
        flash(f'The output basename "{output_basename}" is reserved for the RTDOSE export; choose another.')
        return _setup_page(root, study_name, beam_model_name, material_table_name, request.form)

    # The scorer config is built here, before anything exists on disk, because one combination
    # of it and the structure matrix produces nothing at all: no structures ticked strips every
    # out-of-field scorer, and `keep_infield` unticked makes `append_scorers` drop the
    # DoseToWater scorer dicomexport wrote.  Such a run is submittable today and burns its
    # SLURM hours to yield no dose cube and no scorer results -- so refuse it at the setup
    # page, naming what to tick, rather than after the fact (#105).
    scorer_config = scorer_config_from_form(request.form)
    if not selected_structures and not scorer_config.keep_infield:
        flash("Nothing would be scored, so this run could produce no results at all. "
              "Tick the in-field dose scorer to get a dose cube, or at least one quantity "
              "for one structure to get scorer results.")
        return _setup_page(root, study_name, beam_model_name, material_table_name, request.form)
    # LET is scored in the in-field scorer block, which `keep_infield` unticked removes whole,
    # and the plan dLET is weighted by each field's dose cube (#155).
    dlet, tlet = bool(request.form.get("score_dlet")), bool(request.form.get("score_tlet"))
    if (dlet or tlet) and not scorer_config.keep_infield:
        flash("LET needs the in-field dose scorer: the LET is scored on its grid, and the "
              "plan dLET is weighted by each field's dose. Tick it, or untick LET.")
        return _setup_page(root, study_name, beam_model_name, material_table_name, request.form)

    # Material overrides (#126), checked against what the setup page offered, before anything
    # exists on disk.  The config dir is listed only when a row has a material.
    material_overrides: list = []
    materials_file = None
    if any(material for _, material in overrides.submitted_rows(request.form)):
        materials_file, _, offered = _offered_materials()
        try:
            material_overrides = overrides.from_form(
                request.form, get_structures(root, study_name), offered)
        except (ValueError, StudyError) as e:
            flash(str(e))
            return _setup_page(root, study_name, beam_model_name, material_table_name, request.form)

    try:
        study_path = studies.study_path(root, study_name)
        run_id, run_dir = studies.create_run(root, study_name)
    except StudyError as e:
        flash(str(e))
        return redirect(url_for("upload_files"))

    params = ConversionParameters(
        study_name=study_name,
        run_dir=str(run_dir),
        dicom_rel=studies.relative_to_run(studies.dicom_path(root, study_name), run_dir),
        beam_model_rel=studies.relative_to_run(study_path / beam_model_name, run_dir),
        material_table_rel=studies.relative_to_run(study_path / material_table_name, run_dir),
        output_basename=output_basename,
        field_nr=None,
        nstat=nstat,
        single_batch=bool(request.form.get("single_batch")),
        dlet=dlet,
        tlet=tlet,
        material_overrides=material_overrides,
        materials_file=materials_file if material_overrides else None,
    )

    try:
        result = run_conversion(params, selected_structures)
    except RuntimeError as err:
        # A failed conversion leaves nothing behind: the run dir is empty or partial.  Back to
        # the setup page with the choices kept: most refusals name one of them -- a structure
        # an override cannot use, say (#126) -- and the study itself is fine.
        shutil.rmtree(run_dir, ignore_errors=True)
        flash(str(err))
        return _setup_page(root, study_name, beam_model_name, material_table_name, request.form)

    # Inject the requested out-of-field scorer blocks, and optionally drop the in-field
    # DoseToWater scorer that dicomexport always writes.  Validated above, before the run dir.
    if scorer_config.scorers or not scorer_config.keep_infield:
        failures = []
        for fname in result.out_files:
            try:
                append_scorers(str(run_dir / fname), scorer_config)
            except Exception as err:
                failures.append((fname, err))
        if failures:
            # The user asked for scorers that could not be written.  Do not present the
            # conversion as successful: surface a visible error naming each affected file
            # and send the user back to try again (#36).
            shutil.rmtree(run_dir, ignore_errors=True)
            for name, err in failures:
                flash(f"Scorer post-processing failed for {name}: {err}")
            return redirect(url_for("upload_files"))

    prepass = None
    if selected_structures:
        try:
            prepass = structure_metrics.write_mask_prepass(
                run_dir / result.out_files[0], selected_structures,
                overridden=[roi for roi, _ in material_overrides])
        except Exception as err:
            shutil.rmtree(run_dir, ignore_errors=True)
            flash(f"Structure mask pre-pass setup failed: {err}")
            return redirect(url_for("upload_files"))

    for warning in _batch_statistics_warnings(run_dir, result.out_files):
        flash(warning)
    # dicomexport's warnings: spots rounded away, an RTSTRUCT's own overrides that no option
    # covers (#126).  They were discarded on success before.
    for line in _without_shipped_defaults_note(result.stderr or "").splitlines():
        if line.strip():
            flash(f"dicomexport: {_in_pregdos_terms(line.strip())}")
    if material_overrides and selected_structures:
        flash(OVERRIDE_SCORING_NOTE)

    # Only now is there a run directory that survived conversion, scorer injection and the
    # mask pre-pass.  Every failure above deletes it again.
    audit.event("run.convert", study=study_name, run=run_id,
                structures=len(selected_structures), histories=nstat)

    return render_template(
        "convert_success.html",
        out_files=result.out_files,
        prepass_file=prepass,
        study_name=result.study_name,
        run_id=result.run_id,
        selected_structures=result.selected_structures,
        partition_form=_partition_form(),
    )


# dicomexport prints this whenever it uses its shipped examples.  The upload page already
# says so, prominently, so it is not repeated with every conversion.
_SHIPPED_DEFAULTS_NOTE = "Using the defaults shipped with dicomexport"


# dicomexport's warnings speak its command line; the user here has a form.  "-N" is the number
# of primaries asked for, and "lower --batches" is the Single batch checkbox: the only batch
# counts PregDos runs are 10 and 1.
_CLI_TO_FORM = (
    (re.compile(r"\blower --batches\b"), "tick Single batch (no error bars)"),
    (re.compile(r"\bIncrease -N\b"), "Request more primaries"),
    (re.compile(r"\bat -N (\d+)"), r"at \1 primaries"),
    (re.compile(r"\bfor -N (\d+)"), r"for \1 requested"),
)


def _in_pregdos_terms(line: str) -> str:
    """A dicomexport warning, in the terms of the setup page rather than of its options."""
    for pattern, replacement in _CLI_TO_FORM:
        line = pattern.sub(replacement, line)
    return line


def _without_shipped_defaults_note(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(_SHIPPED_DEFAULTS_NOTE))


#: Protons per spot per batch below which a batched field is warned about.  The lowest
#: tested: 20 000 primaries over 659 spots in 10 batches still matched time-feature mode
#: within its uncertainty (#130).  Spot weights are rounded per batch, so fewer can distort
#: the field.
MIN_PROTONS_PER_SPOT_PER_BATCH = 3


def _batch_statistics_warnings(run_dir: Path, out_files: list) -> list[str]:
    """One message per batched field with fewer primaries than its batches were tested with."""
    messages = []
    for name in out_files:
        layout = results.parse_plan_scaling(run_dir / name)
        if layout is None or layout.spot_mode != "sources" or layout.runs < 2 or layout.spots < 1:
            continue
        needed = MIN_PROTONS_PER_SPOT_PER_BATCH * layout.spots * layout.runs
        if layout.requested_histories < needed:
            messages.append(
                f"{name}: {layout.requested_histories:,} primaries over {layout.spots:,} spots in "
                f"{layout.runs} batches is fewer than {MIN_PROTONS_PER_SPOT_PER_BATCH} protons per "
                f"spot per batch. Spot weights are rounded per batch, so the field may be "
                f"distorted. Use at least {needed:,} primaries, or tick Single batch (no error bars)."
            )
    return messages


@app.route("/download/<study>/<run_id>/<filename>")
def download_file(study, run_id, filename):
    """Download one generated TOPAS input file from a run directory."""
    try:
        run_dir = studies.run_path(studies_root(), study, run_id)
    except StudyError:
        flash("Invalid study path.")
        return redirect(url_for("upload_files"))
    safe_filename = secure_filename(filename)
    if not (run_dir / safe_filename).is_file():
        flash("File not found.")
        return redirect(url_for("upload_files"))
    audit.event("download.file", study=study, run=run_id, file=safe_filename)
    return send_from_directory(str(run_dir), safe_filename, as_attachment=True)


@app.route("/submit", methods=["POST"])
def submit_job():
    """Execute each generated TOPAS file, in place, in the run directory.

    The files are *not* copied anywhere.  Their ``DicomDirectory`` entry (and the
    ``includeFile`` of a field converted by dicomexport 1.x) is relative to the run directory
    they were generated in, so TOPAS must run with that directory as its working directory
    (see :mod:`pregdos.executor`).
    """
    root = studies_root()
    study_name = request.form["study_name"]
    run_id = request.form["run_id"]
    out_files = request.form.getlist("out_files")

    try:
        run_dir = studies.run_path(root, study_name, run_id)
    except StudyError:
        flash("Invalid study path.")
        return redirect(url_for("upload_files"))
    if not run_dir.is_dir():
        flash("Run directory not found.")
        return redirect(url_for("upload_files"))

    # Only a run that was never submitted.  A finished run submitted again would keep its
    # outputs, and TOPAS's Increment policy would write each batch next to the old one as
    # `..._Run_0000_1.csv` (#166).  Rerun clears the outputs first.
    status = _run_status(run_dir)
    if status != NOT_SUBMITTED:
        flash(f"Run {run_id} is {status}; it has been submitted already. Use Rerun to run it again.")
        return redirect(url_for("run_detail", study=study_name, run_id=run_id))
    partition, refused = _requested_partition()
    if refused:
        flash(f"Cannot submit: {refused}")
        return redirect(url_for("run_detail", study=study_name, run_id=run_id))

    # Validate every requested file up front, so a typo cannot start a partial run.
    valid_out_files = []
    missing = []
    for fname in out_files:
        safe_fname = secure_filename(fname)
        if (run_dir / safe_fname).is_file():
            valid_out_files.append(safe_fname)
        else:
            missing.append(safe_fname)
    if missing or not valid_out_files:
        for name in missing:
            flash(f"Error: File not found: {name}")
        if not valid_out_files:
            flash("Error: Nothing to submit.")
        return redirect(url_for("upload_files"))

    return _submit_topas_files(study_name, run_id, run_dir, valid_out_files, partition)


@app.route("/about")
def about():
    # TOPAS and Geant4 are interrogated at runtime (env/marker first, then the binary
    # itself), so the page reports what will actually run, not what was configured.
    env = versions.summary()
    env["pregdos"] = versions.canonical_package_version("pregdos", Path(__file__).resolve().parent.parent)
    env["update_check"] = config.load().network.update_check
    env["pregdos_latest"] = versions.latest_pregdos_release()
    env["pregdos_update_available"] = versions.newer_pregdos_release(env["pregdos"], env["pregdos_latest"])
    env["dicomexport"] = versions.dicomexport_version()
    return render_template(
        "about.html",
        versions=env,
        work_dir=studies_root(),
        run_retention_days=RUN_RETENTION_DAYS,
    )


# Funding acknowledgement logos, shown on the About page when present.  Absent files are
# simply not rendered, so a source checkout without them shows text rather than a broken image.
#
# `plate`: the logo is transparent with dark lettering, so it needs a light backing in dark
# mode.  The EU flag carries its own blue field and must not be plated.
_FUNDING_LOGOS = (
    {"file": "pianoforte-logo.png", "alt": "PIANOFORTE Partnership",
     "href": "https://pianoforte-partnership.eu/", "plate": True},
    {"file": "eu-flag.png", "alt": "Funded by the European Union",
     "href": None, "plate": False},
)


def _funding_logos() -> list[dict]:
    static_dir = Path(app.static_folder or "")
    return [logo for logo in _FUNDING_LOGOS if (static_dir / "img" / logo["file"]).is_file()]


NOT_SUBMITTED = "not submitted"


def _format_duration(seconds: float) -> str:
    """A rough human duration: "~2h 15m", "~45m", "~30s"."""
    seconds = int(max(seconds, 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"~{h}h {m}m"
    if m:
        return f"~{m}m"
    return f"~{s}s"


def _completion_clock(finish: datetime.datetime) -> dict:
    """Local wall-clock finish, split for a two-line box: ``{"time": "14:30", "date": "11 Jul"}``.

    Day-first date, European style.
    """
    return {"time": finish.strftime("%H:%M"), "date": f"{finish.day} {finish:%b}"}


def _finished_clock(run_dir: Path) -> dict | None:
    """Best available local finish time from TOPAS exit-code sentinel mtimes."""
    sentinels = list(run_dir.glob("*.exit_code"))
    if not sentinels:
        return None
    latest = max(p.stat().st_mtime for p in sentinels)
    return _completion_clock(datetime.datetime.fromtimestamp(latest))


def _requested_histories(run_dir: Path) -> int | None:
    """Requested primary-history count (nstat) for a run, from its first field input."""
    for field_file in sorted(run_dir.glob("*_field*.txt")):
        try:
            scaling = results.parse_plan_scaling(field_file)
        except Exception:
            scaling = None
        if scaling is not None:
            return scaling.requested_histories
    return None


def _run_status(run_dir: Path) -> str:
    """Status of one run, read entirely from files on disk (see :mod:`pregdos.executor`)."""
    if executor.read_run_metadata(run_dir) is None:
        return NOT_SUBMITTED
    return executor.run_status(run_dir)


def _download_name(study: str, run_id: str, suffix: str) -> str:
    """Attachment filename for a run's downloads: ``<study>__<run id><suffix>``.

    The doubled underscore separates the study name from the run id, which carries single
    underscores of its own (``run_20260821_101316``) -- without it the boundary is invisible.
    One helper for all three downloads so the ZIP, CSV and PDF cannot drift apart again.
    """
    return f"{secure_filename(study)}__{secure_filename(run_id)}{suffix}"


def _resolve_run(study, run_id):
    """Resolve a run directory from URL parameters, or return None."""
    try:
        run_dir = studies.run_path(studies_root(), study, run_id)
    except StudyError:
        return None
    return run_dir if run_dir.is_dir() else None


@app.route("/jobs")
def list_jobs():
    """Backwards-compatible alias for the results page."""
    return redirect(url_for("list_studies"))


def _study_tiles():
    """One tile per study, each listing its conversion runs and their status.

    Shared by the full page render and the fragment endpoint that refreshes it, so the two
    cannot disagree about what is running.  Returns the tiles and whether anything is still
    in flight, which is what tells the client to keep polling.
    """
    root = studies_root()
    executor.start_next_local_run(root)
    tiles = []
    for study in studies.list_studies(root):
        runs = []
        for run_id in studies.list_runs(root, study):
            run_dir = studies.run_path(root, study, run_id)
            status = _run_status(run_dir)
            percent = eta = None
            # Only a running job needs its logs parsed for the pie and completion clock.
            if status == executor.RUNNING:
                prog = executor.run_progress(run_dir)
                total = sum(p.histories_total for p in prog)
                if total > 0:
                    percent = round(100 * sum(p.histories_done for p in prog) / total)
                info = executor.read_run_metadata(run_dir)
                finish = executor.estimate_completion_time(prog, info.submitted if info else None)
                eta = _completion_clock(finish) if finish else None
            elif status in (executor.COMPLETED, executor.FAILED, executor.CANCELED):
                eta = _finished_clock(run_dir)
            runs.append({
                "run_id": run_id,
                "status": status,
                "percent": percent,
                "eta": eta,
                "histories": _requested_histories(run_dir),
                "file_count": sum(1 for p in run_dir.iterdir() if p.is_file()),
            })
        active = any(r["status"] in (executor.RUNNING, executor.QUEUED) for r in runs)
        tiles.append({"name": study, "runs": runs, "active": active})
    # Newest task on top: sort studies by their most recent run id (run_YYYYmmdd_HHMMSS
    # sorts chronologically), studies with no runs last.
    tiles.sort(key=lambda t: max((r["run_id"] for r in t["runs"]), default=""), reverse=True)
    # Keep the page live while any run is in flight, like the detail page.
    return tiles, any(t["active"] for t in tiles)


@app.route("/studies")
def list_studies():
    """The tasks page: every study and its runs."""
    tiles, auto_refresh = _study_tiles()
    return render_template("studies.html", tiles=tiles, auto_refresh=auto_refresh)


@app.route("/studies/fragment")
def studies_fragment():
    """Just the studies list, for the in-page refresh (issue #79).

    ``active`` is false once nothing is running or queued, at which point the client stops
    polling.  There is no terminal reload here, unlike the task page: the whole of this page's
    content is in the fragment, so there is nothing left to fetch.
    """
    tiles, active = _study_tiles()
    return jsonify({
        "active": active,
        "html": render_template("_studies_list.html", tiles=tiles),
    })


TERMINAL_STATUSES = (executor.COMPLETED, executor.FAILED, executor.CANCELED)


def _live_state(run_dir: Path):
    """The part of the task page that changes while a run is going: status, ETR, per-field bars.

    Shared by the full page render and the fragment endpoint that refreshes it, so the two
    cannot disagree about what the run is doing.

    Returns the run metadata alongside the rest so callers do not read it a second time: this
    runs on every poll, and two reads of the same file could straddle a metadata update and
    describe two different states on one page.
    """
    info = executor.read_run_metadata(run_dir)
    status = _run_status(run_dir)
    field_progress = executor.run_progress(run_dir)
    etr = None
    if status == executor.RUNNING and info is not None:
        seconds = executor.estimate_remaining_seconds(field_progress, info.submitted)
        etr = _format_duration(seconds) if seconds is not None else None
    progress = [
        {
            "field": p.topas_file,
            # The TPS's name for the field, so it can be recognised (#129).
            "beam_name": results.field_beam_name(run_dir / p.topas_file),
            "status": p.status,
            "percent": round(100 * p.fraction),
            "histories_done": p.histories_done,
            "histories_total": p.histories_total,
            "runs_started": p.runs_started,
            "total_runs": p.total_runs,
            "failure": p.failure,
            "unit": p.unit,
            "initialising": p.initialising,
            "started": p.started,
        }
        for p in field_progress
    ]
    return info, status, etr, progress


def _render_results(run_dir: Path, study: str, run_id: str, status: str):
    """Render the scorer results block, and return it with the warnings parsing produced.

    Shared by the full page render and the poll fragment.  The table grows while a run is in
    flight -- each field writes its CSVs as it finishes -- so the fragment has to re-render it
    rather than let the page keep whatever was there at load time.

    Warnings are returned rather than flashed: the caller decides.  Flashing from the poll
    endpoint would queue a message in the session every 5 s and dump the backlog on the next
    page the user opened.
    """
    rows, warnings, plan_fractions = reporting.result_rows(run_dir, study, studies_root())
    groups = reporting.group_rows(rows, results.run_fields(run_dir))
    # Only a finished run has every field's cube, and only a run that scored the in-field grid
    # has any cube at all.  This is independent of `groups`: a dose-only run -- no structures
    # ticked -- has a cube and no scorer rows, and used to be reported as having produced
    # nothing at all because the download lived inside the `groups` branch (#105).
    can_export_dose = status == executor.COMPLETED and bool(rtdose.field_cubes(run_dir))
    # Whether the user asked for structure scorers at all.  `groups` cannot answer that: it is
    # equally empty when scorers *were* requested and their CSVs are missing or unreadable, and
    # telling that run "no structure scorers were selected" would be a lie.  The mask pre-pass
    # input is written if and only if at least one structure was ticked
    # (structure_metrics.write_prepass_input) and survives a rerun (_clear_run_outputs keeps
    # .txt files), so it is the durable record of the selection.
    dose_only = not (run_dir / structure_metrics.MASK_PREPASS_FILE).is_file()
    # A run that asked for LET and lacks a LET cube cannot be exported either (#155): say why
    # next to where the button would be, as for a missing dose cube.
    let_problem = None
    if can_export_dose:
        try:
            rtdose.let_cubes(run_dir)
        except rtdose.RTDoseError as exc:
            let_problem = str(exc)
    html = render_template(
        "_run_results.html",
        study=study,
        run_id=run_id,
        status=status,
        groups=groups,
        plan_fractions=plan_fractions,
        can_export_dose=can_export_dose,
        dose_only=dose_only,
        # A completed run can still be short a cube; the export would then sum what is there and
        # call it the whole course.  Say so next to the button, not only at download time.
        missing_cubes=rtdose.missing_field_cubes(run_dir) if can_export_dose else [],
        dose_bundle_name=rtdose.bundle_name(run_dir),
        # The LET the run scored (#155), read from its inputs, so the notes can say what the
        # export holds before it is built.
        dose_lets=[kind.label for kind in rtdose.let_requested(run_dir)] if can_export_dose else [],
        let_problem=let_problem,
        # The UIDs are minted when the export is built, which happens on first download and
        # not here -- rewriting six 11M-voxel grids on a page render would stall it.  So they
        # are shown once they exist, and the page says so in the meantime.
        dose_identity=rtdose.import_identity(run_dir) if can_export_dose else None,
    )
    return html, warnings


@app.route("/studies/<study>/<run_id>/progress")
def run_progress_fragment(study, run_id):
    """The live blocks of the task page -- progress and scorer results -- for the in-page refresh.

    The page used to call ``location.reload()`` every 5 s, which tore the document down,
    reset the scroll position and re-fetched every asset.  Swapping these fragments in leaves
    the rest of the page alone (issue #79).  ``terminal`` tells the client to stop polling
    and load the page once more, since a finished run gains action buttons and downloadable
    files that live outside both fragments.
    """
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        return jsonify({"error": "not found"}), 404
    executor.start_next_local_run(studies_root())
    info, status, etr, progress = _live_state(run_dir)
    results_html, _warnings = _render_results(run_dir, study, run_id, status)
    return jsonify({
        "status": status,
        "terminal": status in TERMINAL_STATUSES,
        "html": render_template(
            "_run_progress.html",
            status=status, etr=etr, progress=progress,
            backend=reporting.execution_field(info) if info else None,
            submitted=info.submitted if info else None,
            # A queued local run gets its notes only when it starts (#175).
            run_notes=info.notes if info else [],
        ),
        "results_html": results_html,
    })


@app.route("/studies/<study>/<run_id>")
def run_detail(study, run_id):
    """Scorer results for one run, plus its raw files.

    The CSVs are parsed at render time rather than at submit time: when /submit runs, the
    job has not produced anything yet.  Parsing a handful of single-voxel CSVs per page view
    costs nothing.
    """
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    executor.start_next_local_run(studies_root())

    info, status, etr, progress = _live_state(run_dir)
    results_html, warnings = _render_results(run_dir, study, run_id, status)
    for w in warnings:
        flash(f"Could not read scorer output: {w}")
    # Listed after the results: computing the structure metrics the first time turns TOPAS's
    # .bin masks into compact .npz ones (#175), and the page should link to what is there now.
    # Dot-files are PregDos's own bookkeeping (the RTDOSE export lock), not results.
    files = [{"name": p.name, "size": p.stat().st_size} for p in sorted(run_dir.iterdir())
             if p.is_file() and not p.name.startswith(".")]

    can_rerun = status in (executor.COMPLETED, executor.FAILED, executor.CANCELED)
    can_submit = status == NOT_SUBMITTED and bool(_run_input_files(run_dir))
    return render_template(
        "run_detail.html",
        study=study,
        run_id=run_id,
        status=status,
        # While work is in flight the page refreshes itself so the bars advance.
        auto_refresh=status in (executor.RUNNING, executor.QUEUED),
        progress=progress,
        etr=etr,
        results_html=results_html,
        files=files,
        backend=reporting.execution_field(info) if info else None,
        submitted=info.submitted if info else None,
        run_notes=info.notes if info else [],
        can_cancel=status in (executor.RUNNING, executor.QUEUED),
        can_rerun=can_rerun,
        can_submit=can_submit,
        can_move_up=status == executor.QUEUED and info is not None and info.backend == executor.LOCAL,
        logs=[f["name"] for f in files if f["name"].endswith(".log")],
        # Read only when there is a form to put it in: `sinfo` is not run on every poll.
        partition_form=_partition_form(info.partition if info else None) if can_rerun or can_submit else None,
    )


@app.route("/studies/<study>/<run_id>/report.csv")
def download_report(study, run_id):
    """Aggregate every scorer in the run into one plan-scaled CSV report."""
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))

    csv_text = reporting.build_report_csv(run_dir, study, run_id, studies_root())
    audit.event("download.report_csv", study=study, run=run_id)
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{_download_name(study, run_id, "_report.csv")}"',
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.route("/studies/<study>/<run_id>/report.pdf")
def download_pdf_report(study, run_id):
    """Aggregate scorer results into a fixed-layout archival PDF report."""
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))

    rows, warnings, plan_fractions = reporting.result_rows(run_dir, study, studies_root())
    audit.event("download.report_pdf", study=study, run=run_id)
    pdf = report_pdf.build_report_pdf(
        study=study,
        run_id=run_id,
        groups=reporting.group_rows(rows, results.run_fields(run_dir)),
        warnings=warnings,
        plan_fractions=plan_fractions,
        plan_uid=results.plan_uid(run_dir),
        generated_at=datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
        provenance=reporting.report_provenance(run_dir),
    )
    return Response(
        pdf,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{_download_name(study, run_id, "_report.pdf")}"',
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def _run_input_files(run_dir: Path) -> list[str]:
    """TOPAS field inputs for rerunning an existing conversion."""
    return sorted(p.name for p in run_dir.glob("*_field*.txt"))


def _clear_run_outputs(run_dir: Path) -> None:
    """Remove generated execution/result files before rerunning the same TOPAS inputs."""
    for path in run_dir.iterdir():
        if path.name in (executor.RUN_METADATA, executor.CANCEL_MARKER, structure_metrics.METRICS_FILE):
            path.unlink(missing_ok=True)
        elif (
            path.suffix in (".log", ".csv", ".dcm")
            or path.name.endswith(".exit_code")
            or (path.suffix == ".zip" and path.name.startswith("rtdose_"))      # former bundles
            or path.name == rtdose.bundle_name(run_dir)
        ):
            path.unlink(missing_ok=True)
        elif path.name.startswith("structure_mask_") and path.suffix in (".bin", ".binheader", ".npz"):
            path.unlink(missing_ok=True)


def _partition_form(selected: str | None = None) -> dict | None:
    """The partition dropdown of a submit form (#146), or None to show nothing.

    Nothing on the local backend: there is no choice to make.  When ``sinfo`` cannot be read,
    a note saying where the run goes instead; when nothing on offer is usable, a note saying
    so (the submission is then refused, see :func:`_requested_partition`).

    Only real partitions are listed, by name (#172): SLURM's default is not an option of its
    own, it is what is preselected.  The preselection is ``selected`` when on offer -- a
    rerun's last partition --, else ``[scheduler] partition``, else SLURM's default, else the
    first usable one.  A run that went to SLURM's default before this (``selected == ""``)
    gets the default, now named.
    """
    if executor.select_backend() != executor.SLURM:
        return None
    configured = config.load().scheduler.partition.strip()
    every = partitions.list_partitions()
    if every is None:
        return {"options": [], "selected": "",
                "note": f"Partition: {configured or 'SLURM default'} (the partition list could not be read)."}
    options = []
    for p in partitions.offered(every):
        described = p.describe()
        options.append({"value": p.name, "disabled": not p.up,
                        "label": f"{p.name} — {described}" if described else p.name})
    enabled = [o["value"] for o in options if not o["disabled"]]
    default = partitions.default_partition(every)
    preferred = (selected, configured, default.name if default else None)
    chosen = next((v for v in preferred if v and v in enabled), enabled[0] if enabled else "")
    note = None if enabled else "No partition this site offers is available, so the run cannot be submitted."
    return {"options": options, "selected": chosen, "note": note}


def _requested_partition() -> tuple[str | None, str | None]:
    """``(partition, refusal)`` from the submitted form (#146).

    The partition is None when the form posted none, and the run then goes to
    ``[scheduler] partition`` or SLURM's default, as before.  That target is checked all the
    same: a form posts no partition when nothing on offer was usable, too.  The list is read
    again here rather than trusted from the page: a form can be posted by hand, and a
    partition can go down in between.
    """
    if executor.select_backend() != executor.SLURM:
        return None, None
    if "partition" in request.form:
        name = request.form.get("partition", "").strip()
        return name, partitions.refusal(name, partitions.list_partitions())
    configured = config.load().scheduler.partition.strip()
    return None, partitions.refusal(configured, partitions.list_partitions())


def _submit_topas_files(study_name: str, run_id: str, run_dir: Path, out_files: list[str],
                        partition: str | None = None):
    """Submit a prepared run directory and flash the user-facing outcome.

    ``partition`` is the SLURM partition chosen for the run (#146); None leaves it to
    ``[scheduler] partition``.
    """
    # Every way out of this function records one event, so a caller that has already logged a
    # destructive step -- `run.rerun` clears the outputs before getting here -- is never the
    # last word in the journal on whether the work actually started.
    blocker = versions.submit_blocker()
    if blocker:
        audit.event("run.submit.rejected", study=study_name, run=run_id, reason="toolchain")
        flash(f"Cannot submit — {blocker}")
        return redirect(url_for("run_detail", study=study_name, run_id=run_id))

    topas_files = []
    prepass = structure_metrics.MASK_PREPASS_FILE
    if (run_dir / prepass).is_file():
        topas_files.append(prepass)
    topas_files.extend(out_files)

    if not topas_files:
        audit.event("run.submit.rejected", study=study_name, run=run_id, reason="nothing-to-submit")
        flash("Error: Nothing to submit.")
        return redirect(url_for("run_detail", study=study_name, run_id=run_id))

    # Whoever sbatch runs as must be able to write TOPAS output into a directory this
    # process created.  Follow the configured account rather than assuming `slurm`: a site
    # that submits as its own service account would otherwise have every field fail
    # immediately, unable to write into a directory handed to a different user.
    # An empty submit user means PregDos submits as itself, so the ownership is already right.
    if executor.select_backend() == executor.SLURM and (owner := executor.submit_user()):
        try:
            shutil.chown(run_dir, user=owner, group=owner)
        except (LookupError, PermissionError, OSError):
            pass  # not root, or no such account -- submitting as ourselves still works

    info = executor.submit_run(run_dir, topas_files, partition)
    # `errors` is how a partial submission reports itself: some fields queued, some refused.
    # Recording only the count that went in would make that look like a clean run.
    audit.event("run.submit" if info.fields else "run.submit.failed",
                study=study_name, run=run_id, backend=info.backend,
                fields=len(info.fields), errors=len(info.errors))

    if info.backend == executor.SLURM:
        for job in info.fields:
            flash(f"Submitted {job.topas_file} → SLURM job {job.ident}")
    elif info.fields:
        if any(job.ident for job in info.fields):
            flash(
                f"Running {len(info.fields)} field(s) locally in the background "
                f"(no SLURM found; pid {info.fields[0].ident}). Progress appears in the run directory."
            )
        else:
            flash(f"Queued {len(info.fields)} field(s) for local FIFO execution.")
    for note in info.notes:
        flash(note)
    for e in info.errors:
        flash(f"Error: {e}")
    return redirect(url_for("list_jobs"))


@app.route("/studies/<study>/<run_id>/cancel", methods=["POST"])
def cancel_run(study, run_id):
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    status = _run_status(run_dir)
    # A run with a live worker is cancellable whatever its aggregate status says.  When a
    # field failed, the run used to report "failed" while the shell carried on with the
    # remaining fields, and the UI then refused to stop it (issue #80).
    if status in (executor.RUNNING, executor.QUEUED) or executor.worker_alive(run_dir):
        executor.cancel_run(run_dir)
        audit.event("run.cancel", study=study, run=run_id)
        flash(f"Cancelled run {run_id}.")
    else:
        flash(f"Run {run_id} is {status}; nothing to cancel.")
    return redirect(url_for("run_detail", study=study, run_id=run_id))


@app.route("/studies/<study>/<run_id>/rerun", methods=["POST"])
def rerun_run(study, run_id):
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    status = _run_status(run_dir)
    if status in (executor.RUNNING, executor.QUEUED):
        flash(f"Run {run_id} is still {status}; cancel it before rerunning.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    out_files = _run_input_files(run_dir)
    if not out_files:
        flash("No TOPAS field input files found to rerun.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    # The export refuses a run whose recorded field has lost its input (#166); rerunning used
    # to delete that record together with run.json and then record the surviving fields as the
    # whole run, so the export check could never fire again and a one-field PLAN went out
    # silently.  Refuse before clearing anything: the outputs are the only remaining record
    # of what the missing field contributed.
    lost = sorted(results.run_fields(run_dir) - set(results.field_inputs(run_dir)))
    if lost:
        fields = ", ".join(str(number) for number in lost)
        audit.event("run.rerun.rejected", study=study, run=run_id, reason="missing-input")
        flash(
            f"Cannot rerun: the TOPAS input of field(s) {fields} is missing, though the run "
            f"submitted it, so a rerun would drop it from the plan while still calling the "
            f"result the whole course. Convert the study again.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    blocker = versions.submit_blocker()
    if blocker:
        flash(f"Cannot submit — {blocker}")
        return redirect(url_for("run_detail", study=study, run_id=run_id))
    # Checked before anything is cleared: a refused partition must leave the results as they are.
    partition, refused = _requested_partition()
    if refused:
        flash(f"Cannot rerun: {refused}")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    # `run.rerun` records the destructive half only -- the previous results are gone -- so it
    # is emitted once that has actually happened.  Whether the work then started is a separate
    # fact, and _submit_topas_files records it either way (`run.submit`, `run.submit.failed`,
    # `run.submit.rejected`).
    _clear_run_outputs(run_dir)
    audit.event("run.rerun", study=study, run=run_id, fields=len(out_files))
    return _submit_topas_files(study, run_id, run_dir, out_files, partition)


@app.route("/studies/<study>/<run_id>/submit", methods=["POST"])
def submit_converted_run(study, run_id):
    """Submit a run that was converted but never submitted (#157).

    Leaving the "TOPAS input files ready" page any way but "Submit Jobs" (e.g. "Convert
    another study") left a run with its field files and no ``run.json``, and nothing in the UI
    could start it.  Unlike Rerun there is nothing to clear, so no ``run.rerun`` event.
    """
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    status = _run_status(run_dir)
    if status != NOT_SUBMITTED:
        flash(f"Run {run_id} is {status}; it has been submitted already.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    out_files = _run_input_files(run_dir)
    if not out_files:
        flash("No TOPAS field input files found to submit.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))
    partition, refused = _requested_partition()
    if refused:
        flash(f"Cannot submit: {refused}")
        return redirect(url_for("run_detail", study=study, run_id=run_id))
    return _submit_topas_files(study, run_id, run_dir, out_files, partition)


@app.route("/studies/<study>/<run_id>/move-up", methods=["POST"])
def move_run_up(study, run_id):
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    if _run_status(run_dir) != executor.QUEUED:
        flash(f"Run {run_id} is not queued.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))
    if executor.move_local_run_up(studies_root(), run_dir):
        flash(f"Moved run {run_id} up in the local queue.")
    else:
        flash(f"Run {run_id} is already first in the local queue.")
    return redirect(url_for("run_detail", study=study, run_id=run_id))


@app.route("/studies/<study>/delete", methods=["POST"])
def delete_study(study):
    """Remove a study and everything under it.

    An unfinished run is cancelled first: TOPAS jobs take hours, and one left running would
    keep writing into a directory that has just been deleted.
    """
    root = studies_root()
    try:
        study_dir = studies.study_path(root, study)
    except StudyError:
        flash("Invalid study path.")
        return redirect(url_for("list_studies"))
    if not study_dir.is_dir():
        flash("Study not found.")
        return redirect(url_for("list_studies"))

    cancelled = 0
    for run_id in studies.list_runs(root, study):
        run_dir = studies.run_path(root, study, run_id)
        if _run_status(run_dir) in (executor.RUNNING, executor.QUEUED):
            executor.cancel_run(run_dir)
            cancelled += 1

    # `ignore_errors=True` can return with the directory still there.  Saying the patient data
    # was removed while it is still on disk is the one claim an audit log must not make, so
    # check, and tell the operator as well as the journal.
    shutil.rmtree(study_dir, ignore_errors=True)
    if study_dir.exists():
        audit.event("study.delete.failed", study=study, runs_cancelled=cancelled)
        flash(f"Could not delete study {study} — it is still on disk. Check the server log "
              f"and the permissions on the study directory.")
        return redirect(url_for("list_studies"))

    audit.event("study.delete", study=study, runs_cancelled=cancelled)
    if cancelled:
        flash(f"Cancelled {cancelled} unfinished run(s).")
    flash(f"Deleted study {study}.")
    return redirect(url_for("list_studies"))


@app.route("/studies/download/<study>/<run_id>/<filename>")
def download_job_file(study, run_id, filename):
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))
    safe = secure_filename(filename)
    # One existence check for both branches, before the event: a 404 served no bytes, and the
    # journal must not name a download that did not happen.
    if not (run_dir / safe).is_file():
        flash("File not found.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    audit.event("download.file", study=study, run=run_id, file=safe)
    if safe.endswith(".csv"):
        return Response(
            _served_bytes(run_dir / safe),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{safe}"'},
        )
    return send_from_directory(str(run_dir), safe, as_attachment=True)


# How much of a file to inspect for a scorer header.  A grid scorer's CSV can be millions of
# rows, so only the leading block is examined and the rest is streamed untouched.
_HEADER_SCAN_BYTES = 8192


def _served_bytes(path: Path):
    """Yield a run file's contents, with retired scorer names corrected in its header.

    The files on disk are left exactly as TOPAS wrote them -- they are the record of what ran.
    What leaves the server is corrected, so a downloaded CSV does not name a quantity that
    PregDos does not report (`AmBDose`, `AmbientDoseEquivalent`).
    """
    with open(path, "rb") as fh:
        head = fh.read(_HEADER_SCAN_BYTES)
        # Patch only whole lines, so a name is never split across the chunk boundary.
        cut = head.rfind(b"\n") + 1
        yield reporting.canonicalize_header_bytes(head[:cut]) + head[cut:]
        while block := fh.read(1 << 20):
            yield block


class _ZipStream:
    """A non-seekable sink for :class:`zipfile.ZipFile`, so the archive can be streamed.

    A run directory can hold gigabytes of dose cubes and MCPL files; buffering the whole ZIP
    in memory or staging it on disk would be wasteful and could exhaust RAM.  Because this
    object exposes ``write``/``tell`` but no ``seek``, ``ZipFile`` falls back to streaming
    mode (data descriptors) and we drain each chunk to the client as it is produced.
    """

    def __init__(self):
        self._buf = bytearray()
        self._pos = 0

    def write(self, data):
        self._buf.extend(data)
        self._pos += len(data)
        return len(data)

    def tell(self):
        return self._pos

    def flush(self):
        pass

    def close(self):
        """Part of the sink protocol ``ZipFile`` expects; there is nothing to release.

        ``ZipFile`` never calls this -- it was handed a file object, so it leaves closing to
        the caller -- but the method has to exist for the object to *be* a writable sink.
        """

    def drain(self) -> bytes:
        chunk = bytes(self._buf)
        self._buf.clear()
        return chunk


def _archive_members(files: list[Path]):
    """Yield each archive path and its byte stream, keeping each mask complete.

    The first results request can compact a mask after we list the run. Open the
    raw file and its header together before emitting either ZIP entry. On Linux
    both handles remain readable after unlink. If compaction won the race, its
    atomic rename guarantees that the compact file is already available.
    """
    listed = set(files)
    for path in files:
        if not path.name.startswith("structure_mask_") or path.suffix not in (".bin", ".binheader"):
            yield path, _served_bytes(path)
            continue

        compact = path.with_suffix(".npz")
        if compact in listed or (path.suffix == ".binheader" and path.with_suffix(".bin") in listed):
            continue
        header = path.with_suffix(".binheader")
        pair = [path, header] if header != path and header in listed else [path]
        with ExitStack() as stack:
            try:
                opened = [(p, stack.enter_context(p.open("rb"))) for p in pair]
            except FileNotFoundError:
                if not compact.is_file():
                    raise
                yield compact, _served_bytes(compact)
            else:
                for member, source in opened:
                    yield member, iter(partial(source.read, 1 << 20), b"")


@app.route("/studies/<study>/<run_id>/archive")
def download_full_run(study, run_id):
    """Stream the entire run directory as a ZIP, for archival before the run is reaped.

    Runs live on transient storage (see ``RUN_RETENTION_DAYS``); this lets a user pull every
    file -- TOPAS inputs, logs, dose cubes, scorer CSVs -- in one download.  The ZIP is built
    and streamed chunk by chunk so a multi-gigabyte run does not have to fit in memory or be
    staged on disk first.
    """
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))

    # Take the list between compactions. A slow client must never hold the metrics
    # lock while the ZIP streams, so resolve each mask again in _archive_members.
    has_prepass = (run_dir / structure_metrics.PREPASS_FILE).is_file()
    with structure_metrics.metrics_lock(run_dir) if has_prepass else nullcontext():
        files = sorted(p for p in run_dir.rglob("*") if p.is_file()
                       and not (p.name.startswith("structure_mask_") and p.name.endswith(".tmp.npz"))
                       and p.name != structure_metrics.METRICS_FILE + ".tmp")
    if not files:
        flash("This run has no files to archive yet.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))
    audit.event("download.archive", study=study, run=run_id, files=len(files))

    def generate():
        stream = _ZipStream()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, blocks in _archive_members(files):
                # Nest everything under a `<run_id>/` folder so the archive unpacks tidily.
                arcname = f"{run_id}/{path.relative_to(run_dir).as_posix()}"
                with zf.open(arcname, "w") as dest:
                    for block in blocks:
                        dest.write(block)
                        if chunk := stream.drain():
                            yield chunk
                if chunk := stream.drain():
                    yield chunk
        if chunk := stream.drain():
            yield chunk

    download_name = _download_name(study, run_id, ".zip")
    return Response(
        stream_with_context(generate()),
        mimetype="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            # Patient DICOM -- match the CSV/PDF endpoints and keep it out of shared caches.
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.route("/studies/<study>/<run_id>/rtdose")
def download_rtdose_bundle(study, run_id):
    """Build (once) and serve the Eclipse import bundle: an RTPLAN copy and every dose (#125).

    The cubes are built on demand rather than at render time.  Rewriting six 11M-voxel grids
    would stall the results page, and it is only worth doing for someone who actually wants to
    import them.  Once built they also appear in the run's file list.

    Refused on an unfinished run: ``postprocess`` sums the cubes that exist, so a partial run
    would yield a PLAN dose quietly missing its remaining fields.
    """
    run_dir = _resolve_run(study, run_id)
    if run_dir is None:
        flash("Run directory not found.")
        return redirect(url_for("list_studies"))

    if _run_status(run_dir) != executor.COMPLETED:
        flash("The run must finish before its dose can be exported — a partial plan dose "
              "would silently omit the fields that have not run.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    _, warnings = rtdose.ensure_dose_export(run_dir)
    for warning in warnings:
        flash(f"Could not build the RTDOSE export: {warning}")
    if warnings:
        # Never a bundle the export just failed to build (#166).
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    # `<study>__<run id>_rtdose.zip`, on disk as downloaded: the Eclipse users tell bundles apart
    # by it, and the zip unpacks to a folder of the same name (#156, #158).
    bundle = rtdose.bundle_name(run_dir)
    if not (run_dir / bundle).is_file():
        if not warnings:
            flash("This run has no in-field dose cube to export. Re-convert with the in-field "
                  "dose scorer enabled.")
        return redirect(url_for("run_detail", study=study, run_id=run_id))

    audit.event("download.rtdose", study=study, run=run_id)
    response = send_from_directory(str(run_dir), bundle, as_attachment=True)
    # Patient DICOM -- match the CSV/PDF endpoints and keep it out of shared caches.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(
        prog="pregdos-web",
        description="Serve the PregDos web interface.",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="TOML config file. Replaces the /etc/pregdos and ~/.config/pregdos stack "
             f"rather than merging onto it. See also ${config.CONFIG_ENV}.",
    )
    parser.add_argument("--host", metavar="ADDR", help="Interface to bind. Overrides [server] host.")
    parser.add_argument("--port", type=int, metavar="N", help="TCP port to listen on. Overrides [server] port.")
    parser.add_argument("--workers", type=int, default=1, help="Gunicorn worker processes (default: 1).")
    parser.add_argument("--threads", type=int, default=8, help="Request threads per worker (default: 8).")
    args = parser.parse_args(argv)
    if os.name == "nt":
        parser.error("Gunicorn requires Unix; run pregdos-web under WSL2 or Docker on Windows.")
    if args.workers < 1 or not 1 <= args.threads <= 128:
        parser.error("--workers must be positive and --threads must be between 1 and 128")
    if args.config:
        config.set_config_path(args.config)

    configure_logging()

    # Fail before binding a port: a bad config should be a startup error naming the file and
    # the key, not a 500 on whichever page first happens to read it.
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        parser.error(str(exc))

    # The module was imported to reach main(), so the import-time read above happened before
    # --config was known.  Redo it now.
    _apply_config()

    # Upgrade the import-time per-process key to one that survives a restart.  Only main()
    # does this, so importing the module never writes to the state directory.
    try:
        logging.getLogger(__name__).info("%s", ensure_secret_key())
    except (OSError, RuntimeError) as exc:
        parser.error(str(exc))

    # A flag beats the file: it is the more explicit, per-invocation signal, exactly as
    # --config beats $PREGDOS_CONFIG.  `is not None` rather than `or`, so --port 0 (bind an
    # ephemeral port) stays expressible even though the config file rejects it.
    host = args.host if args.host is not None else cfg.server.host
    port = args.port if args.port is not None else cfg.server.port
    if not 0 <= port <= 65535:
        parser.error(f"--port {port} is not a valid port (0-65535)")

    # config validated this against [server] host, but --host never passes through config
    # validation at all -- so a loopback config launched with `--host 0.0.0.0` would put a
    # password form on the network in clear.  Check the interface actually about to be bound.
    if reason := config.insecure_auth_reason(
        cfg.auth.method, host, cfg.server.ssl_cert, cfg.auth.allow_insecure_http
    ):
        parser.error(reason)

    # Fail before binding, for the same reason the config is read first: a password file that
    # does not exist should name itself at startup, not present as a login page that rejects
    # everybody with nothing in the journal to say why.
    if auth.is_enabled(cfg):
        if problem := auth.get_backend(cfg).preflight():
            parser.error(problem)
    logging.getLogger(__name__).info("%s", auth.describe_policy(cfg))

    # Read the certificate before binding, for the same reason the config is validated first:
    # a missing file should name itself, not surface as a Werkzeug traceback on the first
    # HTTPS request.  config._validate_values has already refused half a pair.
    if cfg.server.ssl_cert:
        for role, value in (("ssl_cert", cfg.server.ssl_cert), ("ssl_key", cfg.server.ssl_key)):
            if not Path(value).is_file():
                parser.error(f"[server] {role}: {value} does not exist or is not a file")
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cfg.server.ssl_cert, cfg.server.ssl_key)
        except (OSError, ValueError) as exc:
            parser.error(f"[server] could not load TLS certificate/key: {exc}")

    if os.environ.get("PREGDOS_DEBUG"):
        logging.getLogger(__name__).warning("PREGDOS_DEBUG is ignored; pregdos-web uses Gunicorn.")
    from .server import serve
    serve(app, host=host, port=port, certfile=cfg.server.ssl_cert or None,
          keyfile=cfg.server.ssl_key or None, workers=args.workers, threads=args.threads)


if __name__ == "__main__":
    main()
