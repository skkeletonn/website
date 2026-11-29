"""Wifiskeleton Drive: pages + JSON API.

Everything under /drive and /api/drive lives here (moved out of main.py).
Storage is in flp_store.py, the catalog in flps_data.py.
"""

import hmac
import html as html_lib
import logging
import os
import re
import secrets
import threading
import time
import hashlib
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlencode, urlparse, quote

import requests
from flask import (Blueprint, Response, g, jsonify, make_response, redirect,
                   render_template, request, session)

import flp_store
from config import make_meta, DRIVE_META_TAGS, DRIVE_ADMIN_META_TAGS
from flps_data import (FLP_CATEGORIES, FLP_DRIVE_FILE_ID, flps_data,
                       get_flp_by_id, process_flp_data)
from utils import inject_meta_tags

logger = logging.getLogger(__name__)
bp = Blueprint("drive", __name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# What people can suggest, what it's worth once accepted, and the Discord colour.
DRIVE_REQUEST_KINDS = {
    "name":         {"label": "Name",         "points": 10, "color": 0xC77DFF},
    "cover":        {"label": "Cover",        "points": 15, "color": 0x4CC9F0},
    "soundcloud":   {"label": "SoundCloud",   "points": 15, "color": 0xFFD166},
    "about":        {"label": "About",        "points": 10, "color": 0x80ED99},
    "credit":       {"label": "Credit",       "points": 5,  "color": 0xF28482},
    "instrumental": {"label": "Instrumental", "points": 5,  "color": 0xB8B8FF},
}
CREDIT_ROLES = ["Primary Artist", "Featured Artist", "Producer", "Writer", "Mix", "Master",
                "Cover Artist", "Sample", "Other"]

DRIVE_IP_COOLDOWN_SECONDS = 15
DRIVE_IP_HOURLY_CAP = 20
DRIVE_USER_DAILY_CAP = 15

SUGGESTION_WEBHOOK_URL = os.environ.get("SUGGESTION_WEBHOOK_URL")
DRIVE_ADMIN_KEY = os.environ.get("FLP_ADMIN_KEY", "")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")

_request_history = defaultdict(list)
_login_failures = defaultdict(list)
_register_history = defaultdict(list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _current_user():
    if "drive_user" not in g:
        uid = session.get("drive_uid")
        user = flp_store.get_user(uid) if uid else None
        if uid and not user:
            session.pop("drive_uid", None)
        g.drive_user = user
    return g.drive_user


def _is_editor(user):
    return bool(user and user.get("role") == "editor")


def _admin_key_ok(key):
    return bool(DRIVE_ADMIN_KEY) and hmac.compare_digest(str(key or ""), DRIVE_ADMIN_KEY)


def _err(msg, status=400):
    return jsonify({"ok": False, "error": msg}), status


def _need_login():
    user = _current_user()
    if not user:
        return None, _err("Log in to do that.", 401)
    return user, None


def _login(user):
    session.clear()
    session["drive_uid"] = user["uid"]
    session.permanent = True
    g.drive_user = user


def _base_url():
    base = os.environ.get("DRIVE_BASE_URL")
    if base:
        return base.rstrip("/")
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    return f"{proto}://{request.host}"


def _clean_url(raw, max_len=500):
    raw = (raw or "").strip()
    if not raw or len(raw) > max_len or re.search(r"\s", raw):
        return None
    try:
        p = urlparse(raw)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return raw


def _flp_lookup():
    """Returns (processed flps, {id: flp})."""
    flps = process_flp_data(flps_data, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    return flps, {f["id"]: f for f in flps}


def _flp_json(flps):
    """Compact per-project data the suggest modal uses to show what's there now."""
    return {f["id"]: {"n": f["display_name"], "file": f["filename"], "name": f["name"] or "",
                      "cover": f["cover"] or "", "sc": f["soundcloud"] or "", "about": f["about"] or "",
                      "inst": f["has_instrumental"]} for f in flps}


def _meta(title, desc, path, image=None):
    return make_meta(html_lib.escape(title, quote=True), html_lib.escape(desc, quote=True), path,
                     override_title=True, image=image)


@bp.app_template_filter("avatar_bg")
def avatar_bg(name):
    h = int(hashlib.md5((name or "?").lower().encode()).hexdigest()[:6], 16)
    hue = h % 360
    return f"linear-gradient(140deg,hsl({hue} 70% 62%),hsl({(hue + 48) % 360} 65% 46%))"


@bp.app_template_filter("ago")
def ago(value):
    try:
        dt = datetime.fromisoformat(str(value).replace(" ", "T")[:19])
    except ValueError:
        return ""
    secs = int((datetime.utcnow() - dt).total_seconds())
    if secs < 60:
        return "just now"
    for size, label in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400, "d"), (3600, "h"), (60, "m")):
        if secs >= size:
            return f"{secs // size}{label} ago"
    return ""


@bp.app_template_filter("joined")
def joined(value):
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T")[:19]).strftime("%b %Y")
    except ValueError:
        return ""


@bp.context_processor
def _inject():
    pending = session.get("g_pending")
    return {
        "user": _current_user(),
        "is_editor": _is_editor(_current_user()),
        "google_enabled": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET),
        "google_pending": bool(pending),
        "google_suggest": re.sub(r"[^A-Za-z0-9_.-]", "", (pending or {}).get("name", "").replace(" ", "_"))[:24],
        "request_kinds": DRIVE_REQUEST_KINDS,
        "credit_roles": CREDIT_ROLES,
    }


# ---------------------------------------------------------------------------
# Suggestions: validation + applying
# ---------------------------------------------------------------------------

def _clean_value(kind, raw):
    raw = (raw or "").strip()
    if kind == "name":
        v = re.sub(r"\s+", " ", raw)
        if not 1 <= len(v) <= 150:
            return None, "A name needs 1–150 characters."
        return v, None
    if kind == "cover":
        v = _clean_url(raw)
        if not v:
            return None, "Paste a direct image link that starts with https://"
        return v, None
    if kind == "soundcloud":
        v = _clean_url(raw)
        host = (urlparse(v).hostname or "").lower() if v else ""
        if not v or not (host == "soundcloud.com" or host.endswith(".soundcloud.com")):
            return None, "That doesn't look like a SoundCloud link."
        return v, None
    if kind == "about":
        v = raw.replace("\r\n", "\n")
        v = re.sub(r"\n{3,}", "\n\n", v)
        if not 10 <= len(v) <= 1200:
            return None, "About text needs 10–1200 characters."
        return v, None
    if kind == "instrumental":
        v = raw.lower()
        if v not in ("yes", "no"):
            return None, "Choose yes or no."
        return v, None
    if kind == "credit":
        name, _, role = raw.partition("|")
        name, role = re.sub(r"\s+", " ", name).strip(), role.strip()
        if not 1 <= len(name) <= 60:
            return None, "Add the collaborator's name (60 characters max)."
        if role not in CREDIT_ROLES:
            return None, "Pick a role from the list."
        return f"{name} | {role}", None
    return None, "Unknown suggestion type."


def _current_value(flp, kind):
    """What the site currently shows for this field, as comparable text."""
    if kind == "name":
        return flp.get("name") or ""
    if kind == "cover":
        return flp.get("cover") or ""
    if kind == "soundcloud":
        return flp.get("soundcloud") or ""
    if kind == "about":
        return flp.get("about") or ""
    if kind == "instrumental":
        return "yes" if flp.get("has_instrumental") else "no"
    return ""


def _soundcloud_artwork(url):
    """Fetch artwork for a SoundCloud track via the public oEmbed endpoint."""
    if not url or "soundcloud.com" not in url:
        return None
    try:
        r = requests.get("https://soundcloud.com/oembed", params={"url": url, "format": "json"}, timeout=8)
        if r.status_code == 200:
            return r.json().get("thumbnail_url")
    except Exception:
        pass
    return None


def _apply_request(req, flp, reviewer):
    """Write an accepted suggestion into the overrides and the history. Returns what changed."""
    kind, value, fid = req["kind"], req["value"], req["flp_id"]
    changes = []

    if kind == "credit":
        name, _, role = value.partition(" | ")
        credits = list(flp.get("credits") or [])
        if not any(c.get("name", "").lower() == name.lower() and c.get("role") == role for c in credits):
            credits.append({"name": name, "role": role})
        flp_store.save_override(fid, {"credits": credits})
        changes.append(("credit", None, f"{name} — {role}"))
    elif kind == "instrumental":
        flp_store.save_override(fid, {"has_instrumental": value == "yes"})
        changes.append(("instrumental", _current_value(flp, kind), value))
    else:
        flp_store.save_override(fid, {kind: value})
        changes.append((kind, _current_value(flp, kind), value))
        if kind == "soundcloud" and not flp.get("cover"):
            art = _soundcloud_artwork(value)
            if art:
                flp_store.save_override(fid, {"cover": art})
                changes.append(("cover", None, art))

    for k, old, new in changes:
        flp_store.add_history(fid, k, old, new, req.get("user_uid"), req.get("username"), reviewer, req["id"])
    return changes


def _decide(req, decision, reviewer, reason=None):
    """Accept or reject a pending suggestion. Returns (ok, message)."""
    if req["status"] != "pending":
        return False, "Already handled."
    _, by_id = _flp_lookup()
    flp = by_id.get(req["flp_id"])
    if not flp:
        return False, "That project no longer exists."
    status = "approved" if decision == "approve" else "rejected"
    if not flp_store.set_request_status(req["id"], status, reviewer, (reason or "")[:300] or None):
        return False, "Already handled."
    if decision == "approve":
        _apply_request(req, flp, reviewer)
        flp_store.award_points(req.get("user_uid"), req.get("points") or 0, req["kind"], req["flp_id"], req["id"])
    return True, status


def _notify_discord(user, flp, kind, value, notes):
    if not SUGGESTION_WEBHOOK_URL:
        return
    meta = DRIVE_REQUEST_KINDS[kind]
    embed = {
        "title": f"Drive suggestion: {meta['label']}",
        "description": f"**Project:** `{flp['filename']}` — {flp['display_name']}\n"
                       f"**{meta['label']}:** {value[:900]}\n"
                       f"**By:** {user['username']}\n"
                       f"**Notes:** {notes or '—'}",
        "color": meta["color"],
        "timestamp": datetime.utcnow().isoformat(),
    }

    def post():
        try:
            requests.post(SUGGESTION_WEBHOOK_URL, json={"username": "vadrifts", "embeds": [embed]}, timeout=8)
        except requests.RequestException as exc:
            logger.warning(f"Drive webhook failed: {exc}")

    threading.Thread(target=post, daemon=True).start()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@bp.route("/drive")
def drive_page():
    flps, by_id = _flp_lookup()
    activity = []
    for h in flp_store.get_history(limit=8):
        f = by_id.get(h["flp_id"])
        if f:
            activity.append({**h, "flp_name": f["display_name"]})
    html_content = render_template(
        "drive.html",
        flps=flps,
        flp_json=_flp_json(flps),
        categories=FLP_CATEGORIES,
        pending_counts=flp_store.pending_counts(),
        leaderboard=flp_store.get_leaderboard("all", 1, 10),
        activity=activity,
        total_requests=flp_store.total_requests(),
    )
    return inject_meta_tags(html_content, DRIVE_META_TAGS)


@bp.route("/drive/board")
def drive_board_fragment():
    """Leaderboard markup only; the /drive page swaps this in when you change tab or page."""
    period = request.args.get("period", "all")
    if period not in ("all", "month", "week"):
        period = "all"
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    return render_template("_drive_board.html", lb=flp_store.get_leaderboard(period, page, 10), period=period)


@bp.route("/drive/<flp_id>")
def drive_detail_page(flp_id):
    flps, by_id = _flp_lookup()
    flp = by_id.get(flp_id)
    if not flp:
        return jsonify({"error": "FLP not found"}), 404
    user = _current_user()
    reqs = flp_store.list_requests(flp_id=flp_id, viewer_uid=user["uid"] if user else None)
    pending = sorted([r for r in reqs if r["status"] == "pending"], key=lambda r: (-r["score"], -r["id"]))
    decided = [r for r in reqs if r["status"] in ("approved", "rejected")][:8]
    html_content = render_template(
        "drive_detail.html",
        flp=flp,
        flp_json=_flp_json([flp]),
        pending=pending,
        decided=decided,
        history=flp_store.get_history(flp_id, limit=15),
        scholars=flp_store.top_scholars(flp_id, 5),
    )
    desc = flp["about"][:160] if flp["about"] else f"Download the FL Studio project “{flp['display_name']}” from Wifiskeleton Drive."
    return inject_meta_tags(html_content, _meta(f"{flp['display_name']} — Wifiskeleton Drive", desc,
                                                f"/drive/{flp_id}", image=flp["cover"]))


@bp.route("/drive/u/<path:username>")
def drive_profile_page(username):
    profile = flp_store.get_user_by_name(username)
    if not profile:
        return render_template("drive_profile.html", profile=None), 404
    viewer = _current_user()
    mine = bool(viewer and viewer["uid"] == profile["uid"])
    _, by_id = _flp_lookup()
    rows = flp_store.list_requests(user_uid=profile["uid"], limit=60)
    if not mine:
        rows = [r for r in rows if r["status"] == "approved"]
    for r in rows:
        f = by_id.get(r["flp_id"])
        r["flp_name"] = f["display_name"] if f else r["flp_id"]
    html_content = render_template(
        "drive_profile.html", profile=profile, mine=mine, rows=rows[:30],
        stats=flp_store.user_stats(profile["uid"]),
    )
    return inject_meta_tags(html_content, _meta(f"{profile['username']} — Wifiskeleton Drive",
                                                f"{profile['username']} is a {profile['rank']} on Wifiskeleton Drive "
                                                f"with {profile['points']} points.", f"/drive/u/{quote(profile['username'])}"))


@bp.route("/drive/settings")
def drive_settings_page():
    user = _current_user()
    if not user:
        return redirect("/drive?login=1")
    _, by_id = _flp_lookup()
    rows = flp_store.list_requests(user_uid=user["uid"], limit=40)
    for r in rows:
        f = by_id.get(r["flp_id"])
        r["flp_name"] = f["display_name"] if f else r["flp_id"]
    resp = make_response(render_template(
        "drive_settings.html", rows=rows, stats=flp_store.user_stats(user["uid"]),
        name_cooldown_days=flp_store.NAME_COOLDOWN_DAYS,
        flash=request.args.get("g", ""),
    ))
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# Download (unchanged behaviour: proxy through the site, else redirect to Drive)
# ---------------------------------------------------------------------------

def _parse_drive_confirm(page):
    """Extract the action URL + hidden form fields from Drive's virus-scan confirm page."""
    action = None
    m = re.search(r'<form[^>]*action="([^"]+)"', page, re.IGNORECASE)
    if m:
        action = m.group(1).replace("&amp;", "&")
    fields = {}
    for tag in re.finditer(r"<input[^>]*>", page, re.IGNORECASE):
        t = tag.group(0)
        name = re.search(r'name="([^"]+)"', t, re.IGNORECASE)
        value = re.search(r'value="([^"]*)"', t, re.IGNORECASE)
        if name and value:
            fields[name.group(1)] = value.group(1)
    keep = {k: fields[k] for k in ("id", "export", "confirm", "uuid") if k in fields}
    if not action and not keep:
        return None
    return {"action": action, "params": keep}


@bp.route("/drive/download/<flp_id>")
def drive_download(flp_id):
    """Stream an FLP through the site; if Drive won't hand over the bytes, redirect to Drive."""
    _, by_id = _flp_lookup()
    flp = by_id.get(flp_id)
    if not flp:
        return jsonify({"error": "FLP not found."}), 404
    file_id = flp.get("drive_id") or FLP_DRIVE_FILE_ID
    filename = (flp.get("filename") or "flp") + ".zip"
    drive_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download"

    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"})
    resp = None
    try:
        resp = sess.get(drive_url, stream=True, timeout=60, allow_redirects=True)
        resp.raise_for_status()
        ct = resp.headers.get("Content-Type", "")
        if "text/html" in ct and "<form" in resp.text:
            confirm = _parse_drive_confirm(resp.text)
            resp.close()
            resp = None
            if confirm is None:
                return redirect(drive_url, code=302)
            params = dict(confirm.get("params") or {})
            params.setdefault("id", file_id)
            resp = sess.get(confirm.get("action") or drive_url, params=params, stream=True,
                            timeout=120, allow_redirects=True)
            resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning(f"Drive download fetch failed for {flp_id}: {exc}, redirecting to Drive")
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        return redirect(drive_url, code=302)

    if "text/html" in resp.headers.get("Content-Type", ""):
        resp.close()
        return redirect(drive_url, code=302)

    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": resp.headers.get("Content-Type", "application/octet-stream"),
        "Cache-Control": "no-store",
    }
    if resp.headers.get("Content-Length"):
        headers["Content-Length"] = resp.headers["Content-Length"]

    def generate():
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            resp.close()

    return Response(generate(), status=200, headers=headers)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

@bp.route("/api/drive/points")
def drive_points():
    user = _current_user()
    if not user:
        return jsonify({"ok": True, "username": "", "points": 0, "logged_in": False})
    return jsonify({"ok": True, "username": user["username"], "points": user["points"], "logged_in": True})


@bp.route("/api/drive/leaderboard")
def drive_leaderboard():
    period = request.args.get("period", "all")
    if period not in ("all", "month", "week"):
        period = "all"
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    return jsonify({"ok": True, "period": period, **flp_store.get_leaderboard(period, page, 10)})


@bp.route("/api/drive/account/register", methods=["POST"])
def drive_register():
    data = request.get_json(silent=True) or {}
    ip, now = _client_ip(), time.time()
    hist = [t for t in _register_history[ip] if now - t < 3600]
    _register_history[ip] = hist
    if len(hist) >= 5:
        return _err("Too many new accounts from this network. Try again later.", 429)
    user, err = flp_store.register_user(data.get("username"), data.get("password") or "")
    if err:
        return _err(err)
    _register_history[ip].append(now)
    _login(user)
    return jsonify({"ok": True, "username": user["username"], "points": user["points"]})


@bp.route("/api/drive/account/login", methods=["POST"])
def drive_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    key = (_client_ip(), username.lower())
    now = time.time()
    fails = [t for t in _login_failures[key] if now - t < 600]
    _login_failures[key] = fails
    if len(fails) >= 8:
        return _err("Too many attempts. Wait a few minutes and try again.", 429)
    user = flp_store.verify_user(username, data.get("password") or "")
    if not user:
        _login_failures[key].append(now)
        return _err("Wrong username or password.", 401)
    _login(user)
    return jsonify({"ok": True, "username": user["username"], "points": user["points"]})


@bp.route("/api/drive/account/logout", methods=["POST"])
def drive_logout():
    session.clear()
    return jsonify({"ok": True})


@bp.route("/api/drive/account/profile", methods=["POST"])
def drive_profile_update():
    user, resp = _need_login()
    if resp:
        return resp
    data = request.get_json(silent=True) or {}
    bio = avatar = None
    if "bio" in data:
        bio = (data.get("bio") or "").strip()
        if len(bio) > 280:
            return _err("Bio is 280 characters max.")
    if "avatar" in data:
        raw = (data.get("avatar") or "").strip()
        if raw:
            avatar = _clean_url(raw, 400)
            if not avatar or not avatar.startswith("https://"):
                return _err("Avatar needs to be an https:// image link.")
        else:
            avatar = ""
    flp_store.update_profile(user["uid"], bio=bio, avatar=avatar)
    return jsonify({"ok": True})


@bp.route("/api/drive/account/username", methods=["POST"])
def drive_username_update():
    user, resp = _need_login()
    if resp:
        return resp
    updated, err = flp_store.rename_user(user["uid"], (request.get_json(silent=True) or {}).get("username"))
    if err:
        return _err(err)
    return jsonify({"ok": True, "username": updated["username"]})


@bp.route("/api/drive/account/password", methods=["POST"])
def drive_password_update():
    user, resp = _need_login()
    if resp:
        return resp
    data = request.get_json(silent=True) or {}
    ok, err = flp_store.change_password(user["uid"], data.get("current"), data.get("new"))
    if not ok:
        return _err(err)
    return jsonify({"ok": True})


@bp.route("/api/drive/account/delete", methods=["POST"])
def drive_account_delete():
    user, resp = _need_login()
    if resp:
        return resp
    data = request.get_json(silent=True) or {}
    if (data.get("confirm") or "").strip().lower() != user["username"].lower():
        return _err("Type your username to confirm.")
    flp_store.delete_user(user["uid"])
    session.clear()
    return jsonify({"ok": True})


# ---- Google ---------------------------------------------------------------

@bp.route("/api/drive/account/google/start")
def google_start():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return redirect("/drive?g=off")
    mode = "link" if request.args.get("link") and _current_user() else "login"
    state = secrets.token_urlsafe(24)
    session["g_state"] = {"state": state, "mode": mode}
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _base_url() + "/api/drive/account/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params))


@bp.route("/api/drive/account/google/callback")
def google_callback():
    saved = session.pop("g_state", None)
    state, code = request.args.get("state", ""), request.args.get("code", "")
    if not saved or not code or not hmac.compare_digest(saved["state"], state):
        return redirect("/drive?g=fail")
    try:
        tok = requests.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": _base_url() + "/api/drive/account/google/callback",
            "grant_type": "authorization_code",
        }, timeout=10)
        tok.raise_for_status()
        info = requests.get("https://openidconnect.googleapis.com/v1/userinfo",
                            headers={"Authorization": "Bearer " + tok.json()["access_token"]}, timeout=10)
        info.raise_for_status()
        info = info.json()
    except Exception as exc:
        logger.warning(f"Google sign-in failed: {exc}")
        return redirect("/drive?g=fail")

    sub = info.get("sub")
    if not sub:
        return redirect("/drive?g=fail")
    email = info.get("email") if info.get("email_verified") else ""
    picture = info.get("picture") or ""

    if saved["mode"] == "link":
        me = _current_user()
        if not me:
            return redirect("/drive?login=1")
        ok, _ = flp_store.link_google(me["uid"], sub, email)
        return redirect("/drive/settings?g=" + ("linked" if ok else "taken"))

    existing = flp_store.get_user_by_google(sub)
    if existing:
        _login(existing)
        return redirect("/drive")
    session["g_pending"] = {"sub": sub, "email": email, "picture": picture, "name": info.get("name") or ""}
    return redirect("/drive?g=pick")


@bp.route("/api/drive/account/google/complete", methods=["POST"])
def google_complete():
    pending = session.get("g_pending")
    if not pending:
        return _err("Your Google sign-in expired. Try again.")
    user, err = flp_store.register_user((request.get_json(silent=True) or {}).get("username"), None, google=pending)
    if err:
        return _err(err)
    _login(user)
    return jsonify({"ok": True, "username": user["username"]})


@bp.route("/api/drive/account/google/unlink", methods=["POST"])
def google_unlink():
    user, resp = _need_login()
    if resp:
        return resp
    ok, err = flp_store.unlink_google(user["uid"])
    return jsonify({"ok": True}) if ok else _err(err)


# ---------------------------------------------------------------------------
# Suggestions, votes, review
# ---------------------------------------------------------------------------

@bp.route("/api/drive/request", methods=["POST"])
def submit_drive_request():
    user, resp = _need_login()
    if resp:
        return resp
    data = request.get_json(silent=True) or {}
    flp_id = (data.get("flp_id") or "").strip()
    kind = (data.get("kind") or "").strip()
    notes = (data.get("notes") or "").strip()[:300]

    if kind not in DRIVE_REQUEST_KINDS:
        return _err("Unknown suggestion type.")
    _, by_id = _flp_lookup()
    flp = by_id.get(flp_id)
    if not flp:
        return _err("Project not found.", 404)
    value, err = _clean_value(kind, data.get("value"))
    if err:
        return _err(err)
    if kind != "credit" and value.lower() == _current_value(flp, kind).lower():
        return _err("That's already what the page says.")

    dup = flp_store.find_pending_duplicate(flp_id, kind, value)
    if dup:
        if dup["user_uid"] != user["uid"]:
            flp_store.cast_vote(dup["id"], user["uid"], 1)
            return jsonify({"ok": True, "duplicate": True,
                            "message": "Someone already suggested this. Your upvote was added."})
        return _err("You already suggested this. It's waiting for review.")

    ip, now = _client_ip(), time.time()
    hist = [t for t in _request_history[ip] if now - t < 3600]
    _request_history[ip] = hist
    if hist and now - hist[-1] < DRIVE_IP_COOLDOWN_SECONDS:
        return _err(f"Slow down. Try again in {int(DRIVE_IP_COOLDOWN_SECONDS - (now - hist[-1])) + 1}s.", 429)
    if len(hist) >= DRIVE_IP_HOURLY_CAP:
        return _err("Hourly limit reached. Try again later.", 429)
    if flp_store.request_count_today(user["uid"]) >= DRIVE_USER_DAILY_CAP:
        return _err("Daily suggestion limit reached. Come back tomorrow.", 429)

    meta = DRIVE_REQUEST_KINDS[kind]
    rid = flp_store.add_request(flp_id, kind, value, notes, user["uid"], user["username"], meta["points"],
                                old_value=_current_value(flp, kind) or None)
    _request_history[ip].append(now)
    _notify_discord(user, flp, kind, value, notes)
    return jsonify({"ok": True, "request_id": rid, "points": meta["points"]})


@bp.route("/api/drive/request/withdraw", methods=["POST"])
def withdraw_request():
    user, resp = _need_login()
    if resp:
        return resp
    req = flp_store.get_request((request.get_json(silent=True) or {}).get("request_id"))
    if not req or req["user_uid"] != user["uid"]:
        return _err("Suggestion not found.", 404)
    if not flp_store.set_request_status(req["id"], "withdrawn", user["username"], "Withdrawn by author"):
        return _err("It was already reviewed.")
    return jsonify({"ok": True})


@bp.route("/api/drive/vote", methods=["POST"])
def vote_request():
    user, resp = _need_login()
    if resp:
        return resp
    data = request.get_json(silent=True) or {}
    try:
        rid, value = int(data.get("request_id")), int(data.get("value", 0))
    except (TypeError, ValueError):
        return _err("Bad vote.")
    if value not in (-1, 0, 1):
        return _err("Bad vote.")
    req = flp_store.get_request(rid)
    if not req or req["status"] != "pending":
        return _err("That suggestion is closed.")
    if req["user_uid"] == user["uid"]:
        return _err("You can't vote on your own suggestion.")
    return jsonify({"ok": True, "score": flp_store.cast_vote(rid, user["uid"], value)})


@bp.route("/api/drive/review", methods=["POST"])
def review_request():
    """Editors accept/reject from the project page."""
    user, resp = _need_login()
    if resp:
        return resp
    if not _is_editor(user):
        return _err("Only editors can do that.", 403)
    data = request.get_json(silent=True) or {}
    decision = data.get("decision")
    if decision not in ("approve", "reject"):
        return _err("Invalid decision.")
    req = flp_store.get_request(data.get("request_id"))
    if not req:
        return _err("Suggestion not found.", 404)
    if req["user_uid"] == user["uid"]:
        return _err("Ask another editor to review your own suggestion.", 403)
    ok, msg = _decide(req, decision, user["username"], data.get("reason"))
    return jsonify({"ok": True, "status": msg}) if ok else _err(msg)


# ---------------------------------------------------------------------------
# Admin (key based)
# ---------------------------------------------------------------------------

def _admin_guard():
    if not DRIVE_ADMIN_KEY:
        return None, _err("Drive admin is not configured.", 404)
    data = request.get_json(silent=True) or {}
    if not _admin_key_ok(data.get("key")):
        return None, _err("Invalid admin key.", 403)
    return data, None


@bp.route("/drive/admin")
def drive_admin_page():
    if not DRIVE_ADMIN_KEY:
        return jsonify({"error": "Drive admin is not configured."}), 404
    if not _admin_key_ok(request.args.get("key", "")):
        return render_template("drive_admin.html", authorized=False)
    flps, by_id = _flp_lookup()
    pending = flp_store.list_requests(status="pending")
    for r in pending:
        f = by_id.get(r["flp_id"])
        r["flp_name"] = f["display_name"] if f else r["flp_id"]
        r["flp_filename"] = f["filename"] if f else ""
    approved = flp_store.list_requests(status="approved", limit=30)
    html_content = render_template(
        "drive_admin.html", authorized=True, flps=flps, pending=pending, approved=approved,
        staff=flp_store.list_staff(),
    )
    resp = make_response(inject_meta_tags(html_content, DRIVE_ADMIN_META_TAGS))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@bp.route("/api/drive/admin/decide", methods=["POST"])
def drive_admin_decide():
    data, resp = _admin_guard()
    if resp:
        return resp
    decision = data.get("decision")
    if decision not in ("approve", "reject"):
        return _err("Invalid decision.")
    req = flp_store.get_request(data.get("request_id"))
    if not req:
        return _err("Request not found.", 404)
    ok, msg = _decide(req, decision, "admin", data.get("reason"))
    if not ok:
        return _err(msg)
    return jsonify({"ok": True, "status": msg, "bonus": req["points"] if decision == "approve" else 0})


@bp.route("/api/drive/admin/override", methods=["POST"])
def drive_admin_override():
    data, resp = _admin_guard()
    if resp:
        return resp
    flp_id = (data.get("flp_id") or "").strip()
    _, by_id = _flp_lookup()
    if flp_id not in by_id:
        return _err("FLP not found.", 404)
    override = {}
    for field in ("name", "cover", "soundcloud", "about"):
        if field in data and (data.get(field) or "").strip():
            override[field] = data[field].strip()
    if "has_instrumental" in data:
        override["has_instrumental"] = bool(data.get("has_instrumental"))
    if not override:
        return _err("Nothing to change.")
    flp_store.save_override(flp_id, override)
    return jsonify({"ok": True, "override": override})


@bp.route("/api/drive/admin/override/delete", methods=["POST"])
def drive_admin_override_delete():
    data, resp = _admin_guard()
    if resp:
        return resp
    flp_store.delete_override((data.get("flp_id") or "").strip())
    return jsonify({"ok": True})


@bp.route("/api/drive/admin/role", methods=["POST"])
def drive_admin_role():
    data, resp = _admin_guard()
    if resp:
        return resp
    role = data.get("role")
    if role not in ("member", "editor"):
        return _err("Role must be member or editor.")
    if not flp_store.set_role((data.get("username") or "").strip(), role):
        return _err("No account with that username.", 404)
    return jsonify({"ok": True})


@bp.route("/api/drive/admin/import-ids", methods=["POST"])
def drive_admin_import_ids():
    """Bulk-import per-FLP Drive file IDs from a pasted list (one per line):
    `filename, drive_id` | `filename drive_id` | `filename=drive_id` | `filename <drive share url>`."""
    data, resp = _admin_guard()
    if resp:
        return resp
    raw = (data.get("text") or "").strip()
    if not raw:
        return _err("Nothing to import.")

    name_to_id = {f.get("filename", "").strip().lower(): f.get("id") or f.get("filename", "") for f in flps_data}
    mapping, skipped = {}, []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        url_match = re.search(r"/file/d/([A-Za-z0-9_-]+)", line)
        if url_match:
            drive_id = url_match.group(1)
            prefix = line[:url_match.start()]
            prefix = re.split(r"https?://", prefix)[0] if "http" in prefix else prefix
            filename = prefix.strip().rstrip(",").strip()
        else:
            parts = re.split(r"[,\t=]|\s{2,}", line)
            if len(parts) >= 2:
                filename, drive_id = parts[0].strip(), parts[1].strip()
            else:
                skipped.append(line)
                continue
        flp_id = name_to_id.get(filename.lower()) if filename and drive_id else None
        if not flp_id:
            skipped.append(line)
            continue
        mapping[flp_id] = drive_id

    if not mapping:
        return jsonify({"ok": False, "error": "No lines matched a project filename. Check the format.",
                        "matched": 0, "skipped": skipped}), 400
    flp_store.set_drive_file_ids(mapping)
    return jsonify({"ok": True, "matched": len(mapping), "skipped": skipped})
