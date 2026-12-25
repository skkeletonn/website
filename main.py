import os
import re
import html as html_lib
import logging
import json
import secrets
import random
import time
import socket
import io
import tempfile
import mimetypes
import colorsys
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from markupsafe import Markup
from utils import inject_meta_tags as _inject_meta_tags, server_pinger
from functools import wraps, lru_cache
from flask import Flask, request, jsonify, send_file, redirect, send_from_directory, make_response, render_template, session, Response
from datetime import datetime, timedelta
from collections import defaultdict
from urllib.parse import urlparse, urlencode, parse_qs, unquote
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix

from config import *
from discord_keys_db import load_discord_keys, save_discord_keys
from youtube_grabber import YouTubeChannelFinder
from image_converter import convert_image_endpoint
from image_tools import (
    pixelate_endpoint, invert_endpoint, mirror_endpoint,
    rotate_endpoint, format_endpoint, remove_bg_endpoint,
)
from scripts_data import scripts_data, process_script_data
from flps_data import flps_data, FLP_CATEGORIES, process_flp_data, get_flp_by_id, FLP_DRIVE_FILE_ID
try:
    from flps_data import FLP_DRIVE_FOLDER_IDS
except ImportError:
    # Older flps_data.py without the folder map - folder-zip downloads
    # fall back to .flp-only. Don't let this crash the whole app.
    FLP_DRIVE_FOLDER_IDS = {}
from drive_ranks import DRIVE_RANKS, rank_info
import flp_store
import drive_search
import moderation
import avatar_tools
import sys as _sys, os as _os
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'templates'))
from projects_data import projects, project_categories, process_projects_data, get_spotlight_projects
from key_system import KeySystemManager
from verification_timer import VerificationTimer
from analytics_db import log_execution as log_execution_to_db, get_analytics as get_analytics_from_db
from guild_key_system import (
    get_guild_config, save_guild_config, init_guild_config,
    create_session, get_session, update_session, bind_session_ip,
    find_session_by_ip_and_profile, get_pending_session,
    create_guild_key, validate_guild_key,
    delete_guild_keys_by_user, get_guild_key_stats,
    cleanup_expired_guild_keys, get_destination_url,
    get_script_profile, get_profile_by_secret,
    SERVER_BASE_URL, MIN_COMPLETION_SECONDS
)
from guild_renewal_system import (
    CHECKPOINT_COUNT,
    complete_renewal_checkpoint,
    complete_static_renewal_step,
    format_renewal_timestamp,
    get_renewal_entitlement,
    get_renewal_session,
    get_renewal_status,
    start_renewal_checkpoint,
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Public names used by the shared templates and social previews.
_SITE_BRANDS = {
    "vadrifts.onrender.com": "Vadrifts",
    "valorium.onrender.com": "Valorium",
    "vastral.onrender.com": "Vastral",
}


def _site_brand():
    host = request.host.partition(":")[0].lower()
    return _SITE_BRANDS.get(host, "Vadrifts")


@app.context_processor
def site_brand_context():
    return {"site_brand": _site_brand()}


def inject_meta_tags(html_content, meta_tags):
    host = request.host.partition(":")[0].lower()
    if host in _SITE_BRANDS:
        meta_tags = meta_tags.replace("Vadrifts", _site_brand()).replace(
            "https://vadrifts.onrender.com", f"https://{host}")
    return _inject_meta_tags(html_content, meta_tags)

# Render proxies traffic to the container over HTTP and marks the real
# scheme/host with X-Forwarded-* headers. Trust those so request.host_url
# (used to build Google OAuth callback URLs) resolves to https:// —
# without this, the callback is built as http:// and Google refuses it
# ("site doesn't have a secure connection").
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


@app.errorhandler(500)
def _handle_500(exc):
    """Return JSON for API routes so a hidden server error surfaces the REAL
    cause instead of an HTML page the client can't parse (which the JS turns
    into a generic 'Server error.')."""
    import traceback
    # Flask wraps unhandled exceptions in InternalServerError; surface the
    # actual underlying exception so the client (and logs) show what failed.
    real = getattr(exc, "original_exception", None) or exc.__cause__ or exc
    logger.error("Unhandled 500 on %s: %s: %s\n%s", request.path, type(real).__name__, real, traceback.format_exc())
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": f"Server error: {type(real).__name__}: {real}"}), 500
    return "Internal server error", 500


@app.template_filter("mention_links")
def mention_links(text):
    escaped = html_lib.escape(str(text or ""), quote=True)
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9_.-]{3,24})")
    def replace(match):
        username = html_lib.escape(match.group(1), quote=True)
        return f'<a href="/drive/u/{username}" data-user="{username}">@{username}</a>'
    return Markup(pattern.sub(replace, escaped))

# Sessions (Wifiskeleton Drive accounts) need a secret key. Set SECRET_KEY in
# the environment (Render) so logins survive restarts. If it is NOT set we
# generate a random per-process key instead of using a hardcoded default — a
# known default would let anyone forge a signed session cookie and take over
# owner commands. Random means sessions don't survive a restart (users just
# re-login), which is far safer than a guessable constant.
if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
else:
    app.secret_key = secrets.token_hex(32)
    logging.getLogger(__name__).warning(
        "SECRET_KEY is not set — using a random per-process key. Sessions will "
        "not survive restarts and owner access depends on this. Set SECRET_KEY "
        "in Render to make it stable.")

# The owner account lives in env vars (set them in Render). It is created or
# refreshed on every startup, so changing OWNER_PASSWORD + redeploying resets it.
OWNER_USERNAME = (os.environ.get("OWNER_USERNAME") or "").strip()
OWNER_PASSWORD = os.environ.get("OWNER_PASSWORD") or ""
if OWNER_USERNAME and OWNER_PASSWORD:
    if len(OWNER_PASSWORD) < 10:
        logging.getLogger(__name__).warning("OWNER_PASSWORD is short; use at least 10 characters.")
    if not flp_store.ensure_owner(OWNER_USERNAME, OWNER_PASSWORD):
        logging.getLogger(__name__).error("Could not create/refresh the owner account.")
elif OWNER_USERNAME or OWNER_PASSWORD:
    logging.getLogger(__name__).warning("Set both OWNER_USERNAME and OWNER_PASSWORD to enable the owner account.")

GUILD_ID = os.environ.get("DISCORD_GUILD_ID", "1241797935100989594")

# Google Sign-In (OAuth 2.0). Optional — if client id/secret are set, a
# "Sign in with Google" button appears on the Drive auth modal.
GOOGLE_CLIENT_ID = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
GOOGLE_CLIENT_SECRET = (os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
GOOGLE_AUTH_ENABLED = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
GOOGLE_AUTH_SCOPE = "openid email profile"

# Google Drive API key. Optional — enables folder-zip downloads (a single
# .flp downloads fine without it, but zipping the whole FLP folder
# (flp + backups + audio/vocals) requires listing the folder via the API).
DRIVE_API_KEY = (os.environ.get("DRIVE_API_KEY") or "").strip()

# GitHub Releases-backed folder zips. Pre-built zips of each FLP folder are
# uploaded to a GitHub release once (locally, via build_github_releases.py).
# Downloads then 302-redirect to GitHub's CDN - instant, no Drive throttling,
# no Render disk, no build on demand. Format of GITHUB_REPO_FULL: "owner/repo".
GITHUB_REPO_FULL = (os.environ.get("GITHUB_REPO_FULL") or "").strip()
GITHUB_RELEASE_TAG = (os.environ.get("GITHUB_RELEASE_TAG") or "flp-zips").strip()
GITHUB_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip()

# Discord OAuth is used to prove which Discord account a Drive profile controls.
# Verified identities are an explicit allowlist of immutable Discord user IDs.
DISCORD_OAUTH_CLIENT_ID = (os.environ.get("DISCORD_OAUTH_CLIENT_ID") or "").strip()
DISCORD_OAUTH_CLIENT_SECRET = (os.environ.get("DISCORD_OAUTH_CLIENT_SECRET") or "").strip()
DISCORD_OAUTH_ENABLED = bool(DISCORD_OAUTH_CLIENT_ID and DISCORD_OAUTH_CLIENT_SECRET)
DISCORD_VERIFIED_USER_IDS = {x.strip() for x in (os.environ.get("DISCORD_VERIFIED_USER_IDS") or "").split(",") if x.strip().isdigit()}
# Fixed redirect URI for the Discord OAuth callback. Hardcoded to the
# deployed domain so the token exchange always sends exactly this value
# (must match the URI registered in the Discord Developer Portal, char
# for char). Override with DISCORD_OAUTH_REDIRECT_URI if the domain changes.
DISCORD_OAUTH_REDIRECT_URI = (os.environ.get("DISCORD_OAUTH_REDIRECT_URI") or "https://vadrifts.onrender.com/drive/auth/discord/callback").rstrip("/")

@app.context_processor
def drive_discord_template_config():
    return {"discord_oauth_enabled": DISCORD_OAUTH_ENABLED}

youtube_finder = YouTubeChannelFinder()
key_system = KeySystemManager()
verification_timer = VerificationTimer(min_verification_time=25)
verification_tokens = {}
checkpoint_tokens = {}
active_checkpoints = {}

API_SECRET = os.environ.get("API_SECRET")
# Strip so a pasted key with trailing whitespace/newline can't poison the
# Cloudflare siteverify call (surfaces as "invalid-input-secret").
TURNSTILE_SITE_KEY = (os.environ.get("TURNSTILE_SITE_KEY") or "").strip()
TURNSTILE_SECRET_KEY = (os.environ.get("TURNSTILE_SECRET_KEY") or "").strip()

DISCORD_KEY_API_SECRET = os.environ.get("DISCORD_KEY_API_SECRET")

feature_credits = {}

FEATURE_CONFIG = {
    "copy-art": {
        "name": "Copy Art Credits",
        "credits_per_unlock": 2,
        "icon": "🎨",
        "description": "Copy art with special brushes from other players",
        "workink_url": "https://work.ink/20yd/Vadrifts-StarvingArtists"
    }
}

usage_data = {}
copy_usage_data = {}


def sanitize_script(script):
    safe = dict(script)
    key_link = safe.get('key_link', '') or ''
    loot_link = safe.get('lootlabs_link', '') or ''
    linkvertise_link = safe.get('linkvertise_link', '') or ''
    safe['has_workink'] = 'work.ink' in key_link or safe.get('key_type') == 'work.ink'
    safe['has_lootlabs'] = bool(loot_link)
    safe['has_linkvertise'] = bool(linkvertise_link)
    safe['has_generic_key'] = bool(key_link) and not safe['has_workink']
    safe['has_key_system'] = safe['has_workink'] or safe['has_lootlabs'] or safe['has_linkvertise'] or safe['has_generic_key']
    # Discord key systems just point at the public server invite, so the front end
    # is allowed to keep that link. (Stripping it made the "Get Key" button call
    # window.open(undefined) -> about:blank.) Every other key_link stays hidden.
    if safe.get('key_type') != 'discord' or not key_link:
        safe.pop('key_link', None)
    safe.pop('lootlabs_link', None)
    safe.pop('linkvertise_link', None)
    return safe


def get_client_ip():
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    if client_ip and ',' in client_ip:
        client_ip = client_ip.split(',')[0].strip()
    return client_ip


_PROVIDER_REFERRER_HOSTS = (
    'work.ink',
    'lootdest.org', 'lootlabs.gg', 'loot-link.com', 'loot-links.com',
    'linkvertise.com', 'link-to.net', 'direct-link.net', 'linkvertise.net',
    'link-hub.net', 'link-center.net', 'up-to-down.net',
)


def _host_matches(host, domains):
    host = (host or '').lower().rstrip('.')
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


def is_valid_referrer(referer):
    """Match an actual provider hostname, never a substring in an attacker URL."""
    try:
        host = urlparse(referer or '').hostname
    except ValueError:
        return False
    return _host_matches(host, _PROVIDER_REFERRER_HOSTS)


@app.route('/debug-keys')
def debug_keys():
    keys = load_discord_keys()
    safe_keys = {}
    for k, v in keys.items():
        safe_keys[k[:8] + "..."] = {
            "discord_id": v.get("discord_id"),
            "expires_at": v.get("expires_at"),
            "expired": time.time() > v.get("expires_at", 0),
            "hwid": v.get("hwid"),
            "username": v.get("username")
        }
    return jsonify({
        "total_keys": len(keys),
        "guild_id_configured": GUILD_ID,
        "discord_token_set": bool(DISCORD_TOKEN),
        "keys": safe_keys
    })


def verify_turnstile(token, ip):
    try:
        response = requests.post('https://challenges.cloudflare.com/turnstile/v0/siteverify', data={
            'secret': (TURNSTILE_SECRET_KEY or '').strip(),
            'response': token,
            'remoteip': ip
        })
        result = response.json()
        if not result.get('success', False):
            # Log the full response (error-codes pinpoint domain/key mismatches)
            logger.warning(f"Turnstile verification failed: {result}")
        return result.get('success', False)
    except Exception as e:
        logger.error(f"Turnstile verification error: {str(e)}")
        return False


def turnstile_enforced():
    """Turnstile is enforced only when BOTH keys are configured.

    If the secret is set but the site key is missing, the widget can never
    render on the page, so demanding a token would deadlock sign-up. Warn and
    fail open instead so the site stays usable.
    """
    if TURNSTILE_SECRET_KEY and TURNSTILE_SITE_KEY:
        return True
    if TURNSTILE_SECRET_KEY and not TURNSTILE_SITE_KEY:
        logger.warning(
            "TURNSTILE_SECRET_KEY is set but TURNSTILE_SITE_KEY is missing - "
            "skipping captcha enforcement so sign-up stays usable."
        )
    return False


def require_api_key(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        if auth_header != API_SECRET:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated_function


def check_discord_membership(discord_id):
    try:
        headers = {
            "Authorization": f"Bot {DISCORD_TOKEN}"
        }
        url = f"https://discord.com/api/v10/guilds/{GUILD_ID}/members/{discord_id}"
        resp = requests.get(url, headers=headers, timeout=10)
        return resp.status_code == 200
    except:
        return False

@app.route('/debug-guild-keys')
def debug_guild_keys():
    from guild_key_system import guild_keys_collection, script_profiles_collection
    
    profiles = []
    if script_profiles_collection is not None:
        for doc in script_profiles_collection.find():
            profiles.append({
                "profile_id": doc["_id"],
                "guild_id": doc.get("guild_id"),
                "name": doc.get("name"),
                "key_type": doc.get("key_type"),
                "secret_preview": doc.get("api_secret", "")[:12] + "...",
                "enabled": doc.get("enabled"),
                "require_membership": doc.get("require_membership")
            })

    keys = []
    if guild_keys_collection is not None:
        for doc in guild_keys_collection.find():
            keys.append({
                "key_preview": doc["_id"][:8] + "...",
                "guild_id": doc.get("guild_id"),
                "profile_id": doc.get("profile_id"),
                "discord_id": doc.get("discord_id"),
                "discord_name": doc.get("discord_name"),
                "hwid": doc.get("hwid"),
                "expired": time.time() > doc.get("expires_at", 0),
                "expires_at": doc.get("expires_at")
            })

    return jsonify({
        "profiles": profiles,
        "keys": keys,
        "total_profiles": len(profiles),
        "total_keys": len(keys)
    })
    

@app.route('/api/feature-config/<feature_id>')
def get_feature_config(feature_id):
    if feature_id not in FEATURE_CONFIG:
        return jsonify({"error": "Feature not found"}), 404
    return jsonify(FEATURE_CONFIG[feature_id])


@app.route('/unlock/<feature_id>')
def feature_unlock_page(feature_id):
    if feature_id not in FEATURE_CONFIG:
        try:
            with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
                html_content = f.read()
            html_content = html_content.replace('{{PAGE_MODE}}', 'error')
            html_content = html_content.replace('{{ERROR_TITLE}}', 'Feature Not Found')
            html_content = html_content.replace('{{ERROR_MESSAGE}}', 'This feature does not exist or the link is invalid.')
            return html_content
        except FileNotFoundError:
            return jsonify({"error": "Template not found"}), 404

    try:
        with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
            html_content = f.read()
        html_content = html_content.replace('{{PAGE_MODE}}', 'unlock')
        html_content = html_content.replace('{{ERROR_TITLE}}', '')
        html_content = html_content.replace('{{ERROR_MESSAGE}}', '')
        html_content = html_content.replace('{{SUCCESS_ICON}}', '')
        html_content = html_content.replace('{{SUCCESS_NAME}}', '')
        html_content = html_content.replace('{{CREDITS_ADDED}}', '')
        html_content = html_content.replace('{{TOTAL_CREDITS}}', '')
        return html_content
    except FileNotFoundError:
        logger.error("feature-unlock.html template not found")
        return jsonify({"error": "Template not found"}), 404


@app.route('/start-unlock/<feature_id>')
def start_feature_unlock(feature_id):
    if feature_id not in FEATURE_CONFIG:
        return jsonify({"success": False, "error": "Feature not found"})
    client_ip = get_client_ip()
    verification_timer.start_timer(client_ip)
    logger.info(f"Feature unlock timer started for IP: {client_ip}, feature: {feature_id}")
    return jsonify({"success": True})


@app.route('/complete-unlock/<feature_id>')
def complete_feature_unlock(feature_id):
    if feature_id not in FEATURE_CONFIG:
        try:
            with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
                html_content = f.read()
            html_content = html_content.replace('{{PAGE_MODE}}', 'error')
            html_content = html_content.replace('{{ERROR_TITLE}}', 'Feature Not Found')
            html_content = html_content.replace('{{ERROR_MESSAGE}}', 'This feature does not exist.')
            return html_content, 404
        except FileNotFoundError:
            return jsonify({"error": "Template not found"}), 404

    client_ip = get_client_ip()
    referer = request.headers.get('Referer', '')
    config = FEATURE_CONFIG[feature_id]
    timer_check = verification_timer.check_timer(client_ip)

    if not timer_check['valid']:
        logger.warning(f"Invalid timer for feature unlock from IP: {client_ip}")
        try:
            with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
                html_content = f.read()
            html_content = html_content.replace('{{PAGE_MODE}}', 'error')
            html_content = html_content.replace('{{ERROR_TITLE}}', 'Access Denied')
            html_content = html_content.replace('{{ERROR_MESSAGE}}', 'Please start the unlock process from the proper page first.')
            return html_content, 403
        except FileNotFoundError:
            return jsonify({"error": "Template not found"}), 404

    if not is_valid_referrer(referer):
        logger.warning(f"Invalid referer for feature unlock from IP: {client_ip}")
        try:
            with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
                html_content = f.read()
            html_content = html_content.replace('{{PAGE_MODE}}', 'error')
            html_content = html_content.replace('{{ERROR_TITLE}}', 'Invalid Access')
            html_content = html_content.replace('{{ERROR_MESSAGE}}', 'You must complete the verification task to unlock credits.')
            return html_content, 403
        except FileNotFoundError:
            return jsonify({"error": "Template not found"}), 404

    verification_timer.mark_verified(client_ip)

    if client_ip not in feature_credits:
        feature_credits[client_ip] = {}
    if feature_id not in feature_credits[client_ip]:
        feature_credits[client_ip][feature_id] = 0

    credits_to_add = config.get("credits_per_unlock", 2)
    feature_credits[client_ip][feature_id] += credits_to_add
    new_total = feature_credits[client_ip][feature_id]

    logger.info(f"Feature '{feature_id}' credits granted to IP: {client_ip}, added: {credits_to_add}, total: {new_total}")

    try:
        with open('templates/feature-unlock.html', 'r', encoding='utf-8') as f:
            html_content = f.read()
        html_content = html_content.replace('{{PAGE_MODE}}', 'success')
        html_content = html_content.replace('{{SUCCESS_ICON}}', config.get('icon', '🎉'))
        html_content = html_content.replace('{{SUCCESS_NAME}}', config.get('name', 'Feature'))
        html_content = html_content.replace('{{CREDITS_ADDED}}', str(credits_to_add))
        html_content = html_content.replace('{{TOTAL_CREDITS}}', str(new_total))
        html_content = html_content.replace('{{ERROR_TITLE}}', '')
        html_content = html_content.replace('{{ERROR_MESSAGE}}', '')
        return html_content
    except FileNotFoundError:
        return jsonify({"error": "Template not found"}), 404


@app.route('/docs/arrayfield')
def arrayfield_docs():
    try:
        return render_template('arrayfield_docs.html')
    except Exception as e:
        logger.error(f"arrayfield_docs.html render failed: {e}")
        return jsonify({"error": "Documentation page not found"}), 404


@app.route('/check-credits/<feature_id>')
def check_feature_credits(feature_id):
    client_ip = get_client_ip()
    if client_ip not in feature_credits:
        return jsonify({"credits": 0})
    credits = feature_credits[client_ip].get(feature_id, 0)
    return jsonify({"credits": credits})


@app.route('/use-credit/<feature_id>')
def use_feature_credit(feature_id):
    client_ip = get_client_ip()
    if client_ip not in feature_credits:
        return jsonify({"success": False, "remaining": 0})
    current = feature_credits[client_ip].get(feature_id, 0)
    if current <= 0:
        return jsonify({"success": False, "remaining": 0})
    feature_credits[client_ip][feature_id] = current - 1
    logger.info(f"Credit used for '{feature_id}' by IP: {client_ip}, remaining: {current - 1}")
    return jsonify({"success": True, "remaining": current - 1})


@app.route('/')
def home():
    try:
        html_content = render_template('home.html', user=_user_ctx({}))
        return inject_meta_tags(html_content, HOME_META_TAGS)
    except Exception as e:
        logger.error(f"home.html render failed: {e}")
        return jsonify({"error": "Home page not found"}), 404


@app.route('/scripts')
def scripts_page():
    try:
        html_content = render_template('scripts.html', user=_user_ctx({}))
        return inject_meta_tags(html_content, SCRIPTS_META_TAGS)
    except Exception as e:
        logger.error(f"scripts.html render failed: {e}")
        return jsonify({"error": "Scripts page not found"}), 404

@app.route('/projects')
def projects_page():
    try:
        processed = process_projects_data(projects)
        html_content = render_template(
            'projects.html',
            projects=processed,
            categories=project_categories,
            spotlights=get_spotlight_projects(processed),
            user=_user_ctx({}),
        )
        return inject_meta_tags(html_content, PROJECTS_META_TAGS)
    except Exception as e:
        logger.error(f"projects.html render failed: {e}")
        return jsonify({"error": "Projects page not found"}), 404

@app.route('/start-verification')
def start_verification():
    client_ip = get_client_ip()
    verification_timer.start_timer(client_ip)
    logger.info(f"Verification timer started for IP: {client_ip}")
    return jsonify({"success": True, "message": "Timer started"})


@app.route('/script/<int:script_id>')
def script_detail(script_id):
    script = next((s for s in scripts_data if s['id'] == script_id), None)
    if not script:
        return jsonify({"error": "Script not found"}), 404
    try:
        html_content = render_template('script-detail.html', user=_user_ctx({}))
        meta_tags = f'''
    <meta property="og:title" content="{script['title']} - Vadrifts">
    <meta property="og:description" content="{script['description']}">
    <meta property="og:image" content="{script['thumbnail']}">
    <meta property="og:url" content="https://vadrifts.onrender.com/script/{script['id']}">
    <meta property="og:type" content="website">
    <meta property="og:site_name" content="Vadrifts">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:title" content="{script['title']} - Vadrifts">
    <meta name="twitter:description" content="{script['description']}">
    <meta name="twitter:image" content="{script['thumbnail']}">
    <meta name="theme-color" content="#9c88ff">'''
        return inject_meta_tags(html_content, meta_tags)
    except FileNotFoundError:
        logger.error("script-detail.html template not found")
        return jsonify({"error": "Script detail page not found"}), 404

@app.route('/teenytuning')
@app.route('/audio')
@app.route('/audio-editor')
@app.route('/mintwave') 
def teenytuning():
    try:
        html_content = render_template('teenytuning.html')
        return inject_meta_tags(html_content, TEENYTUNING_META_TAGS)
    except Exception as e:
        logger.error(f"teenytuning.html render failed: {e}")
        return jsonify({"error": "TeenyTuning page not found"}), 404
        
@app.route('/converter')
@app.route('/convert')
@app.route('/resize')
@app.route('/crop')
@app.route('/pixelate')
@app.route('/pixel-art')
@app.route('/pixel-grid')
def converter():
    try:
        return send_file('templates/converter.html')
    except FileNotFoundError:
        logger.error("converter.html template not found")
        return jsonify({"error": "Converter page not found"}), 404


@app.route('/check-usage', methods=['GET'])
def check_usage():
    hwid = request.args.get('hwid')
    if not hwid:
        return jsonify({"error": "No HWID provided"}), 400
    today = datetime.now().strftime("%Y-%m-%d")
    if hwid in usage_data:
        if usage_data[hwid]['date'] != today:
            usage_data[hwid] = {'used': 0, 'date': today}
    else:
        usage_data[hwid] = {'used': 0, 'date': today}
    return jsonify(usage_data[hwid])


@app.route('/update-usage', methods=['GET'])
def update_usage():
    hwid = request.args.get('hwid')
    used = request.args.get('used', 0)
    if not hwid:
        return jsonify({"error": "No HWID provided"}), 400
    today = datetime.now().strftime("%Y-%m-%d")
    usage_data[hwid] = {'used': int(used), 'date': today}
    return jsonify({"success": True})


@app.route('/check-copy-usage', methods=['GET'])
def check_copy_usage():
    hwid = request.args.get('hwid')
    if not hwid:
        return jsonify({"error": "No HWID provided"}), 400
    today = datetime.now().strftime("%Y-%m-%d")
    if hwid in copy_usage_data:
        if copy_usage_data[hwid]['date'] != today:
            copy_usage_data[hwid] = {'texture': 0, 'normal': 0, 'date': today}
    else:
        copy_usage_data[hwid] = {'texture': 0, 'normal': 0, 'date': today}
    return jsonify(copy_usage_data[hwid])


@app.route('/update-copy-usage', methods=['GET'])
def update_copy_usage():
    hwid = request.args.get('hwid')
    texture = request.args.get('texture', 0)
    normal = request.args.get('normal', 0)
    if not hwid:
        return jsonify({"error": "No HWID provided"}), 400
    today = datetime.now().strftime("%Y-%m-%d")
    copy_usage_data[hwid] = {'texture': int(texture), 'normal': int(normal), 'date': today}
    return jsonify({"success": True})


@app.route('/log-execution', methods=['GET'])
def log_execution():
    hwid = request.args.get('hwid')
    script = request.args.get('script', 'Unknown')
    if hwid:
        log_execution_to_db(hwid, script)
    return jsonify({"success": True})


@app.route('/analytics-data', methods=['GET'])
def analytics_data():
    return jsonify(get_analytics_from_db())


@app.route('/analytics-sync', methods=['POST'])
def analytics_sync():
    return jsonify({'success': True, 'message': 'Data saves in real-time via MongoDB'})


@app.route('/analytics')
def analytics_page():
    try:
        return send_file('templates/analytics.html')
    except FileNotFoundError:
        logger.error("analytics.html template not found")
        return jsonify({"error": "Analytics page not found"}), 404


@app.route('/key-system')
def key_system_page():
    try:
        return render_template('key-system.html', user=_user_ctx({}))
    except Exception as e:
        logger.error(f"key-system.html render failed: {e}")
        return jsonify({"error": "Key system page not found"}), 404


@app.route('/checkpoint/start')
def checkpoint_start():
    client_ip = get_client_ip()
    script_id = request.args.get('script', type=int)
    provider = request.args.get('provider', '')
    if not script_id:
        return jsonify({"error": "Invalid request"}), 400
    script = next((s for s in scripts_data if s['id'] == script_id), None)
    if not script:
        return jsonify({"error": "Script not found"}), 404

    now = time.time()
    expired = [k for k, v in checkpoint_tokens.items() if now > v['expires']]
    for k in expired:
        del checkpoint_tokens[k]

    token = secrets.token_urlsafe(32)
    checkpoint_tokens[token] = {
        'ip': client_ip,
        'script_id': script_id,
        'provider': provider,
        'expires': now + 120,
        'used': False
    }
    logger.info(f"Checkpoint token created for IP: {client_ip}, script: {script_id}, provider: {provider}")
    return jsonify({"token": token})


@app.route('/checkpoint/load')
def checkpoint_load():
    token = request.args.get('t', '')
    if not token:
        return "Invalid request", 400
    token_data = checkpoint_tokens.get(token)
    if not token_data:
        return "Invalid or expired checkpoint link", 403
    if token_data['used']:
        return "This checkpoint link has already been used", 403
    if time.time() > token_data['expires']:
        del checkpoint_tokens[token]
        return "Checkpoint link expired", 403

    client_ip = get_client_ip()
    if token_data['ip'] != client_ip:
        logger.warning(f"Checkpoint IP mismatch. Expected {token_data['ip']}, got {client_ip}")
        return "Session mismatch", 403

    checkpoint_tokens[token]['used'] = True
    script = next((s for s in scripts_data if s['id'] == token_data['script_id']), None)
    if not script:
        return "Script not found", 404

    if token_data['provider'] == 'lootlabs':
        link = script.get('lootlabs_link')
    elif token_data['provider'] == 'linkvertise':
        link = script.get('linkvertise_link')
    else:
        link = script.get('key_link')

    if not link:
        return "No verification link available", 404

    active_checkpoints[client_ip] = {
        'started': time.time(),
        'script_id': token_data['script_id'],
        'provider': token_data['provider'],
        'loaded': True
    }
    logger.info(f"Checkpoint loaded for IP: {client_ip}, redirecting to provider")
    return redirect(link)


@app.route('/checkpoint/done')
def checkpoint_done():
    client_ip = get_client_ip()
    referer = request.headers.get('Referer', '')
    timer_check = verification_timer.check_timer(client_ip)

    if not timer_check['valid']:
        logger.warning(f"Checkpoint done - invalid timer for IP: {client_ip}")
        return "Access denied - complete the key system first", 403

    cp_data = active_checkpoints.get(client_ip)
    if not cp_data or not cp_data.get('loaded'):
        if not is_valid_referrer(referer):
            logger.warning(f"Checkpoint done - no active checkpoint and invalid referer for IP: {client_ip}")
            return "No active checkpoint found - you must start from the key system page", 403
        logger.info(f"Checkpoint done - no active checkpoint but valid referer for IP: {client_ip}")
    else:
        time_in_checkpoint = time.time() - cp_data['started']
        if time_in_checkpoint < 10:
            logger.warning(f"Checkpoint done too fast for IP: {client_ip}, took {time_in_checkpoint:.1f}s")
            return "Verification completed too quickly - please try again properly", 403
        if not is_valid_referrer(referer):
            logger.info(f"Checkpoint done - valid checkpoint but missing referer for IP: {client_ip} (likely mobile)")
        del active_checkpoints[client_ip]

    now = time.time()
    expired = [k for k, v in active_checkpoints.items() if now - v['started'] > 600]
    for k in expired:
        del active_checkpoints[k]

    verification_timer.mark_verified(client_ip)
    token = secrets.token_urlsafe(32)
    verification_tokens[token] = {
        'ip': client_ip,
        'expires': time.time() + 300,
        'used': False
    }
    logger.info(f"Checkpoint completed for IP: {client_ip}, redirecting to verify")
    return redirect(f'/verify?token={token}')


@app.route('/verify')
def verify_page():
    client_ip = get_client_ip()
    try:
        with open('templates/verify.html', 'r', encoding='utf-8') as f:
            html_content = f.read()
    except FileNotFoundError:
        logger.error("verify.html template not found")
        return jsonify({"error": "Verify page not found"}), 404

    html_content = html_content.replace('YOUR_SITE_KEY_HERE', TURNSTILE_SITE_KEY or '')
    token_param = request.args.get('token')

    if token_param:
        token_data = verification_tokens.get(token_param)
        if (token_data
                and not token_data['used']
                and time.time() <= token_data['expires']
                and token_data['ip'] == client_ip):
            html_content = html_content.replace(
                'let verificationToken = null;',
                f'let verificationToken = "{token_param}";'
            )
            logger.info(f"Verify page loaded with valid token for IP: {client_ip}")
            return html_content

    referer = request.headers.get('Referer', '')
    timer_check = verification_timer.check_timer(client_ip)

    if not timer_check['valid']:
        reason = timer_check.get('reason')
        if reason == 'time_not_elapsed':
            elapsed = timer_check.get('elapsed', 0)
            required = timer_check.get('required', 25)
            logger.warning(f"Timer bypass attempt from IP: {client_ip}. Only {elapsed:.1f}s elapsed (need {required}s)")
        elif reason == 'already_verified':
            logger.warning(f"Already verified IP trying again: {client_ip}")
        else:
            logger.warning(f"No timer found for IP: {client_ip}")
        return html_content

    if not is_valid_referrer(referer):
        logger.warning(f"Invalid referer from IP: {client_ip}. Referer: {referer}")
        return html_content

    verification_timer.mark_verified(client_ip)
    token = secrets.token_urlsafe(32)
    verification_tokens[token] = {
        'ip': client_ip,
        'expires': time.time() + 300,
        'used': False
    }
    html_content = html_content.replace(
        'let verificationToken = null;',
        f'let verificationToken = "{token}";'
    )
    logger.info(f"Verification token created for IP: {client_ip} after {timer_check['elapsed']:.1f}s")
    return html_content


@app.route('/create')
def create_key():
    token = request.args.get('token')
    captcha = request.args.get('captcha')
    if not token:
        logger.warning(f"Create attempt without token")
        return "Missing verification token", 403

    if turnstile_enforced():
        if not captcha:
            logger.warning(f"Create attempt without captcha")
            return "Missing captcha token", 403
        client_ip = get_client_ip()
        if not verify_turnstile(captcha, client_ip):
            logger.warning(f"Invalid captcha from IP: {client_ip}")
            return "Captcha verification failed", 403

    token_data = verification_tokens.get(token)
    if not token_data:
        logger.warning(f"Invalid token attempt from IP: {client_ip}")
        return "Invalid or expired token", 403
    if token_data['used']:
        logger.warning(f"Reused token attempt from IP: {client_ip}")
        return "Token already used", 403
    if time.time() > token_data['expires']:
        del verification_tokens[token]
        return "Token expired", 403
    if token_data['ip'] != client_ip:
        logger.warning(f"Token IP mismatch. Expected {token_data['ip']}, got {client_ip}")
        return "Session mismatch", 403

    verification_tokens[token]['used'] = True
    slug = key_system.create_slug(client_ip)
    host = request.headers.get('host', 'vadrifts.onrender.com')
    logger.info(f"Created key slug for IP: {client_ip}")
    return f"https://{host}/getkey/{slug}"


@app.route('/getkey/<slug>')
def get_key(slug):
    ip = key_system.get_ip_from_slug(slug)
    if not ip:
        logger.warning(f"Invalid or expired slug attempted: {slug}")
        return "Invalid or expired key link", 404
    key_system.consume_slug(slug)
    key = key_system.generate_key(ip)
    logger.info(f"Key generated for IP: {ip} - Key: {key}")
    return key


@app.route('/validate')
def validate_key_route():
    key = request.args.get('key')
    if not key:
        return "false"
    client_ip = get_client_ip()
    is_valid = key_system.validate_key(client_ip, key)
    return "true" if is_valid else "false"


@app.route('/api/validate-discord-key', methods=['POST'])
def validate_discord_key():
    data = request.get_json()

    if not data:
        return jsonify({"valid": False, "message": "No data provided"})

    secret = data.get("secret", "")
    key = data.get("key", "")
    hwid = data.get("hwid", "")

    if secret != DISCORD_KEY_API_SECRET:
        logger.warning(f"Discord key validation: wrong secret")
        return jsonify({"valid": False, "message": "Unauthorized"})

    if not key or not hwid:
        return jsonify({"valid": False, "message": "Missing key or HWID"})

    keys = load_discord_keys()
    logger.info(f"Discord key validation: loaded {len(keys)} keys from MongoDB")
    logger.info(f"Discord key validation: looking for key '{key[:8]}...'")
    logger.info(f"Discord key validation: available keys = {[k[:8]+'...' for k in keys.keys()]}")

    key_data = keys.get(key)

    if not key_data:
        logger.warning(f"Discord key validation: key not found")
        return jsonify({"valid": False, "message": "Invalid key"})

    logger.info(f"Discord key validation: key found, checking expiry")

    if time.time() > key_data.get("expires_at", 0):
        logger.warning(f"Discord key validation: key expired")
        del keys[key]
        save_discord_keys(keys)
        return jsonify({"valid": False, "message": "Key expired. Run /getkey in Discord."})

    discord_id = key_data.get("discord_id")
    logger.info(f"Discord key validation: checking membership for discord_id={discord_id}, guild={GUILD_ID}")
    logger.info(f"Discord key validation: using token '{DISCORD_TOKEN[:10]}...' (truncated)")

    is_member = check_discord_membership(discord_id)
    logger.info(f"Discord key validation: membership check = {is_member}")

    if not is_member:
        del keys[key]
        save_discord_keys(keys)
        return jsonify({"valid": False, "message": "You must be in the Discord server."})

    if key_data.get("hwid") and key_data["hwid"] != hwid:
        return jsonify({"valid": False, "message": "Key is locked to a different device. Use /resetkey in Discord."})

    if not key_data.get("hwid"):
        key_data["hwid"] = hwid
        keys[key] = key_data
        save_discord_keys(keys)

    logger.info(f"Discord key validation: SUCCESS")
    return jsonify({"valid": True, "message": "Authenticated"})


@app.route('/templates/<path:filename>')
def serve_templates(filename):
    return send_from_directory('templates', filename)


@app.route('/static/<path:filename>')
def serve_static(filename):
    return send_from_directory('static', filename)


@app.route('/discord')
def discord_invite():
    return redirect("https://discord.com/invite/WDbJ5wE2cR")


@app.route('/.well-known/discord')
def discord_verification():
    response = make_response('dh=6a7d0bee33f82bdb67f20d7ac5d8254e1a36cb64')
    response.headers['Content-Type'] = 'text/plain'
    return response


@app.route('/status-check')
def status_check():
    response = jsonify({
        "status": "operational",
        "timestamp": datetime.now().isoformat(),
        "code": "VADRIFTS_ONLINE_2025"
    })
    response.headers['Access-Control-Allow-Origin'] = '*'
    return response, 200


@app.route('/health')
def health():
    return jsonify({"status": "healthy", "timestamp": datetime.now().isoformat()}), 200


@app.route('/api/scripts')
def get_scripts():
    search = request.args.get('search', '').lower()
    processed_scripts = process_script_data(scripts_data.copy())
    safe_scripts = [sanitize_script(s) for s in processed_scripts]
    if search:
        filtered_scripts = [
            script for script in safe_scripts
            if search in script.get('title', '').lower() or search in script.get('game', '').lower()
        ]
        return jsonify(filtered_scripts)
    return jsonify(safe_scripts)


@app.route('/api/scripts/<int:script_id>')
def get_script_detail(script_id):
    processed_scripts = process_script_data(scripts_data.copy())
    script = next((s for s in processed_scripts if s['id'] == script_id), None)
    if script:
        return jsonify(sanitize_script(script))
    return jsonify({"error": "Script not found"}), 404


@app.route('/convert-image', methods=['GET', 'POST'])
def convert_image():
    return convert_image_endpoint(request)


@app.route('/api/image/pixelate', methods=['GET', 'POST'])
def api_image_pixelate():
    return pixelate_endpoint(request)


@app.route('/api/image/invert', methods=['GET', 'POST'])
def api_image_invert():
    return invert_endpoint(request)


@app.route('/api/image/mirror', methods=['GET', 'POST'])
def api_image_mirror():
    return mirror_endpoint(request)


@app.route('/api/image/rotate', methods=['GET', 'POST'])
def api_image_rotate():
    return rotate_endpoint(request)


@app.route('/api/image/format', methods=['GET', 'POST'])
def api_image_format():
    return format_endpoint(request)


@app.route('/api/image/remove-bg', methods=['GET', 'POST'])
def api_image_remove_bg():
    return remove_bg_endpoint(request)


@app.route('/api/find-channels', methods=['POST'])
def find_channels():
    data = request.get_json()
    usernames = data.get('usernames', [])
    return youtube_finder.find_multiple_channels(usernames)


@app.route('/api/showcasers')
def showcasers():
    # Static, cacheable, and instant. The homepage uses this instead of the
    # live YouTube scraper so a throttled/slow YouTube can never hang the site.
    from showcasers_data import SHOWCASERS
    resp = jsonify({'channels': SHOWCASERS})
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


def _valid_lootlabs_referrer(referer):
    if not referer:
        return True  # Some mobile/privacy browsers intentionally omit Referer.
    try:
        host = (urlparse(referer).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    allowed = ("lootlabs.gg", "lootdest.org", "loot-link.com")
    return any(host == domain or host.endswith("." + domain) for domain in allowed)


def _wait_for_renewal_session(session_token, attempts=6, delay=0.35):
    session = get_renewal_session(session_token)
    if session:
        return session
    for _ in range(max(attempts, 1)):
        time.sleep(delay)
        session = get_renewal_session(session_token)
        if session:
            return session
    return None


def _render_renewal_page(session_token, error=None, status_code=200):
    renewal_session = _wait_for_renewal_session(session_token)
    if not renewal_session:
        response = make_response(
            render_template(
                "guild-renewal.html",
                expired=True,
                user=_user_ctx({}),
                error=error,
                checkpoint_count=CHECKPOINT_COUNT,
            ),
            403,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    entitlement = get_renewal_entitlement(renewal_session["guild_id"]) or {}
    access = get_renewal_status(renewal_session["guild_id"])
    timezone_name = entitlement.get("timezone", "UTC")
    due_text = format_renewal_timestamp(entitlement.get("due_at"), timezone_name)
    grace_text = format_renewal_timestamp(
        entitlement.get("grace_ends_at"), timezone_name
    )
    opens_text = format_renewal_timestamp(
        access.get("renewal_opens_at"), timezone_name
    )
    response = make_response(
        render_template(
            "guild-renewal.html",
            expired=False,
            user=_user_ctx({}),
            error=error,
            notice=(
                "Checkpoint recorded. Continue with the next checkpoint."
                if request.args.get("step") == "complete" and not renewal_session.get("completed")
                else None
            ),
            guild_name=entitlement.get("guild_name", "Discord server"),
            session_token=session_token,
            completed_steps=renewal_session.get("completed_steps", []),
            current_step=int(renewal_session.get("current_step", 1)),
            checkpoint_count=CHECKPOINT_COUNT,
            session_completed=bool(renewal_session.get("completed")),
            access_state=access.get("state", "active"),
            due_text=due_text,
            grace_text=grace_text,
            renewal_available=bool(access.get("renewal_available")),
            opens_text=opens_text,
        ),
        status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.set_cookie(
        "vadrifts_renewal",
        session_token,
        max_age=6 * 60 * 60,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return response


@app.route('/ks/renew/<session_token>')
def ks_renewal_page(session_token):
    return _render_renewal_page(session_token)


@app.route('/ks/renew/<session_token>/checkpoint')
def ks_renewal_checkpoint(session_token):
    try:
        loot_url, step = start_renewal_checkpoint(
            session_token,
            get_client_ip(),
            base_url=SERVER_BASE_URL,
        )
        logger.info("Guild renewal checkpoint started: step=%s", step)
        return redirect(loot_url)
    except ValueError as exc:
        return _render_renewal_page(session_token, str(exc), 403)
    except Exception as exc:
        logger.exception("Could not start guild renewal checkpoint")
        return _render_renewal_page(
            session_token,
            str(exc) if str(exc) else "Could not start this checkpoint. Try again shortly.",
            503,
        )


@app.route('/ks/renew/complete/<session_token>/<int:step>/<completion_token>')
def ks_renewal_checkpoint_complete(session_token, step, completion_token):
    referer = request.headers.get("Referer", "")
    if not _valid_lootlabs_referrer(referer):
        logger.warning("Rejected renewal completion with referrer %r", referer)
        return _render_renewal_page(
            session_token,
            "Return through the LootLabs checkpoint instead of opening the completion URL directly.",
            403,
        )
    try:
        result = complete_renewal_checkpoint(
            session_token,
            step,
            completion_token,
            get_client_ip(),
        )
    except ValueError as exc:
        return _render_renewal_page(session_token, str(exc), 403)
    except Exception:
        logger.exception("Could not complete guild renewal checkpoint")
        return _render_renewal_page(
            session_token,
            "The checkpoint could not be saved. Reload and try again.",
            503,
        )

    if result.get("completed"):
        return redirect(f"/ks/renew/{session_token}?renewed=1")
    return redirect(f"/ks/renew/{session_token}?step=complete")


@app.route('/ks/renew/done/<int:step>')
def ks_renewal_done_static(step):
    """Landing URL for the four static LootLabs lockers."""
    referer = request.headers.get("Referer", "")
    if not _valid_lootlabs_referrer(referer):
        logger.warning("Rejected static renewal completion with referrer %r", referer)
        token = request.cookies.get("vadrifts_renewal")
        if token:
            return _render_renewal_page(
                token,
                "Return through the LootLabs checkpoint instead of opening the completion URL directly.",
                403,
            )
        return _render_result(
            "❌", "Invalid Access",
            "Return through the LootLabs checkpoint.",
            "error", "Access Denied",
        ), 403
    token = request.cookies.get("vadrifts_renewal")
    try:
        result = complete_static_renewal_step(step, get_client_ip(), token)
    except ValueError as exc:
        if token:
            return _render_renewal_page(token, str(exc), 403)
        return _render_result("❌", "Renewal Error", str(exc), "error", "Error"), 403
    except Exception:
        logger.exception("Could not complete static renewal checkpoint")
        if token:
            return _render_renewal_page(
                token, "The checkpoint could not be saved. Reload and try again.", 503
            )
        return _render_result(
            "❌", "Renewal Error",
            "The checkpoint could not be saved. Reload and try again.",
            "error", "Error",
        ), 503

    session_token = result.get("session_token") or token
    if result.get("completed"):
        return redirect(f"/ks/renew/{session_token}?renewed=1")
    return redirect(f"/ks/renew/{session_token}?step=complete")


def _render_result(icon, title, message, page_class="success", page_title="Key System"):
    try:
        with open('templates/keysystem_result.html', 'r', encoding='utf-8') as f:
            html = f.read()
        html = html.replace('{{ICON}}', icon)
        html = html.replace('{{TITLE}}', title)
        html = html.replace('{{MESSAGE}}', message)
        html = html.replace('{{PAGE_CLASS}}', page_class)
        html = html.replace('{{PAGE_TITLE}}', page_title)
        return html
    except FileNotFoundError:
        return f"<h1>{title}</h1><p>{message}</p>"


def _renewal_denied_response(guild_id):
    status = get_renewal_status(guild_id)
    if status.get("allows_access", False):
        return None
    if status.get("state") == "unavailable":
        message = "Service access could not be checked. Please try again shortly."
    else:
        message = (
            "This server's service access expired. Existing keys remain stored, "
            "but a server admin must complete all four renewal checkpoints from /ks setup."
        )
    return _render_result(
        '⛔', 'Server Renewal Required', message, 'error', 'Renewal Required'
    ), 403


@app.route('/ks/gateway/<session_token>')
def ks_gateway(session_token):
    session = get_session(session_token)
    if not session:
        return _render_result(
            '❌', 'Invalid Session',
            'This session has expired or does not exist. Run the command again in Discord.',
            'error', 'Session Expired'
        ), 403

    renewal_denied = _renewal_denied_response(session['guild_id'])
    if renewal_denied:
        return renewal_denied

    profile = get_script_profile(session['profile_id'])
    if not profile or not profile.get('enabled'):
        return _render_result(
            '❌', 'Key System Disabled',
            'This verification profile is not active.',
            'error', 'Disabled'
        ), 403

    guild_config = get_guild_config(session['guild_id'])
    if not guild_config or not guild_config.get('enabled'):
        return _render_result(
            '❌', 'Key System Disabled',
            'The key system is not active for this server.',
            'error', 'Disabled'
        ), 403

    client_ip = get_client_ip()
    if not bind_session_ip(session_token, client_ip):
        logger.warning("KS gateway IP mismatch for session %s", session_token[:8])
        return _render_result(
            '❌', 'Session Mismatch',
            'This verification session was opened on another network or expired.',
            'error', 'Access Denied'
        ), 403
    if not session.get('gateway_opened_at'):
        if not update_session(session_token, {"gateway_opened_at": time.time()}):
            return _render_result(
                '⚠️', 'Verification Temporarily Unavailable',
                'The gateway start could not be saved. Please try again.',
                'error', 'Try Again Later'
            ), 503

    try:
        with open('templates/keysystem_gateaway.html', 'r', encoding='utf-8') as f:
            page = f.read()
    except FileNotFoundError:
        return "Gateway template not found", 500

    allowed = session.get('allowed_providers')
    allowed = set(allowed) if isinstance(allowed, list) else None

    def provider_enabled(name, configured_url):
        return bool(configured_url) and (allowed is None or name in allowed)

    guild_name = html_lib.escape(guild_config.get('guild_name', 'Server'))
    profile_name = html_lib.escape(profile.get('name', 'Script'))
    flow_title = 'Key Verification'
    flow_subtitle = (
        'Complete a task for '
        f'<span class="guild-name">{guild_name}</span>'
    )
    provider_instruction = 'Choose a verification provider below'
    claim_label = 'Claim Key'
    delivery_note = (
        'Your key will be delivered via the '
        '<strong>bot in Discord</strong>.'
    )

    replacements = {
        '{{SESSION_TOKEN}}': session_token,
        '{{GUILD_ID}}': session['guild_id'],
        '{{GUILD_NAME}}': guild_name,
        '{{PROFILE_NAME}}': profile_name,
        '{{FLOW_TITLE}}': flow_title,
        '{{FLOW_SUBTITLE}}': flow_subtitle,
        '{{PROVIDER_INSTRUCTION}}': provider_instruction,
        '{{CLAIM_LABEL}}': claim_label,
        '{{DELIVERY_NOTE}}': delivery_note,
        '{{WORKINK_DISABLED}}': '' if provider_enabled('workink', profile.get('workink_url')) else 'disabled',
        '{{LOOTLABS_DISABLED}}': '' if provider_enabled('lootlabs', profile.get('lootlabs_url')) else 'disabled',
        '{{LINKVERTISE_DISABLED}}': '' if provider_enabled('linkvertise', profile.get('linkvertise_url')) else 'disabled',
    }
    for needle, value in replacements.items():
        page = page.replace(needle, str(value))
    return page


@app.route('/ks/timer/<session_token>')
def ks_timer(session_token):
    session = get_session(session_token)
    if not session:
        return jsonify({"success": False, "error": "Invalid session"})
    renewal = get_renewal_status(session['guild_id'])
    if not renewal.get("allows_access", False):
        return jsonify({
            "success": False,
            "error": "Server service access expired; ask an admin to renew it."
        }), 403
    if not session.get('gateway_opened_at'):
        return jsonify({
            "success": False,
            "error": "Open the verification gateway first."
        }), 403

    client_ip = get_client_ip()
    if not bind_session_ip(session_token, client_ip):
        logger.warning("KS timer IP mismatch for session %s", session_token[:8])
        return jsonify({"success": False, "error": "Session mismatch"}), 403

    # Reloading the gateway must not reset a timer that already started.
    if session.get('timer_started') and session.get('timer_started_at'):
        return jsonify({"success": True, "already_started": True})

    update_session(session_token, {
        "timer_started": True,
        "timer_started_at": time.time(),
    })

    logger.info(
        "KS timer started: guild=%s user=%s purpose=%s",
        session['guild_id'], session['discord_name'], session.get('purpose', 'key')
    )
    return jsonify({"success": True})


@app.route('/ks/redirect/<session_token>/<provider>')
def ks_redirect(session_token, provider):
    session = get_session(session_token)
    if not session:
        return _render_result(
            '❌', 'Invalid Session',
            'Session expired. Run the command again in Discord.',
            'error'
        ), 403
    if session.get('completed'):
        return _render_result(
            '✅', 'Already Verified',
            'Return to Discord and use the claim button.',
            'success', 'Verified!'
        )

    renewal_denied = _renewal_denied_response(session['guild_id'])
    if renewal_denied:
        return renewal_denied

    client_ip = get_client_ip()
    if session.get('ip') and session['ip'] != client_ip:
        return _render_result(
            '❌', 'Session Mismatch',
            'Continue from the same browser and network that opened the gateway.',
            'error'
        ), 403
    if not session.get('gateway_opened_at') or not session.get('timer_started'):
        return _render_result(
            '❌', 'Timer Not Started',
            'Please load the gateway page first.',
            'error'
        ), 403

    provider = (provider or '').strip().lower()
    allowed = session.get('allowed_providers')
    if isinstance(allowed, list) and provider not in allowed:
        return _render_result(
            '❌', 'Provider Not Allowed',
            'That provider is not enabled for this verification session.',
            'error'
        ), 403
    purpose = session.get('purpose', 'key')
    profile = get_script_profile(session['profile_id'])
    if not profile or not profile.get('enabled'):
        return _render_result(
            '❌', 'Error', 'Verification profile not found.', 'error'
        ), 404
    provider_map = {
        'workink': profile.get('workink_url'),
        'lootlabs': profile.get('lootlabs_url'),
        'linkvertise': profile.get('linkvertise_url'),
    }
    url = provider_map.get(provider)
    if not url:
        return _render_result(
            '❌', 'Provider Unavailable',
            'This verification provider is not configured.',
            'error'
        ), 404
    if not update_session(session_token, {
        "provider_used": provider,
        "provider_started_at": time.time(),
    }):
        return _render_result(
            '⚠️', 'Verification Temporarily Unavailable',
            'The provider start could not be saved. Please try again.',
            'error', 'Try Again Later'
        ), 503

    logger.info(
        "KS redirect: user=%s provider=%s purpose=%s",
        session['discord_name'], provider, purpose
    )
    return redirect(url)


@app.route('/ks/done/<guild_id>/<profile_id>')
def ks_done(guild_id, profile_id):
    renewal_denied = _renewal_denied_response(guild_id)
    if renewal_denied:
        return renewal_denied

    guild_config = get_guild_config(guild_id)
    if not guild_config or not guild_config.get('enabled'):
        return _render_result(
            '❌', 'Invalid Server',
            'Key system not found or disabled.',
            'error', 'Error'
        ), 404

    profile = get_script_profile(profile_id)
    if not profile or not profile.get('enabled'):
        return _render_result(
            '❌', 'Invalid Profile',
            'Verification profile not found or disabled.',
            'error', 'Error'
        ), 404
    if profile.get('guild_id') != str(guild_id):
        return _render_result(
            '❌', 'Mismatch',
            'Profile does not belong to this server.',
            'error', 'Error'
        ), 403

    client_ip = get_client_ip()
    referer = request.headers.get('Referer', '')
    session = find_session_by_ip_and_profile(
        client_ip, guild_id, profile_id, purpose='key'
    )

    if not session:
        logger.warning(
            "KS done: no matching session for guild=%s profile=%s",
            guild_id, profile_id
        )
        return _render_result(
            '❌', 'No Active Session',
            'No valid verification session found. Please start from Discord.',
            'error', 'Access Denied'
        ), 403

    timer_started_at = session.get('timer_started_at')
    if not timer_started_at:
        return _render_result(
            '❌', 'Timer Error',
            'Verification timer was not started. Please try again.',
            'error', 'Error'
        ), 403

    purpose = session.get('purpose', 'key')
    reserved_for = profile.get('system_purpose')
    if reserved_for and reserved_for != purpose:
        return _render_result(
            '❌', 'Verification Mismatch',
            'This profile is reserved for another verification flow.',
            'error', 'Access Denied'
        ), 403
    provider = session.get('provider_used')
    allowed = session.get('allowed_providers')
    if not provider or (isinstance(allowed, list) and provider not in allowed):
        return _render_result(
            '❌', 'Invalid Verification Path',
            'Open the provider through the verification gateway first.',
            'error', 'Access Denied'
        ), 403

    try:
        session_minimum = int(
            session.get('min_completion_seconds') or MIN_COMPLETION_SECONDS
        )
    except (TypeError, ValueError):
        session_minimum = MIN_COMPLETION_SECONDS
    required_seconds = min(max(MIN_COMPLETION_SECONDS, session_minimum), 900)
    elapsed = time.time() - timer_started_at
    if elapsed < required_seconds:
        logger.warning(
            "KS done too fast: %.1fs < %ss purpose=%s",
            elapsed, required_seconds, purpose
        )
        return _render_result(
            '⚠️', 'Too Fast',
            f'Verification completed too quickly ({elapsed:.0f}s). Please try again properly.',
            'error', 'Verification Failed'
        ), 403

    valid_referrer = is_valid_referrer(referer)
    if referer and not valid_referrer:
        logger.warning("KS done: invalid provider referrer for purpose=%s", purpose)
        return _render_result(
            '❌', 'Invalid Access',
            'You must complete the verification task through the provided link.',
            'error', 'Access Denied'
        ), 403
    if not referer and session.get('require_referrer'):
        logger.warning("KS done: required referrer missing for purpose=%s", purpose)
        return _render_result(
            '❌', 'Missing Verification Proof',
            'Return through LootLabs after completing the task; do not open the destination directly.',
            'error', 'Access Denied'
        ), 403
    if not referer:
        logger.info("KS done: no referrer allowed for legacy/mobile key flow")

    update_session(session['token'], {
        "completed": True,
        "completed_at": time.time(),
    })
    logger.info(
        "KS session completed: user=%s guild=%s purpose=%s provider=%s elapsed=%.1fs",
        session['discord_name'], guild_id, purpose, provider, elapsed
    )

    return _render_result(
        '✅', 'Verification Complete!',
        'Return to Discord and click <span class="highlight">Claim Key</span> to get your key.',
        'success', 'Verified!'
    )


@app.route('/ks/status/<session_token>')
def ks_status(session_token):
    session = get_session(session_token)
    if not session:
        return jsonify({"exists": False, "completed": False})
    renewal = get_renewal_status(session['guild_id'])
    return jsonify({
        "exists": True,
        "completed": session.get("completed", False),
        "key_claimed": session.get("key_claimed", False),
        "timer_started": session.get("timer_started", False),
        "purpose": session.get("purpose", "key"),
        "sponsored_access": renewal.get("state"),
        "access_allowed": renewal.get("allows_access", False),
    })

def _guild_validation_code(valid, message):
    """Stable client-facing code; human-readable messages may evolve freely."""
    if valid:
        return "authenticated"
    return {
        "Key system unavailable": "service_unavailable",
        "Invalid API secret": "invalid_configuration",
        "This server's service access expired. Ask an admin to renew it in Discord.": "sponsored_renewal_required",
        "Server sponsored access expired. Ask an admin to renew it in Discord.": "sponsored_renewal_required",
        "Invalid key": "invalid_key",
        "Key expired. Get a new one from Discord.": "key_expired",
        "Key locked to another device.": "hwid_mismatch",
        "You must be in the Discord server.": "membership_required",
        "Validation error": "service_unavailable",
    }.get(message, "validation_failed")


@app.route('/api/validate-guild-key', methods=['POST', 'GET'])
def validate_guild_key_route():
    if request.method == 'POST':
        data = request.get_json(silent=True)
        if not data:
            return jsonify({
                "valid": False,
                "code": "invalid_request",
                "message": "No data provided",
            })
        key = data.get("key", "")
        hwid = data.get("hwid", "")
        secret = data.get("secret", "")
    else:
        key = request.args.get("key", "")
        hwid = request.args.get("hwid", "")
        secret = request.args.get("secret", "")

    if not key or not hwid or not secret:
        return jsonify({
            "valid": False,
            "code": "invalid_request",
            "message": "Missing key, HWID, or secret",
        })

    valid, message = validate_guild_key(key, hwid, secret)
    code = _guild_validation_code(valid, message)
    logger.info(
        "Guild key validation (%s): key='%s...' valid=%s code='%s' message='%s'",
        request.method,
        key[:8],
        valid,
        code,
        message,
    )
    return jsonify({"valid": valid, "code": code, "message": message})

SUGGESTION_WEBHOOK_URL = os.environ.get("SUGGESTION_WEBHOOK_URL")
SUGGESTION_MIN_LENGTH = 8
SUGGESTION_MAX_LENGTH = 800
SUGGESTION_IP_COOLDOWN_SECONDS = 25
SUGGESTION_IP_HOURLY_CAP = 6
SUGGESTION_TYPE_META = {
    "idea":     {"label": "IDEA",     "color": 0xC77DFF},
    "bug":      {"label": "BUG",      "color": 0xEF476F},
    "feedback": {"label": "FEEDBACK", "color": 0x4CC9F0},
}
_suggestion_history = defaultdict(list)


def _suggestion_client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


@app.route('/api/suggestion', methods=['POST'])
def submit_suggestion_route():
    if not SUGGESTION_WEBHOOK_URL:
        return jsonify({"ok": False, "error": "Suggestions are not configured on the server."}), 503

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    stype = (data.get("type") or "idea").lower()

    if stype not in SUGGESTION_TYPE_META:
        stype = "idea"
    if len(text) < SUGGESTION_MIN_LENGTH:
        return jsonify({"ok": False, "error": "Add a few more words \u2014 keep it meaningful."}), 400
    if len(text) > SUGGESTION_MAX_LENGTH:
        return jsonify({"ok": False, "error": "Too long. Keep it under 800 characters."}), 400

    ip = _suggestion_client_ip()
    now = time.time()
    history = [t for t in _suggestion_history[ip] if now - t < 3600]
    _suggestion_history[ip] = history

    if history and now - history[-1] < SUGGESTION_IP_COOLDOWN_SECONDS:
        wait = int(SUGGESTION_IP_COOLDOWN_SECONDS - (now - history[-1]))
        return jsonify({"ok": False, "error": f"Slow down \u2014 try again in {wait}s."}), 429
    if len(history) >= SUGGESTION_IP_HOURLY_CAP:
        return jsonify({"ok": False, "error": "Hourly limit hit. Try again later."}), 429

    meta = SUGGESTION_TYPE_META[stype]
    embed = {
        "title": f"New {meta['label']} Suggestion",
        "description": text,
        "color": meta["color"],
        "timestamp": datetime.utcnow().isoformat(),
    }

    try:
        r = requests.post(
            SUGGESTION_WEBHOOK_URL,
            json={"username": "vadrifts", "embeds": [embed]},
            timeout=8,
        )
        if r.status_code >= 300:
            logger.warning(f"Suggestion webhook returned {r.status_code}: {r.text[:200]}")
            return jsonify({"ok": False, "error": "Discord didn't accept that. Try again."}), 502
    except requests.RequestException as exc:
        logger.exception(f"Suggestion webhook failed: {exc}")
        return jsonify({"ok": False, "error": "Could not reach Discord. Try again."}), 502

    _suggestion_history[ip].append(now)
    return jsonify({"ok": True})


# ==========================================================================
# WIFISKELETON DRIVE
# ==========================================================================

DRIVE_REQUEST_KINDS = {
    "name":       {"label": "NAME CHANGE",  "points": 10, "color": 0xC77DFF, "placeholder": "Proposed real name for this FLP"},
    "cover":      {"label": "COVER IMAGE",  "points": 15, "color": 0x4CC9F0, "placeholder": "Direct image URL (imgur, etc.)"},
    "soundcloud": {"label": "SOUNDCLOUD",   "points": 15, "color": 0xFFD166, "placeholder": "https://soundcloud.com/..."},
    "soundcloud_links": {"label": "SOUNDCLOUD LINKS", "points": 15, "color": 0xFFD166, "placeholder": "One SoundCloud URL per line"},
    "soundcloud_tracks": {"label": "TRACK VERSIONS", "points": 15, "color": 0xFFD166, "placeholder": "Track titles, SoundCloud links and covers"},
    "alt_titles": {"label": "ALTERNATE TITLES", "points": 10, "color": 0xC77DFF, "placeholder": "One alternate title per line"},
    "about":      {"label": "TRACK BIO",   "points": 10, "color": 0x8DE3A4, "placeholder": "A short note about this project"},
    "lyrics":     {"label": "LYRICS",      "points": 20, "color": 0xC7F36B, "placeholder": "Paste or edit lyrics"},
    "instrumental": {"label": "INSTRUMENTAL", "points": 15, "color": 0x8DE3A4, "placeholder": "SoundCloud link or uploaded audio"},
    "vocals":       {"label": "VOCALS",       "points": 15, "color": 0xF47B7B, "placeholder": "SoundCloud link or uploaded vocal audio"},
}
# IQ level at which a contributor can apply project edits directly.
DRIVE_TRUSTED_IQ = int(os.environ.get("DRIVE_TRUSTED_IQ", "200"))
DRIVE_IP_COOLDOWN_SECONDS = 0  # burst-aware per-account limits handle the initial fast edits
DRIVE_IP_HOURLY_CAP = 60
DRIVE_USER_DAILY_CAP = 60

# Desktop User-Agent for outbound requests (Drive download proxy, SoundCloud).
_DRIVE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_drive_request_history = defaultdict(list)


def _drive_client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


_drive_action_history = defaultdict(list)
_drive_action_lock = threading.Lock()


def _drive_action_allowed(action, key, cooldown=0, burst_count=0, burst_window=30, limit=60, window=3600):
    """Apply hourly limits, with a slowdown only after a rapid burst."""
    now = time.time()
    bucket = f"{action}:{key}"
    with _drive_action_lock:
        history = [stamp for stamp in _drive_action_history[bucket] if now - stamp < window]
        recent = [stamp for stamp in history if now - stamp < burst_window]
        burst_active = burst_count and len(recent) >= burst_count
        if history and cooldown and (not burst_count or burst_active) and now - history[-1] < cooldown:
            _drive_action_history[bucket] = history
            return False, max(1, int(cooldown - (now - history[-1])) + 1)
        if len(history) >= limit:
            _drive_action_history[bucket] = history
            oldest = min(history)
            return False, max(1, int(window - (now - oldest)) + 1)
        history.append(now)
        _drive_action_history[bucket] = history
        return True, 0


def _avatar_url(username, version):
    if not version:
        return ""
    return f"/drive/avatar/{username}?v={int(version)}"


def _with_profile(u):
    """Add display name, bio, links and avatar URL to a user dict."""
    if not u:
        return u
    prof = flp_store.get_profile(u["uid"])
    u["display_name"] = prof["display_name"]
    u["shown_name"] = prof["display_name"] or u["username"]
    u["bio"] = prof["bio"]
    u["links"] = prof["links"]
    u["avatar_url"] = _avatar_url(u["username"], prof["avatar_v"])
    u["profile_done"] = prof["profile_done"]
    u["username_changed_at"] = prof.get("username_changed_at")
    u["display_name_changed_at"] = prof.get("display_name_changed_at")
    u["email"] = prof.get("email") or ""
    u["email_verified"] = bool(prof.get("email_verified"))
    u["verified_sc"] = prof.get("verified_sc") or ""
    u["discord_id"] = prof.get("discord_id") or ""
    u["discord_username"] = prof.get("discord_username") or ""
    u["discord_review"] = bool(prof.get("discord_review"))
    u["discord_verified"] = bool(u["discord_id"] and u["discord_id"] in DISCORD_VERIFIED_USER_IDS and not u["discord_review"])
    u["totp_verified"] = bool(prof.get("totp_verified"))
    u["totp_secret"] = prof.get("totp_secret") or ""
    u["avatar_approved"] = bool(prof.get("avatar_approved"))
    u["verified"] = bool(prof.get("verified")) or u["discord_verified"] or _is_owner(u)
    return u


def _current_user():
    uid = session.get("drive_uid")
    if not uid:
        return None
    return _with_profile(flp_store.get_user(uid))


def _login_required_api():
    user = _current_user()
    if not user:
        return None, jsonify({"ok": False, "error": "Log in to do that."}), 401
    return user, None, None


def _is_owner(user):
    return bool(user and user.get("role") == "owner")


def _can_edit_direct(user, flp):
    """Owner edits anything. Trusted contributors can edit unverified projects
    directly; verified tracks are locked to the owner so no one else (not even
    high-IQ contributors) can change them without going through review."""
    if not user:
        return False
    if _is_owner(user):
        return True
    if flp and flp.get("verified"):
        return False
    return int(user.get("points") or 0) >= DRIVE_TRUSTED_IQ


def _admin_authorized(key):
    """The owner (logged in) or anyone holding the legacy FLP_ADMIN_KEY."""
    if _is_owner(_current_user()):
        return True
    if not DRIVE_ADMIN_KEY:
        return False
    return secrets.compare_digest((key or "").encode("utf-8"), DRIVE_ADMIN_KEY.encode("utf-8"))


def _apply_request(req, approval_bonus=10):
    """Make an approved request live and pay the requester. Returns (override, bonus)."""
    flp_id = req["flp_id"]
    override = {}
    if req["kind"] == "name":
        override["name"] = req["value"]
    elif req["kind"] == "cover":
        override["cover"] = req["value"]
        override["primary_track_cover"] = req["value"]
    elif req["kind"] == "soundcloud":
        override["soundcloud"] = req["value"]
        override["soundcloud_links"] = [req["value"]]
        try:
            art = _soundcloud_artwork(req["value"])
            if art:
                override["cover"] = art
                override["primary_track_cover"] = art
        except Exception as e:
            logger.warning(f"SoundCloud artwork fetch failed: {e}")
    elif req["kind"] == "soundcloud_links":
        links = [line.strip() for line in req["value"].splitlines() if line.strip()]
        override["soundcloud_links"] = links
        if links:
            override["soundcloud"] = links[0]
            try:
                art = _soundcloud_artwork(links[0])
                if art:
                    override["cover"] = art
            except Exception as e:
                logger.warning(f"SoundCloud artwork fetch failed: {e}")
    elif req["kind"] == "alt_titles":
        override["alt_titles"] = [line.strip() for line in req["value"].splitlines() if line.strip()]
    elif req["kind"] == "soundcloud_tracks":
        try:
            override["soundcloud_tracks"] = json.loads(req["value"])
            missing_covers = [(index, track.get("url")) for index, track in enumerate(override["soundcloud_tracks"])
                              if not track.get("cover") and track.get("url")]
            if missing_covers:
                with ThreadPoolExecutor(max_workers=min(4, len(missing_covers))) as pool:
                    for (index, _), artwork in zip(missing_covers,
                            pool.map(_soundcloud_artwork, [url for _, url in missing_covers])):
                        override["soundcloud_tracks"][index]["cover"] = artwork or ""
        except (ValueError, TypeError):
            return 0, 0
    elif req["kind"] in ("about", "lyrics"):
        override[req["kind"]] = req["value"]
    elif req["kind"] == "instrumental":
        override["instrumental_url"] = req["value"]
        override["has_instrumental"] = True
        fname = req.get("filename") or req.get("extra")
        if fname:
            override["instrumental_filename"] = fname
    elif req["kind"] == "vocals":
        override["vocals_url"] = req["value"]
        override["has_vocals"] = True
        fname = req.get("filename") or req.get("extra")
        if fname:
            override["vocals_filename"] = fname
    flp_store.save_override(flp_id, override)
    # Genius-style change log: who changed what on this track.
    actor = req.get("username")
    if not actor and req.get("user_uid"):
        actor = (flp_store.get_user(req["user_uid"]) or {}).get("username") or "anonymous"
    flp_store.add_changelog(
        flp_id, req.get("user_uid"), actor,
        req.get("kind", "edit"), f"{_KIND_LABEL.get(req.get('kind'), req.get('kind'))}: {req.get('value')[:140]}")
    # Accepted suggestion pays its listed IQ plus a 10 IQ approval bonus. The
    # owner's own edits earn nothing (no farming your own leaderboard).
    bonus = 0
    uid = req.get("user_uid")
    if uid and not _is_owner(flp_store.get_user(uid)):
        bonus = int(req.get("points") or 0) + approval_bonus
        flp_store.award_points(uid, bonus)
    return override, bonus


_KIND_LABEL = {"name": "Name", "cover": "Cover", "soundcloud": "SoundCloud", "soundcloud_links": "SoundCloud links", "soundcloud_tracks": "Track versions", "alt_titles": "Alternate titles", "about": "About", "lyrics": "Lyrics", "instrumental": "Instrumental", "vocals": "Vocals"}


def _fmt_date(v, fmt="%b %d, %Y"):
    try:
        if isinstance(v, str):
            v = datetime.fromisoformat(v[:19])
        return v.strftime(fmt)
    except Exception:
        return ""


def _cooldown_remaining(changed_at, days):
    if not changed_at:
        return 0
    try:
        if isinstance(changed_at, str):
            changed_at = datetime.fromisoformat(changed_at.replace("Z", "+00:00"))
        if changed_at.tzinfo:
            changed_at = changed_at.replace(tzinfo=None)
        return max(0, int((changed_at + timedelta(days=days) - datetime.utcnow()).total_seconds()))
    except (TypeError, ValueError):
        return 0


def _decorate_requests(reqs, names):
    """Add readable names/labels so templates can render contribution lists."""
    return [{
        "id": r.get("id"), "flp_id": r.get("flp_id"),
        "flp_name": names.get(r.get("flp_id"), r.get("flp_id")),
        "kind": r.get("kind"), "kind_label": _KIND_LABEL.get(r.get("kind"), r.get("kind")),
        "value": r.get("value"), "status": r.get("status") or "pending",
        "points": int(r.get("points") or 0), "username": r.get("username"),
        "when": _fmt_date(r.get("created_at")),
    } for r in reqs]


def _contrib_summary(reqs):
    s = {"approved": 0, "pending": 0, "rejected": 0, "total": len(reqs), "pending_pts": 0}
    for r in reqs:
        st = r.get("status") or "pending"
        if st in s:
            s[st] += 1
        if st == "pending":
            s["pending_pts"] += int(r.get("points") or 0)
    decided = s["approved"] + s["rejected"]
    s["rate"] = round(s["approved"] / decided * 100) if decided else None
    return s


def _user_ctx(names):
    """Logged-in user plus rank, contribution stats and recent activity (for page renders)."""
    u = _current_user()
    if not u:
        return None
    reqs = flp_store.list_requests(user_uid=u["uid"])
    u["rank"] = rank_info(u["points"])
    u["is_owner"] = _is_owner(u)
    u["unread"] = flp_store.count_unread(u["uid"])
    u["summary"] = _contrib_summary(reqs)
    u["activity"] = _decorate_requests(reqs[:5], names)
    return u


def _render_drive(all_page=False):
    try:
        overrides = flp_store.get_overrides()
        drive_ids = flp_store.get_drive_file_ids()
        flps = process_flp_data(flps_data, overrides, drive_ids)
        all_reqs = flp_store.list_requests()
        counts = defaultdict(int)
        for req in all_reqs:
            counts[req.get("flp_id")] += 1
        names = {f["id"]: f["display_name"] for f in flps}
        recent = _decorate_requests([r for r in all_reqs if r.get("status") == "approved"][:6], names)
        leaderboard = [dict(r, rank=rank_info(r["points"]),
                            shown_name=r.get("display_name") or r["username"],
                            avatar_url=_avatar_url(r["username"], r.get("avatar_v")))
                       for r in flp_store.get_leaderboard(limit=50)]
        google_pending_username = session.get("google_pending_username", "")
        pending_user = flp_store.get_user_by_username(google_pending_username) if google_pending_username else None
        pending_login = _pending_logins.get(pending_user["uid"]) if pending_user else None
        if not pending_login or time.time() > pending_login.get("expiry", 0):
            session.pop("google_pending_username", None)
            google_pending_username = ""
        html_content = render_template(
            'drive.html',
            flps=flps,
            categories=FLP_CATEGORIES,
            drive_file_id=FLP_DRIVE_FILE_ID,
            request_counts=dict(counts),
            leaderboard=leaderboard,
            recent=recent,
            ranks=DRIVE_RANKS,
            user=_user_ctx(names),
            all_page=all_page,
            google_auth_enabled=GOOGLE_AUTH_ENABLED,
            google_pending_username=google_pending_username,
            turnstile_site_key=TURNSTILE_SITE_KEY,
        )
        return inject_meta_tags(html_content, DRIVE_META_TAGS)
    except Exception as e:
        logger.error(f"drive.html render failed: {e}")
        return jsonify({"error": "Drive not found"}), 404


@app.route('/drive/download-name-list')
def drive_download_name_list():
    flps = process_flp_data(flps_data, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    lines = ["INCOMPLETE — names may change as the catalog is updated.", ""]
    for flp in sorted(flps, key=lambda item: (item.get("filename") or "").casefold()):
        name = flp.get("name") or "[unnamed]"
        lines.append(f"{flp.get('filename') or flp['id']} - {name}")
    response = Response("\n".join(lines) + "\n", mimetype="text/plain; charset=utf-8")
    response.headers["Content-Disposition"] = 'attachment; filename="wifiskeleton-flp-names-INCOMPLETE.txt"'
    return response


@app.route('/drive')
def drive_page():
    return _render_drive()


@app.route('/drive/all')
def drive_all_page():
    return _render_drive(all_page=True)


@app.route('/api/drive/search')
def drive_search_suggestions():
    """Search FLPs and individual SoundCloud versions, returning matching art."""
    query = (request.args.get('q') or '').strip().casefold()[:100]
    if not query:
        return jsonify(items=[])
    flps = process_flp_data(flps_data, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    ranked = []
    def score_text(value):
        text = str(value or '').strip().casefold()
        if not text:
            return 0
        if text == query: return 110
        if text.startswith(query): return 100
        if any(word.startswith(query) for word in re.split(r'[\s\-_.()]+', text)): return 90
        if query in text: return 80
        return 0
    for item in flps:
        name = item.get('display_name') or ''
        filename = item.get('filename') or ''
        base_score = max(score_text(name), score_text(filename) - 10)
        for alias in item.get('alt_titles') or []:
            base_score = max(base_score, score_text(alias) - 8)
        versions = item.get("track_versions") or []
        if base_score and not versions:
            ranked.append((base_score, {"id": item["id"], "name": name,
                                        "file": filename, "cover": item.get("cover") or "",
                                        "track_index": None, "track_name": ""}))
        for index, track in enumerate(versions):
            track_score = max(score_text(track.get("title")),
                              *(score_text(alias) - 8 for alias in track.get("aliases") or []),
                              score_text(filename) - (10 if track.get("is_primary") else 60))
            if track_score:
                ranked.append((track_score + 3, {"id": item["id"],
                    "name": track.get("title") or name, "file": filename,
                    "cover": track.get("cover") or "",
                    "track_index": index, "track_name": track.get("title") or name}))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["name"].casefold(), pair[1]["id"]))
    results = [item for _, item in ranked[:10]]
    missing = []
    by_id = {flp["id"]: flp for flp in flps}
    for result in results:
        if result.get("track_index") is None or result.get("cover"):
            continue
        parent = by_id.get(result["id"], {})
        tracks = parent.get("track_versions") or []
        index = result["track_index"]
        if 0 <= index < len(tracks) and tracks[index].get("url"):
            missing.append((result, tracks[index]["url"]))
        if len(missing) >= 4:
            break
    if missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for (result, _), artwork in zip(missing, pool.map(_soundcloud_artwork, [url for _, url in missing])):
                result["cover"] = artwork or ""
    return jsonify(items=results)


@lru_cache(maxsize=2)
def _drive_search_catalog(bucket):
    flps = process_flp_data(flps_data, flp_store.get_overrides())
    return tuple({
        "id": flp["id"],
        "name": flp["name"].strip(),
        "aliases": tuple(flp.get("alt_titles") or ()),
        "cover": flp.get("cover") or "",
    } for flp in flps if (flp.get("name") or "").strip())


@app.route('/api/drive/search/popular')
def drive_popular_searches():
    catalog = _drive_search_catalog(int(time.time() // 300))
    by_id = {item["id"]: item for item in catalog}
    ranked = [by_id[project_id] for project_id in drive_search.popular() if project_id in by_id]
    items = ranked if ranked else catalog
    response = jsonify(source="named-projects-v1", popular=bool(ranked), items=[
        {"id": item["id"], "name": item["name"]} for item in items[:8]
    ])
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/api/drive/search/record', methods=['POST'])
def drive_record_search():
    catalog = _drive_search_catalog(int(time.time() // 300))
    project_id = request.form.get('id', '')
    query = drive_search.normalize(request.form.get('q', ''))
    item = next((item for item in catalog if item["id"] == project_id), None) if project_id else None
    if not item and query:
        item = next((item for item in catalog if query == drive_search.normalize(item["name"])
                     or any(query == drive_search.normalize(a) for a in item["aliases"])), None)
    if item:
        drive_search.record(item["id"])
    return '', 204


@app.route('/drive/u/<username>')
def drive_profile_page(username):
    target = flp_store.get_user_by_username(username)
    if not target:
        return jsonify({"error": "User not found"}), 404
    target = _with_profile(target)
    flps = process_flp_data(flps_data, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    names = {f["id"]: f["display_name"] for f in flps}
    reqs = flp_store.list_requests(user_uid=target["uid"])
    board = flp_store.get_leaderboard(limit=1000)
    place = next((i + 1 for i, r in enumerate(board) if r["username"].lower() == target["username"].lower()), None)
    viewer = _user_ctx(names)
    is_me = bool(viewer and viewer["uid"] == target["uid"])
    links = [{"platform": k, "label": moderation.PROFILE_PLATFORMS[k][0], "url": v}
             for k, v in target["links"].items() if k in moderation.PROFILE_PLATFORMS]
    profile = {
        "username": target["username"],
        "username_wait": _cooldown_remaining(target.get("username_changed_at"), 7) if is_me else 0,
        "display_name_wait": _cooldown_remaining(target.get("display_name_changed_at"), 5) if is_me else 0,
        "shown_name": target["shown_name"],
        "has_display_name": bool(target["display_name"]),
        "bio": target["bio"],
        "links": links,
        "avatar_url": target["avatar_url"],
        "is_owner_account": target.get("role") == "owner",
        "points": target["points"],
        "rank": rank_info(target["points"]),
        "joined": _fmt_date(target.get("created_at"), "%b %Y"),
        "place": place,
        "summary": _contrib_summary(reqs),
        "contribs": _decorate_requests(reqs[:50], names),
        "is_me": is_me,
        "email": target.get("email") or "",
        "discord_username": target.get("discord_username") or "",
        "discord_linked": bool(target.get("discord_id")),
        "discord_review": bool(target.get("discord_review")),
        "discord_verified": bool(target.get("discord_verified")),
        "totp_verified": bool(target.get("totp_verified")),
        "verified": bool(target.get("verified")),
        "follow_count": flp_store.follow_count("user", target["username"]),
        "following_count": flp_store.user_following_count(target["username"]),
        "is_following": bool(viewer) and flp_store.is_following(viewer["uid"], "user", target["username"]),
    }
    try:
        return render_template('drive_profile.html', p=profile, ranks=DRIVE_RANKS,
                               user=viewer, viewer_is_owner=bool(viewer and viewer.get("is_owner")))
    except Exception as e:
        logger.error(f"drive_profile.html render failed: {e}")
        return jsonify({"error": "Profile not found"}), 404


@app.route('/api/drive/profile/<username>/connections')
def drive_profile_connections(username):
    relation = (request.args.get("type") or "followers").strip().lower()
    if relation not in ("followers", "following"):
        return jsonify({"ok": False, "error": "Invalid list."}), 400
    target = flp_store.get_user_by_username(username)
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    items = []
    for item in flp_store.list_user_connections(target["username"], relation):
        person = _with_profile(item)
        items.append({"username": person["username"], "name": person.get("shown_name") or person["username"],
                      "avatar": person.get("avatar_url") or "", "url": f"/drive/u/{person['username']}"})
    return jsonify({"ok": True, "items": items})


@app.route('/drive/avatar/<username>')
def drive_avatar(username):
    target = flp_store.get_user_by_username(username)
    if not target:
        return Response(status=404)
    prof = flp_store.get_profile(target["uid"])
    flag = flp_store.get_avatar_flag(target["uid"])
    # Hidden (placeholder) unless the owner has approved it and it isn't flagged.
    if flag.get("flagged") or not prof.get("avatar_approved"):
        return Response(_avatar_placeholder(), mimetype="image/webp",
                        headers={"Cache-Control": "public, max-age=3600",
                                 "X-Content-Type-Options": "nosniff"})
    data = flp_store.get_avatar(target["uid"])
    if not data:
        return Response(status=404)
    resp = Response(data, mimetype="image/webp")
    resp.headers["Cache-Control"] = "public, max-age=604800"   # URL carries ?v= so changes bust it
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


_avatar_placeholder_cache = None


def _avatar_placeholder():
    """A neutral gray '?' avatar served in place of flagged images."""
    global _avatar_placeholder_cache
    if _avatar_placeholder_cache is not None:
        return _avatar_placeholder_cache
    try:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (avatar_tools.SIZE, avatar_tools.SIZE), (229, 229, 233))
        d = ImageDraw.Draw(img)
        d.text((avatar_tools.SIZE // 2, avatar_tools.SIZE // 2), "?",
               fill=(110, 110, 115), anchor="mm")
        import io
        out = io.BytesIO()
        img.save(out, "WEBP", quality=80)
        _avatar_placeholder_cache = out.getvalue()
    except Exception:
        _avatar_placeholder_cache = b""
    return _avatar_placeholder_cache


# --------------------------------------------------------------------------
# TOTP (authenticator app) 2-step verification - pure python, no deps
# --------------------------------------------------------------------------

def _totp_code(secret_b32, counter):
    """RFC 6238 TOTP: 6-digit code from a base32 secret and time counter."""
    import base64, hmac, hashlib, struct
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7fffffff) % 1000000
    return str(code).zfill(6)


def _totp_verify(secret_b32, code, drift=1):
    """Verify a 6-digit code, allowing ±drift 30s windows."""
    import time
    if not secret_b32:
        return False
    try:
        code = str(int(str(code).strip()))
    except (ValueError, TypeError):
        return False
    counter = int(time.time()) // 30
    for d in range(-drift, drift + 1):
        if _totp_code(secret_b32, counter + d) == code:
            return True
    return False


def _totp_new_secret():
    import base64, os
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def _totp_otpauth_uri(secret, username):
    return (f"otpauth://totp/Vadrifts:{username}?secret={secret}"
            f"&issuer=Vadrifts&algorithm=SHA1&digits=6&period=30")


# --------------------------------------------------------------------------
# Email sending. Primary: Gmail SMTP (free, no monthly bill - you bring your own
# Gmail account(s) and use an app password). Multiple SMTP accounts rotate with
# failover so one hitting its daily cap doesn't stop all mail.
# Set SMTP_USER/SMTP_PASS (single account)
# or SMTP_ACCOUNTS (JSON list) to enable Gmail SMTP.
# --------------------------------------------------------------------------

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
# Port 465 (SMTPS/direct SSL) is more reliable than 587 (STARTTLS) on some
# hosting networks. Override with SMTP_PORT env var if needed.
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip()
# JSON list of accounts, e.g.:
#   [{"user":"a@gmail.com","pass":"xxxx","from":"Vadrifts <a@gmail.com>"}]
SMTP_ACCOUNTS_RAW = os.environ.get("SMTP_ACCOUNTS", "").strip()
# Free Gmail SMTP allows ~100 sends/day per account; cap below it so we rotate
# to the next account before Gmail starts rejecting.
SMTP_DAILY_CAP = int(os.environ.get("SMTP_DAILY_CAP", "90"))


def _parse_smtp_accounts():
    """Build the list of SMTP send accounts from env. Returns [{user,pass,from}]."""
    accts = []
    if SMTP_ACCOUNTS_RAW:
        try:
            parsed = json.loads(SMTP_ACCOUNTS_RAW)
            if isinstance(parsed, list):
                for a in parsed:
                    if isinstance(a, dict) and a.get("user") and a.get("pass"):
                        accts.append({"user": a["user"].strip(), "pass": a["pass"].strip(),
                                      "from": (a.get("from") or a["user"]).strip()})
        except (ValueError, TypeError):
            logger.error("SMTP_ACCOUNTS is not valid JSON; ignoring it")
    if SMTP_USER and SMTP_PASS:
        accts.append({"user": SMTP_USER, "pass": SMTP_PASS,
                      "from": SMTP_FROM or SMTP_USER})
    return accts


_SMTP_ACCOUNTS = _parse_smtp_accounts()

# Brevo HTTP API sender (fallback to SMTP). Render's outbound network blocks
# external SMTP ports (587/465), causing timeouts with Gmail/Brevo SMTP. The
# Brevo REST API uses HTTPS (port 443) which Render always allows. If
# SMTP_API_KEY is set, email sending uses the Brevo HTTP API instead of SMTP.
SMTP_API_KEY = os.environ.get("SMTP_API_KEY", "").strip()
SMTP_API_FROM = os.environ.get("SMTP_API_FROM", "").strip()
SMTP_API_HOST = os.environ.get("SMTP_API_HOST", "https://api.brevo.com").strip()
# Per-account send tracking + round-robin rotation. Reset daily.
_smtp_state = {}
_smtp_lock = threading.Lock()
_smtp_idx = 0


def _smtp_day():
    return datetime.utcnow().strftime("%Y-%m-%d")


def _smtp_pick_account():
    """Return the next available SMTP account, or None if all are exhausted."""
    global _smtp_idx
    if not _SMTP_ACCOUNTS:
        return None
    with _smtp_lock:
        day = _smtp_day()
        for _ in range(len(_SMTP_ACCOUNTS)):
            acct = _SMTP_ACCOUNTS[_smtp_idx % len(_SMTP_ACCOUNTS)]
            _smtp_idx += 1
            st = _smtp_state.get(acct["user"])
            if not st or st.get("day") != day:
                st = {"day": day, "sent": 0, "failed": 0}
                _smtp_state[acct["user"]] = st
            if st["sent"] < SMTP_DAILY_CAP:
                return acct, st
        return None


def _resolve_ipv4(host):
    """Resolve a hostname to its IPv4 address.

    Render free instances have no IPv6 egress, so connecting to an IPv6
    address gives 'Network is unreachable' (Errno 101) at the socket level.
    Resolving to IPv4 explicitly fixes SMTP (and any other outbound TCP).
    Returns (ipv4_addr, original_host) or (None, original_host) if no IPv4.
    """
    import socket
    try:
        infos = socket.getaddrinfo(host, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0], host
    except Exception:
        pass
    return None, host


def _smtp_send_one(acct, to, subject, html_body):
    """Send one email via a single SMTP account. Returns (ok, err)."""
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart("alternative")
        msg["From"] = acct["from"]
        msg["To"] = to
        msg["Subject"] = subject
        msg.attach(MIMEText(html_body, "html"))
        # Force IPv4: Render has no IPv6 egress, so smtp.gmail.com's IPv6
        # address would fail with 'Network is unreachable'. Connect to the
        # resolved IPv4 but pass the real hostname for TLS SNI/cert.
        ip, host = _resolve_ipv4(SMTP_HOST)
        # Port 465 = direct SMTPS (SSL from the start). Port 587 = STARTTLS
        # (upgrade to TLS after connecting). Use whichever the port implies.
        use_ssl = SMTP_PORT == 465
        # Retry once on timeout: Render's outbound connections can be slow,
        # and a 30s timeout on the first attempt can fail even when the
        # second attempt succeeds.
        for attempt in range(2):
            try:
                if use_ssl:
                    with smtplib.SMTP_SSL(ip or SMTP_HOST, SMTP_PORT, timeout=30, context=None) as s:
                        s.login(acct["user"], acct["pass"])
                        s.sendmail(acct["user"], [to], msg.as_string())
                else:
                    with smtplib.SMTP(ip or SMTP_HOST, SMTP_PORT, timeout=30) as s:
                        s.ehlo(host)
                        s.starttls(host=host)
                        s.ehlo(host)
                        s.login(acct["user"], acct["pass"])
                        s.sendmail(acct["user"], [to], msg.as_string())
                return True, None
            except (smtplib.SMTPException, OSError) as e:
                if attempt == 0:
                    time.sleep(2)
                    continue
                raise
    except smtplib.SMTPException as e:
        return False, f"smtp_{type(e).__name__}: {e}"
    except Exception as e:
        return False, f"smtp_error: {e}"


def _send_email_brevo_api(to, subject, html_body):
    """Send an email via Brevo's REST API (HTTPS, port 443).

    Render's outbound network blocks external SMTP ports (587/465), which
    causes timeouts with Gmail/Brevo SMTP. The Brevo REST API uses HTTPS
    (port 443) which Render always allows. This bypasses the SMTP port
    block entirely.
    """
    try:
        r = requests.post(
            f"{SMTP_API_HOST}/v3/smtp/email",
            headers={"accept": "application/json", "content-type": "application/json",
                     "api-key": SMTP_API_KEY},
            json={
                "sender": {"email": SMTP_API_FROM, "name": "Vadrifts"},
                "to": [{"email": to, "name": "Vadrifts User"}],
                "subject": subject,
                "htmlContent": html_body,
            },
            timeout=15,
        )
        if r.status_code in (200, 201, 202):
            return True, None
        err = r.json().get("message", r.text[:200]) if r.headers.get("content-type", "").startswith("application/json") else r.text[:200]
        return False, f"brevo_api_{r.status_code}: {err}"
    except requests.RequestException as e:
        return False, f"brevo_api_error: {e}"
    except Exception as e:
        return False, f"brevo_api_error: {e}"


def _send_email(to, subject, html_body):
    """Send an email. Brevo HTTP API (primary, bypasses SMTP port block) or
    Gmail SMTP (fallback). Returns (ok, error_or_None). If neither is
    configured, returns (False, 'no_smtp')."""
    # Primary: Brevo HTTP API (HTTPS port 443 - Render allows this)
    if SMTP_API_KEY:
        ok, err = _send_email_brevo_api(to, subject, html_body)
        if ok:
            return True, None
        logger.warning(f"Brevo API send failed: {err}")
        # Fall through to SMTP if Brevo API also fails
    # Fallback: SMTP (if Brevo API not configured or failed)
    smtp_err = None
    if _SMTP_ACCOUNTS:
        picked = _smtp_pick_account()
        if picked:
            acct, st = picked
            ok, err = _smtp_send_one(acct, to, subject, html_body)
            if ok:
                with _smtp_lock:
                    st["sent"] += 1
                return True, None
            with _smtp_lock:
                st["failed"] += 1
            smtp_err = err
            logger.warning(f"SMTP send failed via {acct['user']}: {err}")
        else:
            smtp_err = "all_smtp_accounts_exhausted"
    # Neither Brevo API nor SMTP delivered. Surface the error (or a clear
    # "not configured" message if nothing is set up at all).
    return False, smtp_err or "no_smtp"


# in-memory email verification codes: {uid: (code, email, expiry_timestamp)}
_email_verify_codes = {}

# pending 2-step logins: {uid: {"method": "email"|"totp", "code": str|None, "expiry": ts}}
# After a correct username+password, login is held until a code is verified.
_pending_logins = {}


@lru_cache(maxsize=4)
def _drive_public_audio_tags(time_bucket):
    """Find numbered audio releases alongside the original release."""
    tags = {GITHUB_RELEASE_TAG, "flp-zips"}
    url = f"https://api.github.com/repos/{GITHUB_REPO_FULL}/git/matching-refs/tags/flp-"
    response = requests.get(url, headers={"Accept": "application/vnd.github+json"}, timeout=10)
    if response.status_code != 404:
        response.raise_for_status()
        for ref in response.json():
            match = re.fullmatch(r"refs/tags/((?:flp-audio|flp-preview-mp3)-\d{3,})", ref.get("ref", ""))
            if match:
                tags.add(match.group(1))
    return tuple(sorted(tags))


@lru_cache(maxsize=512)
def _drive_github_project_vocals(flp_id, time_bucket):
    """List actual GitHub vocals for this project in filename order."""
    prefix = f"vocals_{flp_id}_".casefold()
    found = {}
    for tag in _drive_public_audio_tags(time_bucket):
        for name, (_, size) in _drive_release_asset_index(tag, time_bucket).items():
            if not name.casefold().startswith(prefix):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in _DRIVE_AUDIO_EXTENSIONS or size <= 0:
                continue
            url = (f"https://github.com/{GITHUB_REPO_FULL}/releases/download/"
                   f"{requests.utils.quote(tag, safe='')}/{requests.utils.quote(name, safe='')}")
            # A converted MP3 replaces its matching WAV in the player.
            stem = os.path.splitext(name)[0].casefold()
            previous = found.get(stem)
            if previous is None or (ext == ".mp3" and previous[2] != ".mp3"):
                found[stem] = (name, url, ext, size)
    return tuple(sorted(found.values(), key=lambda item: item[0].casefold()))


@app.route('/drive/<flp_id>')
def drive_detail_page(flp_id):
    overrides = flp_store.get_overrides()
    drive_ids = flp_store.get_drive_file_ids()
    # Build the vocals-files map for this FLP so the vocals tab can show
    # every vocal stem (multi-vocals support), not just the first one.
    vocals_map = None
    vfiles, vocal_names = [], {}
    if flp_id in {f.get("id") for f in flps_data}:
        vfiles = flp_store.list_audio_files("vocals", flp_id)
        vocal_names = flp_store.get_vocal_names(flp_id)
        if vfiles:
            vocals_map = {flp_id: [
                dict(v, display_name=(vocal_names.get(v["filename"]) or {}).get("name"),
                     name_source=(vocal_names.get(v["filename"]) or {}).get("source"))
                for v in vfiles
            ]}
    flp = get_flp_by_id(flps_data, flp_id, overrides, drive_ids, vocals_map)
    if not flp:
        return jsonify({"error": "FLP not found"}), 404
    selected_track_index = request.args.get("track", type=int)
    selected_track = None
    tracks_changed = False
    primary_art_changed = False
    missing_art = [(idx, item.get("url")) for idx, item in enumerate(flp.get("track_versions", []))
                   if not item.get("cover") and item.get("url")]
    missing_art.sort(key=lambda entry: (entry[0] != selected_track_index, entry[0]))
    missing_art = missing_art[:8]
    if missing_art:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for (idx, _), artwork in zip(missing_art, pool.map(_soundcloud_artwork, [url for _, url in missing_art])):
                if artwork:
                    flp["track_versions"][idx]["cover"] = artwork
                    if flp["track_versions"][idx].get("is_primary"):
                        flp["cover"] = artwork
                        flp["primary_track_cover"] = artwork
                        primary_art_changed = True
                    else:
                        flp["soundcloud_tracks"][idx - 1]["cover"] = artwork
                    tracks_changed = True
    if tracks_changed:
        resolved_metadata = {"soundcloud_tracks": flp["soundcloud_tracks"]}
        if primary_art_changed:
            resolved_metadata["cover"] = flp.get("cover")
            resolved_metadata["primary_track_cover"] = flp.get("primary_track_cover")
        flp_store.save_override(flp_id, resolved_metadata)
    if selected_track_index is not None and 0 <= selected_track_index < len(flp.get("track_versions", [])):
        selected_track = flp["track_versions"][selected_track_index]
    if GITHUB_REPO_FULL:
        try:
            assets = _drive_github_project_vocals(flp_id, int(time.time() // 21600))
            if assets:
                names_by_stem = {
                    os.path.splitext(v["filename"])[0].casefold(): vocal_names[v["filename"]]
                    for v in vfiles if v["filename"] in vocal_names
                }
                github_vocals = []
                for i, (asset_name, url, ext, size) in enumerate(assets, 1):
                    stored = asset_name[len(f"vocals_{flp_id}_"):]
                    label = names_by_stem.get(os.path.splitext(stored)[0].casefold()) or {}
                    github_vocals.append({
                        "filename": f"Vocals {i}{ext}", "url": url, "size": size, "mimetype": "",
                        "display_name": label.get("name"), "name_source": label.get("source"),
                    })
                # Keep separately supplied previews such as SoundCloud links.
                release_prefix = f"https://github.com/{GITHUB_REPO_FULL}/releases/download/"
                extras = [v for v in flp["vocals_files"]
                          if v.get("url") and not v["url"].startswith((release_prefix, "/drive/media/vocals/"))]
                flp["vocals_files"] = github_vocals + extras
                flp["has_vocals"] = True
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            logger.warning("Could not list GitHub vocals for %s: %s", flp_id, exc)
    try:
        names = {flp["id"]: flp["display_name"]}
        user = _user_ctx(names)
        reqs = flp_store.list_requests(flp_id=flp_id)
        decorated = _decorate_requests(reqs, names)
        for d, r in zip(decorated, reqs):
            d["notes"] = r.get("notes") or ""
        pending = [r for r in decorated if r["status"] == "pending"]
        history = [r for r in decorated if r["status"] != "pending"][:30]
        pending_by_kind = defaultdict(int)
        for r in pending:
            pending_by_kind[r["kind"]] += 1
        # comments + follow + changelog for the new interactive sections
        comments = []
        for c in flp_store.list_comments(flp_id, limit=200):
            comments.append({
                "id": c["id"],
                "body": c["body"],
                "username": c.get("username") or "anonymous",
                "when": _fmt_date(c.get("created_at"), "%b %d, %Y"),
                "mine": bool(user and user["uid"] == c.get("user_uid")),
                "can_delete": bool(user and (
                    user["uid"] == c.get("user_uid") or _is_owner(user)
                )),
            })
        changelog = [{"id": c["id"], "kind": c["kind"], "detail": c.get("detail") or "",
                      "username": c.get("username") or "anonymous",
                      "when": _fmt_date(c.get("created_at"), "%b %d, %Y")}
                     for c in flp_store.list_changelog(flp_id, limit=50)]
        follow_count = flp_store.follow_count("flp", flp_id)
        is_following = bool(user) and flp_store.is_following(user["uid"], "flp", flp_id)
        html_content = render_template(
            'drive_detail.html',
            flp=flp,
            selected_track=selected_track,
            selected_track_index=selected_track_index,
            pending=pending,
            history=history,
            pending_by_kind=dict(pending_by_kind),
            drive_file_id=FLP_DRIVE_FILE_ID,
            request_kinds=DRIVE_REQUEST_KINDS,
            user=user,
            is_owner=_is_owner(user),
            can_direct=_can_edit_direct(user, flp),
            trusted_iq=DRIVE_TRUSTED_IQ,
            google_auth_enabled=GOOGLE_AUTH_ENABLED,
            comments=comments,
            changelog=changelog,
            follow_count=follow_count,
            is_following=is_following,
        )
        return inject_meta_tags(html_content, drive_detail_meta(flp))
    except Exception as e:
        logger.error(f"drive_detail.html render failed: {e}")
        return jsonify({"error": "FLP not found"}), 404


@lru_cache(maxsize=256)
def _cover_palette(url):
    """Read one safe, small cover image and return its dominant vivid color."""
    cleaned, _ = moderation.clean_image_url(url or "")
    if not cleaned:
        return None
    try:
        response = requests.get(cleaned, timeout=(2, 4), allow_redirects=False,
                                headers={"User-Agent": "WifiskeletonDrive/1.0"}, stream=True)
        if response.status_code != 200:
            response.close()
            return None
        length = int(response.headers.get("Content-Length") or 0)
        if length > 4 * 1024 * 1024:
            response.close()
            return None
        raw = bytearray()
        for chunk in response.iter_content(65536):
            if chunk:
                raw.extend(chunk)
                if len(raw) > 4 * 1024 * 1024:
                    response.close()
                    return None
        response.close()
        from PIL import Image
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        image.thumbnail((64, 64))
        quantized = image.quantize(colors=8)
        palette, counts = quantized.getpalette(), quantized.getcolors(64 * 64)
        candidates = []
        for count, index in counts or []:
            red, green, blue = palette[index * 3:index * 3 + 3]
            hue, light, saturation = colorsys.rgb_to_hls(red / 255, green / 255, blue / 255)
            score = count * (0.25 + saturation) if .12 < light < .9 else 0
            candidates.append((score, hue, (red, green, blue)))
        if candidates:
            _, hue, rgb = max(candidates)
            return {"hue": int(hue * 360) % 360,
                    "color": "#%02x%02x%02x" % rgb}
    except Exception as exc:
        logger.debug("Cover palette extraction skipped: %s", exc)
    return None


@app.route('/api/drive/palette/<flp_id>')
def drive_cover_palette(flp_id):
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404
    palette = _cover_palette(flp.get("cover") or "")
    return jsonify({"ok": True, "hue": palette["hue"] if palette else None,
                    "color": palette["color"] if palette else None})


def _proxy_drive_download(file_id, filename, log_label):
    """Proxy a Google Drive file download through the site; redirect to Drive on failure.

    Shared by the per-FLP download route and the full-zip download route. Google
    Drive shows a "virus scan warning" confirm page for large files; we attempt
    the two-step flow (fetch page, extract token, resubmit). If the proxy can't
    get the real file bytes, we NEVER serve HTML as a .zip - we redirect the
    browser to Drive's own URL. Files are streamed in chunks for Render's RAM.
    """
    # The URL the browser is sent to if the proxy can't fetch the file.
    drive_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download"

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    })

    resp = None
    try:
        # Step 1: initial GET. Small files come back as the file; large files
        # come back as an HTML confirm page containing a form + token.
        resp = sess.get(drive_url, stream=True, timeout=60, allow_redirects=True)
        resp.raise_for_status()

        ct = resp.headers.get("Content-Type", "")
        if "text/html" in ct and "<form" in resp.text:
            # Step 2: parse the confirm form and GET it again to get the file.
            confirm = _parse_drive_confirm(resp.text)
            resp.close()
            resp = None
            if confirm is None:
                logger.warning(f"Drive confirm page unreadable for {log_label}, redirecting to Drive")
                return redirect(drive_url, code=302)
            action = confirm.get("action") or drive_url
            # Google's confirm form is a GET: all hidden fields (id, export,
            # confirm, uuid) go in the query string. uuid is required.
            params = dict(confirm.get("params") or {})
            if "id" not in params:
                params["id"] = file_id
            resp = sess.get(action, params=params, stream=True, timeout=120, allow_redirects=True)
            resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning(f"Drive download fetch failed for {log_label}: {exc}, redirecting to Drive")
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        return redirect(drive_url, code=302)

    # Validate: if the response is still HTML (confirm/quota/error page), the
    # proxy didn't get the real file. Redirect to Drive so the browser gets it.
    final_ct = resp.headers.get("Content-Type", "")
    if "text/html" in final_ct:
        logger.warning(f"Drive download returned HTML for {log_label} (ct={final_ct}), redirecting to Drive")
        try:
            resp.close()
        except Exception:
            pass
        return redirect(drive_url, code=302)

    resp_headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Type": resp.headers.get("Content-Type", "application/octet-stream"),
        "Cache-Control": "no-store",
    }
    total = resp.headers.get("Content-Length")
    if total:
        resp_headers["Content-Length"] = total

    def generate():
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            resp.close()

    return Response(generate(), status=200, headers=resp_headers)


def _github_project_download(flp_id):
    """Redirect to the published project ZIP without streaming through Render."""
    repo = GITHUB_REPO_FULL or "skkeletonn/vadrifts-releases"
    tag = requests.utils.quote(GITHUB_RELEASE_TAG, safe="")
    asset = requests.utils.quote(f"{flp_id}.zip", safe="")
    return redirect(f"https://github.com/{repo}/releases/download/{tag}/{asset}")


@app.route('/drive/download/<flp_id>')
def drive_download(flp_id):
    """Download the published ZIP for one project."""
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"error": "FLP not found."}), 404
    return _github_project_download(flp_id)


@app.route('/drive/download-full')
def drive_download_full():
    """Open the full bundle on Google Drive without transferring it through Render."""
    url = (os.environ.get("FULL_DRIVE_URL") or
           "https://drive.usercontent.google.com/download?id=1LmcVLoOQ_b-VuhPcU7vt_avWbi5-h_P7&export=download&authuser=0")
    return redirect(url)


def _drive_api(path, params=None):
    """Call the Drive API v3 with the configured API key.

    Retries with backoff on transient SSL/connection errors (Google drops
    connections under load; a single retry usually succeeds).
    """
    if not DRIVE_API_KEY:
        return None
    params = dict(params or {})
    params["key"] = DRIVE_API_KEY
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(
                f"https://www.googleapis.com/drive/v3/{path}",
                params=params, timeout=30,
            )
            if r.status_code == 200:
                return r.json()
            return None
        except requests.exceptions.RequestException as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    if last_err:
        logger.warning(f"Drive API {path} failed after retries: {last_err}")
    return None


def _find_parent_folder(file_id):
    """Return the folder ID that contains this file (via the Drive API)."""
    data = _drive_api(f"files/{file_id}", {"fields": "parents"})
    if not data:
        return None
    parents = data.get("parents") or []
    return parents[0] if parents else None


def _enumerate_folder(folder_id, base_path="", include_size=False):
    """Recursively list all files in a folder with their zip-relative paths.

    Returns list of (relative_path, file_id). Skips subfolders themselves
    (only their contents are included, preserving the directory structure
    via the relative path).
    """
    items = []
    token = None
    while True:
        params = {
            "q": f"'{folder_id}' in parents",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,mimeType,size)" if include_size else "nextPageToken,files(id,name,mimeType)",
        }
        if token:
            params["pageToken"] = token
        data = _drive_api("files", params)
        if not data:
            if include_size:
                raise RuntimeError("Drive folder metadata could not be read completely.")
            break
        for f in data.get("files", []):
            if not isinstance(f, dict):
                continue
            name = f.get("name") or ""
            rel = f"{base_path}/{name}" if base_path else name
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                items.extend(_enumerate_folder(f["id"], rel, include_size))
            elif include_size:
                items.append((rel, f["id"], int(f.get("size") or 0)))
            else:
                items.append((rel, f["id"]))
        token = data.get("nextPageToken")
        if not token:
            break
    return items


# Folder-zip build cache. Building a folder zip means downloading every
# file in the folder (flp + backups + audio) one-by-one from Drive, which
# takes a long time for big folders. Doing it inside the download request
# made the user wait minutes. Instead, build in a background thread and
# cache the finished zip on disk; downloads then stream instantly.
# flp_id -> {"status": "building"/"ready"/"failed", "path": str, "error": str, "built_at": float}
_folder_zip_cache = {}
_folder_zip_lock = threading.Lock()
_FOLDER_ZIP_TTL = 2 * 60 * 60  # keep built zips for 2 hours
# Only one folder-zip build may run at a time. Multiple concurrent builds
# (one per clicked FLP) multiply Drive connections and crash the box.
_folder_zip_build_sem = threading.Semaphore(1)


def _download_one_file(sess, rel_path, fid, tmpdir, idx):
    """Download a single Drive file to a temp file. Returns (rel_path, tmp_path) on success.

    Retries with backoff on transient SSL/connection errors (Google drops
    connections under load; a retry usually succeeds).
    """
    import os as _os
    tmp_file = _os.path.join(tmpdir, f"{idx}_{_os.path.basename(rel_path)}")
    last_err = None
    for attempt in range(3):
        try:
            dl = sess.get(
                f"https://drive.usercontent.google.com/download?id={fid}&export=download",
                stream=True, timeout=120, allow_redirects=True,
            )
            ct = dl.headers.get("Content-Type", "")
            if "text/html" in ct:
                dl.close()
                return rel_path, None  # skip confirm pages / non-files
            with open(tmp_file, "wb") as out:
                for chunk in dl.iter_content(chunk_size=65536):
                    if chunk:
                        out.write(chunk)
            dl.close()
            return rel_path, tmp_file
        except requests.exceptions.RequestException as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        except Exception as e:
            last_err = e
            break
    logger.warning(f"Drive folder-zip: skipped {rel_path} after retries: {last_err}")
    return rel_path, None



def _recover_vocal_names():
    """Match legacy names using unique file sizes within each Drive folder."""
    if not DRIVE_API_KEY:
        logger.warning("Vocal name recovery skipped: Drive API key unavailable")
        return
    matched = 0
    for flp_id, folder_id in FLP_DRIVE_FOLDER_IDS.items():
        try:
            files = flp_store.list_audio_files("vocals", flp_id)
            names = flp_store.get_vocal_names(flp_id)
            candidates = [v for v in files if re.fullmatch(r"[0-9a-f]{32}\.[A-Za-z0-9]+", v.get("filename", ""))]
            if not any(v["filename"] not in names for v in candidates):
                continue
            items = _enumerate_folder(folder_id, include_size=True)
            audio = [item for item in items if os.path.splitext(item[0])[1].lower() in _DRIVE_AUDIO_EXTENSIONS]
            preferred = [item for item in audio if item[0].lower().startswith("audio/")]
            audio = preferred or audio
            drive_sizes, stored_sizes = defaultdict(list), defaultdict(list)
            for rel, _, size in audio:
                if size > 0:
                    drive_sizes[(size, os.path.splitext(rel)[1].lower())].append(os.path.basename(rel))
            for v in files:
                if v.get("size", 0) > 0:
                    stored_sizes[(v["size"], os.path.splitext(v["filename"])[1].lower())].append(v)
            for v in candidates:
                filename = v["filename"]
                if filename in names:
                    continue
                expected = f"vocals_{flp_id}_{filename}"
                if not (v.get("url") or "").split("?")[0].endswith("/" + expected):
                    continue
                key = (v.get("size", 0), os.path.splitext(filename)[1].lower())
                if len(drive_sizes[key]) == 1 and len(stored_sizes[key]) == 1:
                    if flp_store.set_vocal_name(flp_id, filename, drive_sizes[key][0], "size-match"):
                        matched += 1
        except Exception as exc:
            logger.warning("Vocal name recovery skipped %s: %s", flp_id, exc)
        finally:
            time.sleep(0.4)
    logger.info("Vocal name recovery finished: %s unique size matches", matched)


def _sync_vocals_from_drive(force=False):
    """One-time background sync: pull vocal audio from each FLP's Google Drive
    folder into durable Postgres storage, so vocals appear automatically
    without manual upload. Skips FLPs that already have vocals (stored data is
    durable, so this only runs once per FLP).

    Mirrors how the FLPs themselves were sourced from Drive: enumerate the
    folder, find the audio file (preferring an 'Audio' subfolder), download
    it, and store it via the same save_audio_file path used by uploads.
    """
    if not DRIVE_API_KEY:
        logger.warning("Drive vocals sync: DRIVE_API_KEY not set, skipping")
        return 0
    # Check disk usage before syncing - warn if DB is near the limit.
    disk = flp_store.check_disk_usage()
    if disk:
        logger.info(f"Drive vocals sync: DB disk usage is {disk['db_size_mb']:.1f}MB "
                     f"({disk['percent']}% of 500MB limit)")
    synced = 0
    session = requests.Session()
    total = len(FLP_DRIVE_FOLDER_IDS)
    for i, (flp_id, folder_id) in enumerate(FLP_DRIVE_FOLDER_IDS.items()):
        try:
            ov = flp_store.get_overrides().get(flp_id) or {}
            if ov.get("vocals_url") and not force:
                continue  # already synced/uploaded - durable, don't redo
            items = _enumerate_folder(folder_id)
            # Prefer audio inside an 'Audio' subfolder; fall back to any audio.
            audio_in_audio_folder = [(rel, fid) for rel, fid in items
                                     if rel.lower().startswith("audio/")
                                     and os.path.splitext(rel)[1].lower() in _DRIVE_AUDIO_EXTENSIONS]
            audio_anywhere = [(rel, fid) for rel, fid in items
                              if os.path.splitext(rel)[1].lower() in _DRIVE_AUDIO_EXTENSIONS]
            candidates = audio_in_audio_folder or audio_anywhere
            if not candidates:
                continue
            # Collect ALL audio files from the folder (not just the first),
            # so every vocal stem gets synced, not just one.
            for rel, fid in candidates:
                original_name = os.path.basename(rel)
                ext = os.path.splitext(original_name)[1].lower()
                stored_name = secrets.token_hex(16) + ext
                mimetype = mimetypes.guess_type(original_name)[0] or "application/octet-stream"
                tmpdir = tempfile.mkdtemp(prefix="vsync_")
                ok_rel, tmp_path = _download_one_file(session, rel, fid, tmpdir, 0)
                if not tmp_path:
                    logger.warning(f"Drive vocals sync: could not download {flp_id} ({rel})")
                    continue
                # Skip files over 50MB: a single large audio file loaded fully
                # into memory can OOM-kill Render's 512MB free tier (shows as
                # a 503). The user can manually upload larger stems if needed.
                file_size = os.path.getsize(tmp_path)
                if file_size > 50 * 1024 * 1024:
                    logger.warning(f"Drive vocals sync: skipping {flp_id} ({rel}) - file is {file_size // (1024*1024)}MB (over 50MB limit)")
                    continue
                # Prefer GitHub Releases for storage (unlimited bandwidth, $0).
                # Render's 5GB/month free bandwidth cap gets consumed by audio
                # streaming, so hosting audio on GitHub eliminates that cost.
                # Pass the file path directly - _upload_audio_to_github streams
                # it to GitHub, and save_audio_file reads size from the path.
                github_url = _upload_audio_to_github("vocals", flp_id, stored_name, tmp_path)
                if GITHUB_REPO_FULL and not github_url:
                    logger.warning(f"Drive vocals sync: GitHub rejected {flp_id} ({rel}); leaving it for a later sync")
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    continue
                # Store metadata + github_url in the DB. Audio bytes are NOT
                # stored in the DB - they live on GitHub Releases.
                if not flp_store.save_audio_file("vocals", flp_id, stored_name, mimetype, tmp_path, github_url=github_url):
                    err = flp_store.last_save_error()
                    if err and ("read-only" in err or "read only" in err):
                        # Supabase is in maintenance/read-only mode. Pause longer
                        # and let save_audio_file's retry handle it on the next
                        # file rather than hammering a read-only DB.
                        logger.warning(f"Drive vocals sync: DB read-only, pausing 15s for {flp_id}")
                        time.sleep(15)
                    continue
                flp_store.set_vocal_name(flp_id, stored_name, original_name)
                # Use the GitHub URL as the primary vocals_url so the media
                # route redirects there (no Render bandwidth). Fall back to
                # the local media URL if GitHub upload didn't happen.
                url = github_url or f"/drive/media/vocals/{flp_id}/{stored_name}"
                flp_store.save_override(flp_id, {"vocals_url": url,
                                                 "vocals_filename": original_name,
                                                 "has_vocals": True})
                synced += 1
                if synced % 10 == 0:
                    logger.info(f"Drive vocals sync: {synced} synced so far ({i + 1}/{total})")
                time.sleep(0.3)  # small pause between multiple files in a folder
        except Exception as e:
            logger.warning(f"Drive vocals sync: error on {flp_id}: {e}")
        finally:
            time.sleep(0.4)  # be gentle with Drive rate limits
    logger.info(f"Drive vocals sync complete: {synced} vocals synced from Drive")
    return synced


def _build_folder_zip_bg(flp_id, folder_id, file_id, base_name, zip_name):
    """Background thread: build the folder zip and cache it on disk.

    Files are downloaded in parallel (the per-file Drive download is the slow
    part), then assembled into the zip sequentially (zipping is near-instant).

    A global semaphore ensures only one build runs at a time - concurrent
    builds multiply Drive connections and can crash a small Render instance.
    """
    import zipfile, tempfile, os as _os, shutil

    tmp_path = None
    tmpdir = None
    _folder_zip_build_sem.acquire()
    try:
        files = _enumerate_folder(folder_id)
        if not files:
            with _folder_zip_lock:
                _folder_zip_cache[flp_id] = {"status": "failed", "error": "folder empty"}
            return

        # Work dir for parallel downloads
        tmpdir = tempfile.mkdtemp(prefix=f"flpz_{flp_id}_")
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        })

        # Download all files concurrently. 4 workers is a deliberate balance:
        # enough to be fast, few enough not to trip Google's per-IP connection
        # limits (8 caused SSL drops / anti-abuse on the Render IP).
        downloaded = []
        max_workers = 4
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(_download_one_file, sess, rel, fid, tmpdir, i): rel
                for i, (rel, fid) in enumerate(files)
            }
            for fut in as_completed(futures):
                rel, tmp_file = fut.result()
                if tmp_file:
                    downloaded.append((rel, tmp_file))

        if not downloaded:
            shutil.rmtree(tmpdir, ignore_errors=True)
            with _folder_zip_lock:
                _folder_zip_cache[flp_id] = {"status": "failed", "error": "no files downloaded"}
            return

        # Assemble the zip (fast — ZIP_STORED, no compression)
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp_path = tmp.name
        tmp.close()
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as zf:
            for rel, tmp_file in downloaded:
                try:
                    zf.write(tmp_file, arcname=rel)
                except Exception as e:
                    logger.warning(f"Drive folder-zip: failed to add {rel}: {e}")

        # Clean up the per-file temp downloads
        shutil.rmtree(tmpdir, ignore_errors=True)

        with _folder_zip_lock:
            _folder_zip_cache[flp_id] = {
                "status": "ready", "path": tmp_path, "built_at": time.time(),
            }
        logger.info(f"Drive folder-zip built for {flp_id} ({len(downloaded)} files, parallel)")
    except Exception as e:
        logger.error(f"Drive folder-zip build failed for {flp_id}: {e}")
        if tmp_path:
            try:
                _os.unlink(tmp_path)
            except Exception:
                pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        with _folder_zip_lock:
            _folder_zip_cache[flp_id] = {"status": "failed", "error": str(e)}
    finally:
        _folder_zip_build_sem.release()


def _download_folder_zip(flp_id):
    """Download the published ZIP for this project's folder."""
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"error": "FLP not found."}), 404
    return _github_project_download(flp_id)


@app.route('/drive/download-folder/<flp_id>')
def drive_download_folder(flp_id):
    """Download the whole FLP folder (flp + backups + audio) as one zip."""
    return _download_folder_zip(flp_id)


def _parse_drive_confirm(html):
    """Extract the action URL + all hidden form fields from Drive's confirm page.

    Google's confirm form includes id, export, confirm, and a uuid field - the
    uuid is required for the second request to actually return the file.
    """
    import re
    from urllib.parse import urlencode

    action = None
    m = re.search(r'<form[^>]*action="([^"]+)"', html, re.IGNORECASE)
    if m:
        action = m.group(1).replace("&amp;", "&")

    # Collect every hidden input's name=value pair from the confirm form.
    fields = {}
    for tag in re.finditer(r'<input[^>]*>', html, re.IGNORECASE):
        tag_html = tag.group(0)
        name = re.search(r'name="([^"]+)"', tag_html, re.IGNORECASE)
        value = re.search(r'value="([^"]*)"', tag_html, re.IGNORECASE)
        if name and value:
            fields[name.group(1)] = value.group(1)

    # Only keep the fields the confirm endpoint actually needs.
    keep = {k: fields[k] for k in ("id", "export", "confirm", "uuid") if k in fields}
    if not action and not keep:
        return None
    return {"action": action, "params": keep}

_DRIVE_AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".m4a", ".flac"}
_DRIVE_AUDIO_MAX_BYTES = 100 * 1024 * 1024  # 100 MB; larger instrumentals should use a SoundCloud link


def _drive_audio_upload(slot):
    """Upload an audio file for a slot (instrumental/vocals). Stored durably."""
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    if slot == "vocals" and not _is_owner(user):
        return jsonify({"ok": False, "error": "Vocal uploads are handled by the site owner."}), 403
    if request.content_length and request.content_length > _DRIVE_AUDIO_MAX_BYTES + 1024 * 1024:
        return jsonify({"ok": False, "error": "Audio files must be under 100 MB. For larger files, use a SoundCloud link instead."}), 413
    flp_id = (request.form.get("flp_id") or "").strip()
    upload = request.files.get("audio")
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404
    if not upload or not upload.filename:
        return jsonify({"ok": False, "error": "Choose an audio file first."}), 400
    ext = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if ext not in _DRIVE_AUDIO_EXTENSIONS:
        return jsonify({"ok": False, "error": "Use an MP3, WAV, OGG, M4A or FLAC file."}), 400
    try:
        stream = upload.stream
        here = stream.tell()
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(here)
    except Exception:
        size = request.content_length or 0
    if size <= 0 or size > _DRIVE_AUDIO_MAX_BYTES:
        return jsonify({"ok": False, "error": "Audio files must be under 100 MB. For larger files, use a SoundCloud link instead."}), 400
    allowed, wait = _drive_action_allowed(f"{slot}_upload", user["uid"], cooldown=30,
                                          burst_count=3, burst_window=60, limit=8)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429
    safe_id = secure_filename(flp_id)
    filename = secrets.token_hex(16) + ext
    original_name = secure_filename(upload.filename) or f"{slot}{ext}"
    mimetype = mimetypes.guess_type(upload.filename)[0] or "application/octet-stream"
    # Save uploaded file to a temp file, then stream-upload to GitHub
    # Releases. Loading the full file into memory causes Render's proxy to
    # mangle large request bodies, resulting in 422 file_content errors.
    tmpdir = tempfile.mkdtemp(prefix="upld_")
    tmp_path = os.path.join(tmpdir, filename)
    data_size = 0
    try:
        with open(tmp_path, "wb") as tf:
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                tf.write(chunk)
                data_size += len(chunk)
    except Exception as e:
        logger.error(f"GitHub audio: failed to save upload temp file: {e}")
        return jsonify({"ok": False, "error": "Could not process that audio file."}), 500
    if data_size == 0 or data_size > _DRIVE_AUDIO_MAX_BYTES:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "Audio files must be under 100 MB. For larger files, use a SoundCloud link instead."}), 400
    gh_url = _upload_audio_to_github(slot, safe_id, filename, tmp_path)
    if GITHUB_REPO_FULL and not gh_url:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "GitHub could not store this audio. The upload was not saved; check the server log for the full GitHub error."}), 502
    # Store metadata + github_url in the DB (no BYTEA).
    if not flp_store.save_audio_file(slot, safe_id, filename, mimetype, tmp_path, github_url=gh_url):
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return jsonify({"ok": False, "error": "Could not store that audio file."}), 500
    if slot == "vocals":
        flp_store.set_vocal_name(safe_id, filename, upload.filename or original_name)
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    return jsonify({"ok": True, "url": gh_url or f"/drive/media/{slot}/{safe_id}/{filename}",
                    "filename": original_name})


@app.route('/api/drive/instrumental/upload', methods=['POST'])
def drive_instrumental_upload():
    return _drive_audio_upload("instrumental")


@app.route('/api/drive/vocals/upload', methods=['POST'])
def drive_vocals_upload():
    return jsonify({"ok": False, "error": "Vocals are managed by the archive sync."}), 410


def _github_audio_url(slot, flp_id, filename, release_tag=None):
    """Build the GitHub Releases download URL for an audio asset."""
    if not GITHUB_REPO_FULL:
        return None
    asset_name = f"{slot}_{flp_id}_{filename}"
    return (f"https://github.com/{GITHUB_REPO_FULL}"
            f"/releases/download/{release_tag or GITHUB_RELEASE_TAG}/{asset_name}")


def _upload_audio_to_github(slot, flp_id, filename, src):
    """Upload audio into a sharded release and return its durable URL.

    ZIPs remain on GITHUB_RELEASE_TAG. Audio is separated into numbered
    releases, each kept below GitHub's 1,000 asset ceiling.
    """
    if not GITHUB_TOKEN or not GITHUB_REPO_FULL:
        return None
    asset_name = f"{slot}_{flp_id}_{filename}"
    api_headers = {"Authorization": f"Bearer {GITHUB_TOKEN}",
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
    release = release_tag = None
    for shard in range(1, 10000):
        candidate_tag = f"flp-audio-{shard:03d}"
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO_FULL}/releases/tags/{candidate_tag}",
            headers=api_headers, timeout=30)
        if r.status_code == 404:
            r = requests.post(
                f"https://api.github.com/repos/{GITHUB_REPO_FULL}/releases",
                headers=api_headers,
                json={"tag_name": candidate_tag, "name": f"FLP audio {shard}",
                      "draft": False, "prerelease": False}, timeout=30)
            if r.status_code not in (201, 202):
                logger.error(f"GitHub audio: release create failed tag={candidate_tag} status={r.status_code} body={r.text[:2000]}")
                return None
            release, release_tag = r.json(), candidate_tag
            break
        if r.status_code != 200:
            logger.error(f"GitHub audio: release lookup failed tag={candidate_tag} status={r.status_code} body={r.text[:2000]}")
            return None
        candidate = r.json()
        assets_url = candidate.get("assets_url")
        if not assets_url:
            logger.error(f"GitHub audio: release {candidate_tag} had no assets URL")
            return None
        assets, page_url = [], assets_url
        while page_url:
            ar = requests.get(page_url, headers=api_headers,
                              params={"per_page": 100} if page_url == assets_url else None,
                              timeout=30)
            if ar.status_code != 200:
                logger.error(f"GitHub audio: asset list failed tag={candidate_tag} status={ar.status_code} body={ar.text[:2000]}")
                return None
            assets.extend(ar.json())
            page_url = ar.links.get("next", {}).get("url")
        existing = next((a for a in assets if a.get("name") == asset_name), None)
        if existing:
            dr = requests.delete(existing["url"], headers=api_headers, timeout=30)
            if dr.status_code != 204:
                logger.error(f"GitHub audio: existing asset delete failed tag={candidate_tag} status={dr.status_code} body={dr.text[:2000]}")
                return None
            release, release_tag = candidate, candidate_tag
            break
        if len(assets) < 950:
            release, release_tag = candidate, candidate_tag
            break
    if not release:
        logger.error("GitHub audio: no available release shard found")
        return None
    release_id = release.get("id")
    if not release_id:
        logger.error(f"GitHub audio: release {release_tag} has no ID")
        return None
    if isinstance(src, str):
        try:
            file_size = os.path.getsize(src)
        except OSError:
            logger.error(f"GitHub audio: file not found for upload: {src}")
            return None
    elif isinstance(src, bytes):
        file_size = len(src)
    else:
        logger.error("GitHub audio: unsupported upload source")
        return None
    if file_size <= 0:
        logger.error(f"GitHub audio: upload skipped, empty data for {slot}/{flp_id}/{filename}")
        return None
    logger.info(f"GitHub audio: uploading {slot}/{flp_id}/{filename} ({file_size} bytes) to {release_tag}")
    audio_types = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
                   ".m4a": "audio/mp4", ".flac": "audio/flac"}
    audio_type = audio_types.get(os.path.splitext(filename)[1].lower(), "application/octet-stream")
    upload_headers = {"Authorization": f"Bearer {GITHUB_TOKEN}",
                      "Content-Type": audio_type,
                      "Content-Length": str(file_size)}
    upload_url = (f"https://uploads.github.com/repos/{GITHUB_REPO_FULL}/releases/"
                  f"{release_id}/assets?name={requests.utils.quote(asset_name, safe='')}")
    if isinstance(src, str):
        with open(src, "rb") as upload_file:
            r = requests.post(upload_url, headers=upload_headers,
                              data=upload_file, timeout=300)
    else:
        r = requests.post(upload_url, headers=upload_headers, data=src, timeout=300)
    if r.status_code in (201, 202):
        logger.info(f"GitHub audio: uploaded {slot}/{flp_id}/{filename} ({file_size//1024}KB)")
        return _github_audio_url(slot, flp_id, filename, release_tag)
    try:
        detail = json.dumps(r.json(), ensure_ascii=False, separators=(",", ":"))
    except Exception:
        detail = r.text
    logger.error(f"GitHub audio: upload failed status={r.status_code} tag={release_tag} asset={asset_name} bytes={file_size} body={detail[:4000]}")
    return None

@lru_cache(maxsize=32)
def _drive_release_asset_index(tag, time_bucket):
    """Cache public release metadata. Audio bytes never pass through this endpoint."""
    url = f"https://api.github.com/repos/{GITHUB_REPO_FULL}/releases/tags/{requests.utils.quote(tag, safe='')}"
    response = requests.get(url, headers={"Accept": "application/vnd.github+json"}, timeout=10)
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return {asset["name"]: (asset["id"], asset.get("size", 0))
            for asset in response.json().get("assets", []) if "name" in asset and "id" in asset}


@lru_cache(maxsize=4)
def _drive_audio_release_tags(time_bucket):
    """List numbered audio releases without downloading any audio."""
    url = f"https://api.github.com/repos/{GITHUB_REPO_FULL}/git/matching-refs/tags/flp-"
    response = requests.get(url, headers={"Accept": "application/vnd.github+json"}, timeout=10)
    response.raise_for_status()
    tags = []
    for ref in response.json():
        match = re.fullmatch(r"refs/tags/((?:flp-audio|flp-preview-mp3)-\d{3,})", ref.get("ref", ""))
        if match:
            tags.append(match.group(1))
    return tuple(sorted(set(tags)))


@lru_cache(maxsize=256)
def _drive_find_release_asset(tag, filename, time_bucket):
    """Find the exact filename in its release, including older misplaced links."""
    asset = _drive_release_asset_index(tag, time_bucket).get(filename)
    if asset:
        return tag, asset
    for candidate in _drive_audio_release_tags(time_bucket):
        if candidate == tag:
            continue
        asset = _drive_release_asset_index(candidate, time_bucket).get(filename)
        if asset:
            return candidate, asset
    return tag, None


@lru_cache(maxsize=256)
def _drive_direct_audio_url(tag, filename, time_bucket):
    """Resolve GitHub's download redirect without transferring the audio body."""
    url = (f"https://github.com/{GITHUB_REPO_FULL}/releases/download/"
           f"{requests.utils.quote(tag, safe='')}/{requests.utils.quote(filename, safe='')}")
    response = requests.get(url, stream=True, allow_redirects=False, timeout=10)
    try:
        location = response.headers.get("Location", "")
        host = urlparse(location).hostname or ""
        if response.status_code not in (301, 302, 303, 307, 308):
            raise ValueError(f"GitHub returned HTTP {response.status_code} instead of a media redirect.")
        if not host.endswith(".githubusercontent.com") or urlparse(location).scheme != "https":
            raise ValueError("GitHub returned an unexpected media location.")
        return location
    finally:
        response.close()


@app.route('/api/drive/audio/asset')
def drive_audio_asset():
    raw_source = request.args.get("url", "")
    source = urlparse(raw_source)
    # The player normally receives a local media URL backed by a stored release URL.
    if not source.scheme and not source.netloc:
        local_parts = [unquote(part) for part in source.path.strip("/").split("/")]
        if (len(local_parts) != 5 or local_parts[:3] != ["drive", "media", "vocals"]
                or any(secure_filename(part) != part for part in local_parts[3:])):
            return jsonify(error="Unknown local audio source."), 400
        flp_id, filename = local_parts[3:]
        rec = flp_store.get_audio_file("vocals", flp_id, filename)
        if not rec:
            return jsonify(error="This audio entry is no longer available.", missing=True), 404
        stored_name, mimetype, github_url = rec
        source = urlparse(github_url or _github_audio_url("vocals", flp_id, filename) or "")
    parts = [unquote(part) for part in source.path.strip("/").split("/")]
    if (source.scheme != "https" or source.hostname != "github.com" or len(parts) != 6
            or not GITHUB_REPO_FULL or "/".join(parts[:2]).casefold() != GITHUB_REPO_FULL.casefold()
            or parts[2:4] != ["releases", "download"]):
        return jsonify(error="This source is not a configured GitHub release."), 400
    tag, filename = parts[4:]
    if tag != GITHUB_RELEASE_TAG and not re.fullmatch(r"(?:flp-audio|flp-preview-mp3)-\d{3,}", tag):
        return jsonify(error="Unknown audio release."), 400
    try:
        tag, asset = _drive_find_release_asset(tag, filename, int(time.time() // 21600))
        if not asset:
            return jsonify(error="This exact audio file is missing from the GitHub releases.", missing=True), 404
        if not 0 < asset[1] <= 50 * 1024 * 1024:
            return jsonify(error="This audio file is unavailable or too large for browser loading."), 413
        direct_url = _drive_direct_audio_url(tag, filename, int(time.time() // 90))
        source_url = (f"https://github.com/{GITHUB_REPO_FULL}/releases/download/"
                      f"{requests.utils.quote(tag, safe='')}/{requests.utils.quote(filename, safe='')}")
        response = jsonify(url=f"https://api.github.com/repos/{GITHUB_REPO_FULL}/releases/assets/{asset[0]}",
                           direct_url=direct_url, source_url=source_url, size=asset[1])
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as exc:
        return jsonify(error=str(exc)), 502
    except (requests.RequestException, KeyError):
        return jsonify(error="Could not resolve the GitHub audio link."), 502


def _drive_audio_media(slot, flp_id, filename):
    """Serve a slot's audio. Audio lives on GitHub Releases - redirect there
    (unlimited bandwidth, $0). The DB only stores metadata + github_url."""
    safe_id = secure_filename(flp_id)
    safe_name = secure_filename(filename)
    if safe_id != flp_id or safe_name != filename or os.path.splitext(filename)[1].lower() not in _DRIVE_AUDIO_EXTENSIONS:
        return jsonify({"error": "Not found."}), 404
    # Look up the audio metadata (github_url) from the DB.
    rec = flp_store.get_audio_file(slot, safe_id, filename)
    if not rec:
        return jsonify({"error": f"This {slot} file is no longer available on the site. It may have been removed or replaced."}), 410
    stored_name, mimetype, github_url = rec
    # If we have a GitHub URL, redirect there (audio is hosted on GitHub
    # Releases - unlimited bandwidth, $0). Construct the URL from the asset
    # naming convention if github_url isn't stored, so old rows still work.
    gh_url = github_url or _github_audio_url(slot, safe_id, safe_name)
    if gh_url and GITHUB_REPO_FULL:
        # For downloads, append ?download=1 is meaningless on GitHub - the
        # browser will download the asset. For inline playback, GitHub serves
        # the file directly. Both work.
        return redirect(gh_url)
    # Fallback: no GitHub URL and GITHUB_REPO_FULL not set. This only happens
    # in local-dev (where bytes exist on disk). In production, audio is always
    # on GitHub.
    data_bytes = None
    if not github_url:
        # Local-dev: read from disk as a last resort.
        directory = os.path.join(flp_store.DATA_DIR, flp_store._AUDIO_SLOTS[slot]["dir"], safe_id)
        path = os.path.join(directory, safe_name)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                data_bytes = f.read()
    if data_bytes is None:
        return jsonify({"error": f"This {slot} file is no longer available."}), 410
    download = request.args.get("download") == "1"
    dl_name = stored_name
    if download and slot == "instrumental":
        # Instrumental (single file): use the user's custom filename from
        # the override, falling back to the stored name.
        ov = flp_store.get_overrides().get(safe_id) or {}
        dl_name = ov.get(f"{slot}_filename") or stored_name
    return send_file(io.BytesIO(data_bytes), mimetype=mimetype,
                     as_attachment=bool(download), download_name=dl_name if download else None,
                     conditional=True, max_age=31536000)


@app.route('/drive/media/instrumental/<flp_id>/<filename>')
def drive_instrumental_media(flp_id, filename):
    return _drive_audio_media("instrumental", flp_id, filename)


@app.route('/drive/media/vocals/<flp_id>/<filename>')
def drive_vocals_media(flp_id, filename):
    return _drive_audio_media("vocals", flp_id, filename)


@app.route('/api/drive/request', methods=['POST'])
def submit_drive_request():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status

    data = request.get_json(silent=True) or {}
    flp_id = (data.get("flp_id") or "").strip()
    kind = (data.get("kind") or "").strip()
    value = (data.get("value") or "").strip()
    notes = (data.get("notes") or "").strip()[:300]

    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    if kind not in DRIVE_REQUEST_KINDS or kind == "vocals":
        return jsonify({"ok": False, "error": "Unknown request type."}), 400
    if not value:
        return jsonify({"ok": False, "error": "Add something to the request."}), 400
    value_limit = 20000 if kind == "lyrics" else 6000 if kind == "soundcloud_links" else 2500 if kind == "alt_titles" else 1200 if kind == "about" else 500
    if len(value) > value_limit:
        return jsonify({"ok": False, "error": f"That value is too long ({value_limit} chars max)."}), 400

    # Moderation: slurs, malicious/off-allowlist links, and kind-specific URL checks.
    value, why = moderation.check_request_value(kind, value, flp_id=flp_id)
    if why:
        return jsonify({"ok": False, "error": why}), 400
    if notes:
        ok, why = moderation.check_free_text(notes, "Your notes")
        if not ok:
            return jsonify({"ok": False, "error": why}), 400

    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404

    meta = DRIVE_REQUEST_KINDS[kind]
    owner = _is_owner(user)

    # Nothing to do if it already says that.
    current = {"name": flp.get("name"), "cover": flp.get("cover"), "soundcloud": flp.get("soundcloud"),
               "soundcloud_links": "\n".join(flp.get("soundcloud_links") or []),
               "alt_titles": "\n".join(flp.get("alt_titles") or []),
               "about": flp.get("about"), "lyrics": flp.get("lyrics"),
               "instrumental": flp.get("instrumental_url")}.get(kind)
    if (current or "").strip().lower() == value.lower():
        return jsonify({"ok": False, "error": "It already says that."}), 400

    allowed, wait = _drive_action_allowed("edit", user["uid"], cooldown=30,
                                          burst_count=3, burst_window=30, limit=60)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429

    # Direct edit: the owner anywhere, trusted contributors on any project.
    if _can_edit_direct(user, flp):
        rid = flp_store.add_request(flp_id, kind, value, notes, user["uid"], user["username"],
                                    0 if owner else meta["points"])
        if rid is None:
            return jsonify({"ok": False, "error": "Could not save the edit."}), 500
        flp_store.set_request_status(rid, "approved")
        _, bonus = _apply_request({"id": rid, "flp_id": flp_id, "kind": kind, "value": value,
                                   "user_uid": user["uid"], "points": meta["points"]},
                                  approval_bonus=0)
        if not owner:
            for owner_uid in flp_store.get_owner_uids():
                flp_store.add_notification(
                    owner_uid, "edit", f"{user['username']} edited {flp['display_name']}",
                    f"{meta['label'].title()}: {value[:140]}", f"/drive/{flp_id}")
        # Ping everyone following this track that it was updated.
        for fol in flp_store.list_flp_followers(flp_id):
            if fol["uid"] == user["uid"]:
                continue
            flp_store.add_notification(
                fol["uid"], "track", f"{flp['display_name']} was updated",
                f"{user['username']} added {meta['label'].title()}: {value[:140]}", f"/drive/{flp_id}")
        return jsonify({"ok": True, "applied": True, "points": bonus, "request_id": rid})

    # Everyone else: queue for review. One open suggestion per field per person.
    for r in flp_store.list_requests(status="pending", flp_id=flp_id, user_uid=user["uid"]):
        if r.get("kind") == kind:
            return jsonify({"ok": False, "error": "You already have a pending suggestion for that."}), 400

    ip = _drive_client_ip()
    now = time.time()
    history = [t for t in _drive_request_history[ip] if now - t < 3600]
    _drive_request_history[ip] = history
    if history and now - history[-1] < DRIVE_IP_COOLDOWN_SECONDS:
        wait = max(1, int(DRIVE_IP_COOLDOWN_SECONDS - (now - history[-1])) + 1)
        return jsonify({"ok": False, "error": f"Slow down — try again in {wait}s."}), 429
    if len(history) >= DRIVE_IP_HOURLY_CAP:
        return jsonify({"ok": False, "error": "Hourly limit hit. Try again later."}), 429
    if flp_store.request_count_today(user["uid"]) >= DRIVE_USER_DAILY_CAP:
        return jsonify({"ok": False, "error": "Daily request limit hit. Try again tomorrow."}), 429

    rid = flp_store.add_request(flp_id, kind, value, notes, user["uid"], user["username"], meta["points"])
    if rid is None:
        return jsonify({"ok": False, "error": "Could not save the request."}), 500

    # SoundCloud auto-confirm: if the track resolves, its title matches the
    # FLP, and (when a cutoff is set) it was uploaded before that date, apply
    # the suggestion immediately instead of queueing it for owner review.
    if kind == "soundcloud":
        auto_ok, auto_reason, _auto_info = _soundcloud_autoconfirm(flp, value)
        if auto_ok:
            flp_store.set_request_status(rid, "approved")
            _, bonus = _apply_request({"id": rid, "flp_id": flp_id, "kind": kind, "value": value,
                                       "user_uid": user["uid"], "points": meta["points"]},
                                     approval_bonus=10)
            # Notify the owner that a suggestion was auto-confirmed (transparency).
            for owner_uid in flp_store.get_owner_uids():
                flp_store.add_notification(
                    owner_uid, "autoconfirm", f"Auto-confirmed {meta['label'].title()}",
                    f"{user['username']} on {flp['display_name']}: {value[:140]} ({auto_reason})",
                    f"/drive/{flp_id}")
            # Ping followers that this track was updated.
            for fol in flp_store.list_flp_followers(flp_id):
                if fol["uid"] == user["uid"]:
                    continue
                flp_store.add_notification(
                    fol["uid"], "track", f"{flp['display_name']} was updated",
                    f"{user['username']} added {meta['label'].title()}: {value[:140]}", f"/drive/{flp_id}")
            _drive_request_history[ip].append(now)
            return jsonify({"ok": True, "applied": True, "auto_confirmed": True,
                            "points": bonus, "request_id": rid})

    # In-site notification is the main channel for suggestions. We deliberately
    # do NOT ping the Discord bot for every change request - only moderation
    # alerts (reports, avatar flags) go there, to keep the channel quiet.
    for owner_uid in flp_store.get_owner_uids():
        flp_store.add_notification(
            owner_uid, "suggestion", f"New {meta['label'].title()} suggestion",
            f"{user['username']} on {flp['display_name']}: {value[:140]}", f"/drive/{flp_id}#suggestions")

    # IQ is earned when the suggestion is approved (see drive_admin_decide).
    _drive_request_history[ip].append(now)
    return jsonify({"ok": True, "applied": False, "points": meta["points"], "request_id": rid})


@app.route('/api/drive/edit', methods=['POST'])
def submit_drive_edit_batch():
    """Edit multiple fields (name, cover, soundcloud) in one submission.

    Body: {flp_id, edits: {name: value, cover: value, soundcloud: value}}
    For each field the user filled in:
      - If they can edit directly (owner or trusted contributor),
        the change is applied immediately.
      - Otherwise it queues as a suggestion for the owner to review.
    SoundCloud edits run through auto-confirm like single submissions.
    """
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status

    data = request.get_json(silent=True) or {}
    flp_id = (data.get("flp_id") or "").strip()
    edits = data.get("edits") or {}
    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    if not isinstance(edits, dict) or not edits:
        return jsonify({"ok": False, "error": "Nothing to save."}), 400

    # Normalise: only keep valid kinds with a non-empty value.
    cleaned = {}
    limits = {"name": 500, "cover": 500, "soundcloud": 500, "soundcloud_links": 6000, "soundcloud_tracks": 16000, "alt_titles": 2500, "about": 1200,
              "lyrics": 20000, "instrumental": 500, "instrumental_filename": 300}
    for kind, limit in limits.items():
        val = (edits.get(kind) or "").strip()
        if val:
            cleaned[kind] = val[:limit]
    if not cleaned:
        return jsonify({"ok": False, "error": "Nothing to save."}), 400

    # Filenames ride along with their uploads so downloads save under the
    # uploader's original names. Pull them out before the kind loop so they
    # aren't treated as standalone requestable fields.
    inst_filename = cleaned.pop("instrumental_filename", "").strip()[:300]
    voc_filename = cleaned.pop("vocals_filename", "").strip()[:300]

    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404

    allowed, wait = _drive_action_allowed("edit", user["uid"], cooldown=30,
                                          burst_count=3, burst_window=30, limit=60)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429

    can_direct = _can_edit_direct(user, flp)
    ip = _drive_client_ip()
    now = time.time()
    history = [t for t in _drive_request_history[ip] if now - t < 3600]
    _drive_request_history[ip] = history
    if len(history) + len(cleaned) > DRIVE_IP_HOURLY_CAP:
        return jsonify({"ok": False, "error": "Hourly limit hit. Try again later."}), 429
    if not can_direct and flp_store.request_count_today(user["uid"]) + len(cleaned) > DRIVE_USER_DAILY_CAP:
        return jsonify({"ok": False, "error": "Daily request limit hit. Try again tomorrow."}), 429
    existing_pending = {r.get("kind") for r in flp_store.list_requests(status="pending", flp_id=flp_id, user_uid=user["uid"])}
    if not can_direct and any(kind in existing_pending for kind in cleaned):
        return jsonify({"ok": False, "error": "You already have a pending suggestion for one of those fields."}), 400
    for kind, value in list(cleaned.items()):
        clean_value, why = moderation.check_request_value(kind, value, flp_id=flp_id)
        if why:
            return jsonify({"ok": False, "error": why}), 400
        cleaned[kind] = clean_value

    applied = []
    queued = []
    points_earned = 0

    for kind, value in cleaned.items():
        meta = DRIVE_REQUEST_KINDS[kind]
        current = {"name": flp.get("name"), "cover": flp.get("cover"),
                   "soundcloud": flp.get("soundcloud"), "soundcloud_links": "\n".join(flp.get("soundcloud_links") or []),
                   "soundcloud_tracks": json.dumps(flp.get("soundcloud_tracks") or [], ensure_ascii=False),
                   "alt_titles": "\n".join(flp.get("alt_titles") or []), "about": flp.get("about"),
                   "lyrics": flp.get("lyrics"), "instrumental": flp.get("instrumental_url")}.get(kind)
        if (current or "").strip().lower() == value.lower():
            continue

        if can_direct:
            rid = flp_store.add_request(flp_id, kind, value, "", user["uid"], user["username"],
                                        0 if _is_owner(user) else meta["points"],
                                        extra=(inst_filename if kind == "instrumental"
                                                else voc_filename if kind == "vocals" else ""))
            if rid is None:
                return jsonify({"ok": False, "error": "Could not save the edit."}), 500
            flp_store.set_request_status(rid, "approved")
            _, bonus = _apply_request({"id": rid, "flp_id": flp_id, "kind": kind, "value": value,
                                       "user_uid": user["uid"], "points": meta["points"],
                                       "filename": (inst_filename if kind == "instrumental"
                                                     else voc_filename if kind == "vocals" else "")},
                                      approval_bonus=0)
            points_earned += bonus
            applied.append(kind)
        else:
            rid = flp_store.add_request(flp_id, kind, value, "", user["uid"], user["username"],
                                        meta["points"],
                                        extra=(inst_filename if kind == "instrumental"
                                                else voc_filename if kind == "vocals" else ""))
            if rid is None:
                return jsonify({"ok": False, "error": "Could not save the request."}), 500
            if kind == "soundcloud":
                auto_ok, auto_reason, _ = _soundcloud_autoconfirm(flp, value)
                if auto_ok:
                    flp_store.set_request_status(rid, "approved")
                    _, bonus = _apply_request({"id": rid, "flp_id": flp_id, "kind": kind, "value": value,
                                               "user_uid": user["uid"], "points": meta["points"]},
                                              approval_bonus=10)
                    points_earned += bonus
                    applied.append(kind)
                    for owner_uid in flp_store.get_owner_uids():
                        flp_store.add_notification(
                            owner_uid, "autoconfirm", f"Auto-confirmed {meta['label'].title()}",
                            f"{user['username']} on {flp['display_name']}: {value[:140]} ({auto_reason})",
                            f"/drive/{flp_id}")
                else:
                    queued.append(kind)
            else:
                queued.append(kind)

    if not applied and not queued:
        return jsonify({"ok": False, "error": "Nothing changed. Edit at least one field before submitting."}), 400

    for kind in queued:
        meta = DRIVE_REQUEST_KINDS[kind]
        for owner_uid in flp_store.get_owner_uids():
            flp_store.add_notification(
                owner_uid, "suggestion", f"New {meta['label'].title()} suggestion",
                f"{user['username']} on {flp['display_name']}", f"/drive/{flp_id}#suggestions")

    # If anything was applied directly, ping the track's followers.
    if applied:
        labels = ", ".join(DRIVE_REQUEST_KINDS[k]["label"].title() for k in applied)
        for fol in flp_store.list_flp_followers(flp_id):
            if fol["uid"] == user["uid"]:
                continue
            flp_store.add_notification(
                fol["uid"], "track", f"{flp['display_name']} was updated",
                f"{user['username']} added {labels}", f"/drive/{flp_id}")

    _drive_request_history[ip].append(now)
    return jsonify({"ok": True, "applied": applied, "queued": queued, "points": points_earned})


@app.route('/api/drive/points')
def drive_points_route():
    user = _current_user()
    if not user:
        return jsonify({"ok": True, "username": "", "points": 0, "logged_in": False})
    return jsonify({
        "ok": True,
        "username": user["username"],
        "points": user["points"],
        "logged_in": True,
    })


@app.route('/api/drive/leaderboard')
def drive_leaderboard_route():
    return jsonify({"ok": True, "leaderboard": flp_store.get_leaderboard()})


@app.route('/api/drive/account/register', methods=['POST'])
def drive_register():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "")
    # Cloudflare Turnstile: only enforced when BOTH keys are set, so the site
    # stays usable without it. Bots can only do damage with accounts, so the
    # challenge runs here (and on login) rather than on every page.
    if turnstile_enforced():
        token = (data.get("turnstile") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "Complete the verification challenge first."}), 400
        if not verify_turnstile(token, _suggestion_client_ip()):
            # Token was sent but Cloudflare rejected it - almost always a
            # site/secret key or domain mismatch, not a detection problem.
            return jsonify({"ok": False, "error": "Verification failed. If it keeps happening, the captcha keys or site domain are misconfigured."}), 400
    if OWNER_USERNAME and username.lower() == OWNER_USERNAME.lower():
        return jsonify({"ok": False, "error": "That username is taken."}), 400
    ok, why = moderation.check_username(username)
    if not ok:
        return jsonify({"ok": False, "error": why}), 400
    user, err = flp_store.register_user(username, password)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    session["drive_uid"] = user["uid"]
    # Send new accounts straight to their profile to finish setup, per the
    # Genius-style flow (profile page is where appearance is edited).
    return jsonify({"ok": True, "username": user["username"], "points": user["points"],
                    "redirect": f"/drive/u/{user['username']}"})


@app.route('/api/drive/account/login', methods=['POST'])
def drive_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "")
    user = flp_store.verify_user(username, password)
    if not user:
        return jsonify({"ok": False, "error": "Wrong username or password."}), 401
    # 2-step login: after credentials check, hold the session until a code is
    # verified. Prefer email code (Gmail SMTP); fall back to authenticator
    # (TOTP) if the user set one up. If neither is available, allow direct
    # login so accounts without email/authenticator aren't locked out.
    totp_secret = user.get("totp_secret")
    has_email = bool(user.get("email"))
    method = None
    if has_email:
        method = "email"
    elif totp_secret:
        method = "totp"
    if method is None:
        # No 2FA configured for this account - log in directly.
        session["drive_uid"] = user["uid"]
        return jsonify({"ok": True, "username": user["username"], "points": user["points"],
                        "needs_code": False})
    _pending_logins[user["uid"]] = {
        "method": method, "code": None, "expiry": time.time() + 15 * 60,
        "attempts": 0, "last_sent": 0,
    }
    return jsonify({"ok": True, "username": user["username"], "needs_code": True,
                    "method": method})


@app.route('/api/drive/account/logout', methods=['POST'])
def drive_logout():
    session.pop("drive_uid", None)
    return jsonify({"ok": True})


# 2-step login: after username+password passes, send a code (email or
# authenticator) and verify it before completing the session.
@app.route('/api/drive/login/send-code', methods=['POST'])
def drive_login_send_code():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    user = flp_store.get_user_by_username(username)
    if not user:
        return jsonify({"ok": False, "error": "Wrong username or password."}), 401
    pending = _pending_logins.get(user["uid"])
    if not pending or time.time() > pending["expiry"]:
        return jsonify({"ok": False, "error": "Your login session expired. Please log in again."}), 400
    if pending["method"] == "email":
        if time.time() - pending.get("last_sent", 0) < 45:
            return jsonify({"ok": False, "error": "Wait a moment before requesting another code."}), 429
        profile = flp_store.get_profile(user["uid"])
        email = profile.get("email") or ""
        if not email:
            return jsonify({"ok": False, "error": "No email on this account. Use the authenticator code instead."}), 400
        code = f"{secrets.randbelow(1000000):06d}"
        pending["code"] = code
        pending["last_sent"] = time.time()
        sent, err = _send_email(
            email, "Your Vadrifts login code",
            f"<div style='font-family:sans-serif'><p>Your Vadrifts login code is:</p>"
            f"<p style='font-size:28px;font-weight:700;letter-spacing:.3em'>{code}</p>"
            f"<p style='color:#666'>It expires in 15 minutes.</p></div>")
        if sent:
            return jsonify({"ok": True, "sent": True, "method": "email"})
        hint = " Check your SMTP account credentials and app password (Gmail requires an app password, not your login password) and that the account hasn't hit its daily send cap."
        return jsonify({"ok": False, "sent": False, "method": "email",
                        "error": "Email send failed - " + (err or "SMTP rejected it") + hint}), 502
    # TOTP method - no code to send; the user enters the authenticator code directly.
    return jsonify({"ok": True, "sent": False, "method": "totp"})


@app.route('/api/drive/login/verify', methods=['POST'])
def drive_login_verify():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    code = (data.get("code") or "").strip()
    user = flp_store.get_user_by_username(username)
    if not user:
        return jsonify({"ok": False, "error": "Wrong username or password."}), 401
    pending = _pending_logins.get(user["uid"])
    if not pending or time.time() > pending["expiry"]:
        _pending_logins.pop(user["uid"], None)
        return jsonify({"ok": False, "error": "Your login session expired. Please log in again."}), 400
    if pending["method"] == "email":
        if code != pending["code"]:
            pending["attempts"] = pending.get("attempts", 0) + 1
            if pending["attempts"] >= 6:
                _pending_logins.pop(user["uid"], None)
                return jsonify({"ok": False, "error": "Too many incorrect codes. Please log in again."}), 429
            return jsonify({"ok": False, "error": "Wrong code. Try again."}), 400
        flp_store.update_profile(user["uid"], {"email_verified": True})
    elif pending["method"] == "totp":
        secret = user.get("totp_secret")
        if not secret or not _totp_verify(secret, code):
            pending["attempts"] = pending.get("attempts", 0) + 1
            if pending["attempts"] >= 6:
                _pending_logins.pop(user["uid"], None)
                return jsonify({"ok": False, "error": "Too many incorrect codes. Please log in again."}), 429
            return jsonify({"ok": False, "error": "That authenticator code didn't work. Check your app and try again."}), 400
    else:
        return jsonify({"ok": False, "error": "No verification method. Please log in again."}), 400
    _pending_logins.pop(user["uid"], None)
    session["drive_uid"] = user["uid"]
    if session.get("google_pending_username", "").lower() == username.lower():
        session.pop("google_pending_username", None)
    return jsonify({"ok": True, "username": user["username"], "points": user["points"]})


# ----- Google Sign-In (OAuth 2.0) -----

def _google_redirect_uri():
    """Build the absolute callback URL from the current request."""
    base = request.host_url.rstrip("/")
    return base + "/drive/auth/google/callback"


@app.route('/drive/auth/google')
def drive_google_auth():
    """Redirect to Google's OAuth consent screen."""
    if not GOOGLE_AUTH_ENABLED:
        return jsonify({"ok": False, "error": "Google sign-in is not configured on the server."}), 503
    # Bots must clear the same challenge as register/login - the token is
    # appended to the link by the auth modal (window.__renderTurnstile).
    if turnstile_enforced():
        token = (request.args.get("turnstile") or "").strip()
        if not token or not verify_turnstile(token, _suggestion_client_ip()):
            return redirect("/drive?auth_error=captcha", 302)
    state = secrets.token_urlsafe(24)
    session["google_oauth_state"] = state
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        "scope": GOOGLE_AUTH_SCOPE,
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params), 302)


@app.route('/drive/auth/google/callback')
def drive_google_auth_callback():
    """Handle Google's redirect back: exchange code, fetch profile, sign in."""
    if not GOOGLE_AUTH_ENABLED:
        return jsonify({"ok": False, "error": "Google sign-in is not configured on the server."}), 503
    error = request.args.get("error")
    if error:
        return redirect("/drive?auth_error=" + urlencode({"error": error}), 302)
    code = request.args.get("code", "")
    state = request.args.get("state", "")
    expected_state = session.pop("google_oauth_state", None)
    if not code or not state or not expected_state or state != expected_state:
        return redirect("/drive?auth_error=" + urlencode({"error": "State mismatch. Please try again."}), 302)

    # Exchange the code for an access token.
    try:
        token_r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": _google_redirect_uri(),
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        if token_r.status_code != 200:
            return redirect("/drive?auth_error=" + urlencode({"error": "Google token exchange failed."}), 302)
        token_j = token_r.json()
        access_token = token_j.get("access_token")
        if not access_token:
            return redirect("/drive?auth_error=" + urlencode({"error": "No access token returned."}), 302)
        # Fetch the user's profile.
        profile_r = requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        if profile_r.status_code != 200:
            return redirect("/drive?auth_error=" + urlencode({"error": "Could not load Google profile."}), 302)
        profile = profile_r.json()
    except requests.RequestException:
        return redirect("/drive?auth_error=" + urlencode({"error": "Network error during Google sign-in."}), 302)

    google_id = profile.get("sub")
    email = (profile.get("email") or "").strip().lower()
    if not google_id:
        return redirect("/drive?auth_error=" + urlencode({"error": "Google account has no ID."}), 302)
    if not email or not profile.get("email_verified"):
        return redirect("/drive?auth_error=" + urlencode({"error": "Google must provide a verified email to sign in."}), 302)

    # If this Google account is already linked, sign in directly.
    existing = flp_store.get_user_by_google_id(google_id)
    if existing:
        if email:
            flp_store.update_profile(existing["uid"], {"email": email, "email_verified": True})
        else:
            return redirect("/drive?auth_error=" + urlencode({"error": "Google did not return an email for this account."}), 302)
        _pending_logins[existing["uid"]] = {"method": "email", "code": None, "expiry": time.time() + 15 * 60, "attempts": 0, "last_sent": 0}
        session["google_pending_username"] = existing["username"]
        return redirect("/drive?google_code=1", 302)

    # Otherwise, link to an existing account by email, or auto-create one.
    linked = None
    if email:
        linked = _find_user_by_email(email)
    if linked:
        if not flp_store.link_google_id(linked["uid"], google_id):
            return redirect("/drive?auth_error=" + urlencode({"error": "That Google account is already linked to another user."}), 302)
        # Google proved the email - mark it verified.
        if email:
            flp_store.update_profile(linked["uid"], {"email": email, "email_verified": True})
        _pending_logins[linked["uid"]] = {"method": "email", "code": None, "expiry": time.time() + 15 * 60, "attempts": 0, "last_sent": 0}
        session["google_pending_username"] = linked["username"]
        return redirect("/drive?google_code=1", 302)

    # Auto-create an account. Username derived from the Google name (falling
    # back to email/id), and the Google display name + email are stored so the
    # profile isn't just the raw email local-part.
    g_name = (profile.get("name") or profile.get("given_name") or "").strip()
    base_name = re.sub(r"[^A-Za-z0-9._-]", "", g_name)[:24] if g_name else ""
    if not base_name:
        base_name = re.sub(r"[^A-Za-z0-9._-]", "", email.split("@")[0])[:24] if email else ("g" + google_id[-8:])
    if not base_name:
        base_name = "user" + google_id[-6:]
    username = base_name
    n = 1
    while True:
        if not flp_store.get_user_by_username(username):
            break
        n += 1
        suffix = str(n) if n < 100 else google_id[-3:] + str(n)
        username = (base_name + suffix)[:24]
    ok, why = moderation.check_username(username)
    if not ok:
        return redirect("/drive?auth_error=" + urlencode({"error": why}), 302)
    user, err = flp_store.register_user(username, secrets.token_urlsafe(20))
    if err or not user:
        return redirect("/drive?auth_error=" + urlencode({"error": err or "Could not create account."}), 302)
    flp_store.link_google_id(user["uid"], google_id)
    # Store the Google display name + email privately (email is never shown publicly).
    prof_fields = {}
    if g_name:
        prof_fields["display_name"] = g_name
    if email:
        prof_fields["email"] = email
        prof_fields["email_verified"] = True   # Google already verified it
    if prof_fields:
        flp_store.update_profile(user["uid"], prof_fields)
    _pending_logins[user["uid"]] = {"method": "email", "code": None, "expiry": time.time() + 15 * 60, "attempts": 0, "last_sent": 0}
    session["google_pending_username"] = user["username"]
    return redirect("/drive?google_code=1", 302)


def _find_user_by_email(email):
    """Find an account only when its email was previously verified."""
    return flp_store.get_user_by_email(email)


_profile_edit_history = defaultdict(list)


def _profile_rate_ok(uid, limit=50, window=3600):
    now = time.time()
    hist = [t for t in _profile_edit_history[uid] if now - t < window]
    if len(hist) >= limit:
        _profile_edit_history[uid] = hist
        return False
    hist.append(now)
    _profile_edit_history[uid] = hist
    return True


@app.route('/api/drive/profile', methods=['POST'])
def drive_profile_save():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    if not _profile_rate_ok(user["uid"]):
        return jsonify({"ok": False, "error": "Slow down. Try again later."}), 429
    data = request.get_json(silent=True) or {}
    owner = _is_owner(user)
    fields = {}
    profile_now = flp_store.get_profile(user["uid"])
    rename_to = None

    if "username" in data:
        candidate = re.sub(r"\s+", "", (data.get("username") or "")).strip()
        if candidate.lower() != user["username"].lower():
            remaining = _cooldown_remaining(profile_now.get("username_changed_at"), 7)
            if remaining:
                return jsonify({"ok": False, "error": f"You can change your username again in {max(1, (remaining + 86399) // 86400)} day(s)."}), 429
            ok, why = moderation.check_username(candidate)
            if not ok:
                return jsonify({"ok": False, "error": why}), 400
            if OWNER_USERNAME and candidate.lower() == OWNER_USERNAME.lower():
                return jsonify({"ok": False, "error": "That username is reserved."}), 400
            rename_to = candidate

    if "display_name" in data:
        name = re.sub(r"\s+", " ", (data.get("display_name") or "")).strip()
        existing_display_name = profile_now.get("display_name") or user["username"]
        if name != existing_display_name:
            remaining = _cooldown_remaining(profile_now.get("display_name_changed_at"), 5)
            if remaining:
                return jsonify({"ok": False, "error": f"You can change your display name again in {max(1, (remaining + 86399) // 86400)} day(s)."}), 429
        if name:
            ok, why = moderation.check_display_name(name)
            if not ok:
                return jsonify({"ok": False, "error": why}), 400
            if not owner:
                if moderation.names_clash(name, OWNER_USERNAME or "\0"):
                    return jsonify({"ok": False, "error": "That name is reserved. Pick something that's yours."}), 400
                for r in flp_store.get_leaderboard(limit=100000):
                    if r["username"].lower() != user["username"].lower() and (
                            moderation.names_clash(name, r["username"]) or
                            (r.get("display_name") and moderation.names_clash(name, r["display_name"]))):
                        return jsonify({"ok": False, "error": "That name is too close to another account's."}), 400
        if name != (profile_now.get("display_name") or user["username"]):
            fields["display_name"] = name
            fields["display_name_changed_at"] = datetime.utcnow()

    if "bio" in data:
        bio = (data.get("bio") or "").strip()
        ok, why = moderation.check_bio(bio)
        if not ok:
            return jsonify({"ok": False, "error": why}), 400
        fields["bio"] = bio

    if "links" in data:
        if not isinstance(data["links"], dict):
            return jsonify({"ok": False, "error": "Bad links."}), 400
        clean, why = moderation.check_links_dict(data["links"], is_owner=owner)
        if why:
            return jsonify({"ok": False, "error": why}), 400
        fields["links"] = clean

    if "email" in data:
        email = (data.get("email") or "").strip().lower()[:120]
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return jsonify({"ok": False, "error": "That email doesn't look right."}), 400
        fields["email"] = email
        if email != (profile_now.get("email") or ""):
            fields["email_verified"] = False

    if data.get("done"):
        fields["profile_done"] = True

    if rename_to:
        if not flp_store.rename_user(user["uid"], rename_to, datetime.utcnow()):
            return jsonify({"ok": False, "error": "That username is taken or could not be saved."}), 400
        with _usercard_cache_lock:
            _usercard_cache.clear()
    if not fields:
        if rename_to:
            return jsonify({"ok": True, "username": rename_to})
        return jsonify({"ok": False, "error": "Nothing to save."}), 400
    if not flp_store.update_profile(user["uid"], fields):
        return jsonify({"ok": False, "error": "Could not save your profile."}), 500
    return jsonify({"ok": True, "username": rename_to or user["username"]})


@app.route('/api/drive/profile/avatar', methods=['POST'])
def drive_profile_avatar():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    if not _profile_rate_ok(user["uid"], limit=20):
        return jsonify({"ok": False, "error": "Slow down. Try again later."}), 429
    if request.form.get("remove"):
        flp_store.set_avatar(user["uid"], None)
        return jsonify({"ok": True, "avatar_url": ""})
    f = request.files.get("avatar")
    if not f:
        return jsonify({"ok": False, "error": "Choose an image first."}), 400
    raw = f.read(avatar_tools.MAX_UPLOAD_BYTES + 1)
    data, why = avatar_tools.process_avatar(raw)
    if why:
        return jsonify({"ok": False, "error": why}), 400
    if not flp_store.set_avatar(user["uid"], data):
        return jsonify({"ok": False, "error": "Could not save the image."}), 500
    # First-pass content moderation: auto-flag NSFW/gore avatars (NSFWJS +
    # Sightengine when keys are set, skin-tone heuristic fallback).
    flagged, flag_reason = moderation.check_avatar_moderation(raw)
    flp_store.flag_avatar(user["uid"], flagged, flag_reason if flagged else "")
    # Auto-approve clean avatars so they show immediately; only flagged ones
    # stay hidden until the owner clears the flag.
    flp_store.update_profile(user["uid"], {"avatar_approved": not flagged})
    prof = flp_store.get_profile(user["uid"])
    return jsonify({"ok": True, "avatar_url": _avatar_url(user["username"], prof["avatar_v"]),
                    "auto_flagged": flagged, "pending_review": flagged})


@app.route('/api/drive/admin/profile/reset', methods=['POST'])
def drive_admin_profile_reset():
    """Owner moderation: wipe someone's display name, bio, links and picture."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target.get("role") == "owner":
        return jsonify({"ok": False, "error": "That's you."}), 400
    flp_store.reset_profile(target["uid"])
    flp_store.add_notification(target["uid"], "moderation", "Your profile was reset",
                               "Your display name, bio, links and picture were removed by the owner.",
                               f"/drive/u/{target['username']}")
    return jsonify({"ok": True})


@app.route('/api/drive/admin/user/delete', methods=['POST'])
def drive_admin_user_delete():
    """Owner moderation: delete a user account and all its data."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target.get("role") == "owner":
        return jsonify({"ok": False, "error": "Owner accounts can't be deleted."}), 400
    if not flp_store.delete_user(target["uid"]):
        return jsonify({"ok": False, "error": "Could not delete user."}), 500
    return jsonify({"ok": True})


@app.route('/api/drive/admin/user/verify', methods=['POST'])
def drive_admin_user_verify():
    """Owner moderation: manually verify or unverify a user's account."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    flag = bool(data.get("verified", True))
    flp_store.update_profile(target["uid"], {"verified": flag})
    return jsonify({"ok": True, "verified": flag})


@app.route('/api/drive/track/verify', methods=['POST'])
def drive_track_verify():
    """Owner locks a track: once verified, only the owner can edit it.
    Non-owners can still submit suggestions, but they queue for owner review."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    flp_id = (data.get("flp_id") or "").strip()
    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404
    flag = bool(data.get("verified", True))
    flp_store.save_override(flp_id, {"verified": flag})
    return jsonify({"ok": True, "verified": flag})


@app.route('/api/drive/sizes')
def drive_sizes():
    """Per-FLP folder sizes, sourced from GitHub release asset sizes when
    GITHUB_REPO_FULL is configured. Returns {flp_id: size_in_bytes}."""
    out = {}
    repo = (os.environ.get("GITHUB_REPO_FULL") or "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    tag = (os.environ.get("GITHUB_RELEASE_TAG") or "flp-zips").strip()
    if not repo:
        return jsonify({"ok": True, "sizes": out})
    try:
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code == 200:
            for asset in (r.json().get("assets") or []):
                name = asset.get("name") or ""
                if name.endswith(".zip"):
                    out[name[:-4]] = int(asset.get("size") or 0)
    except Exception as e:
        logger.warning(f"drive_sizes: GitHub fetch failed: {e}")
    return jsonify({"ok": True, "sizes": out})


@app.route('/api/drive/notifications')
def drive_notifications_route():
    user = _current_user()
    if not user:
        return jsonify({"ok": True, "logged_in": False, "unread": 0, "items": []})
    items = [{
        "id": n["id"], "kind": n["kind"], "title": n["title"], "body": n["body"] or "",
        "link": n["link"] or "", "read": bool(n["read"]),
        "when": _fmt_date(n["created_at"], "%b %d, %H:%M"),
    } for n in flp_store.list_notifications(user["uid"], 30)]
    return jsonify({"ok": True, "logged_in": True, "unread": flp_store.count_unread(user["uid"]), "items": items})


@app.route('/api/drive/notifications/read', methods=['POST'])
def drive_notifications_read_route():
    user = _current_user()
    if not user:
        return jsonify({"ok": False, "error": "Log in first."}), 401
    flp_store.mark_notifications_read(user["uid"])
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Comments
# --------------------------------------------------------------------------

@app.route('/api/drive/comments')
def drive_comments_route():
    flp_id = (request.args.get("flp_id") or "").strip()
    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    user = _current_user()
    items = []
    for c in flp_store.list_comments(flp_id, limit=200):
        items.append({
            "id": c["id"], "body": c["body"], "username": c.get("username") or "anonymous",
            "when": _fmt_date(c.get("created_at"), "%b %d, %Y"),
            "mine": bool(user and user["uid"] == c.get("user_uid")),
            "can_delete": bool(user and (user["uid"] == c.get("user_uid") or _is_owner(user))),
        })
    return jsonify({"ok": True, "comments": items, "count": len(items)})


@app.route('/api/drive/users/suggest')
def drive_user_suggest():
    query = (request.args.get("q") or "").strip().lower()[:24]
    if len(query) < 1:
        return jsonify({"ok": True, "items": []})
    matches = [u for u in flp_store.get_leaderboard(limit=1000)
               if u.get("username", "").lower().startswith(query)]
    matches.sort(key=lambda u: u["username"].lower())
    return jsonify({"ok": True, "items": [
        {"username": u["username"], "name": u.get("display_name") or u["username"],
         "avatar": _avatar_url(u["username"], u.get("avatar_v"))}
        for u in matches[:8]
    ]})


@app.route('/api/drive/comments', methods=['POST'])
def drive_comment_add():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    data = request.get_json(silent=True) or {}
    flp_id = (data.get("flp_id") or "").strip()
    body = (data.get("body") or "").strip()
    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    if not body:
        return jsonify({"ok": False, "error": "Write something."}), 400
    if len(body) > 1000:
        return jsonify({"ok": False, "error": "Comments are 1000 characters max."}), 400
    ok, why = moderation.check_free_text(body, "Your comment")
    if not ok:
        return jsonify({"ok": False, "error": why}), 400
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404
    allowed, wait = _drive_action_allowed("comment", user["uid"], cooldown=20,
                                          burst_count=4, burst_window=30, limit=20)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429
    cid = flp_store.add_comment(flp_id, user["uid"], user["username"], body)
    if cid is None:
        return jsonify({"ok": False, "error": "Could not post the comment."}), 500
    notified = set()
    for match in list(re.finditer(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9_.-]{3,24})", body))[:5]:
        mentioned = flp_store.get_user_by_username(match.group(1))
        if not mentioned:
            mentioned = flp_store.get_user_by_username(match.group(1).rstrip(".,!?;:"))
        if not mentioned or mentioned["uid"] == user["uid"] or mentioned["uid"] in notified:
            continue
        notified.add(mentioned["uid"])
        flp_store.add_notification(
            mentioned["uid"], "mention", f"{user['username']} mentioned you",
            f"On {flp['display_name']}: {body[:180]}", f"/drive/{flp_id}#comment-{cid}")
    return jsonify({"ok": True, "id": cid, "when": _fmt_date(datetime.utcnow().isoformat(), "%b %d, %Y")})


@app.route('/api/drive/comments/<int:cid>/delete', methods=['POST'])
def drive_comment_delete(cid):
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    is_owner = _is_owner(user)
    if not flp_store.delete_comment(cid, user["uid"], is_owner=is_owner):
        return jsonify({"ok": False, "error": "Not allowed."}), 403
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Follows (tracks + users)
# --------------------------------------------------------------------------

@app.route('/api/drive/follow', methods=['POST'])
def drive_follow_toggle():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    data = request.get_json(silent=True) or {}
    target_type = (data.get("target_type") or "").strip()
    target_id = (data.get("target_id") or "").strip()
    if target_type not in ("flp", "user"):
        return jsonify({"ok": False, "error": "Bad target."}), 400
    if not target_id:
        return jsonify({"ok": False, "error": "Bad target."}), 400
    if target_type == "flp" and not get_flp_by_id(flps_data, target_id, flp_store.get_overrides(), flp_store.get_drive_file_ids()):
        return jsonify({"ok": False, "error": "FLP not found."}), 404
    if target_type == "user" and not flp_store.get_user_by_username(target_id):
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target_id.lower() == user["username"].lower() and target_type == "user":
        return jsonify({"ok": False, "error": "You can't follow yourself."}), 400
    allowed, wait = _drive_action_allowed("follow", user["uid"], cooldown=20,
                                          burst_count=8, burst_window=20, limit=120)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429
    now_following = flp_store.toggle_follow(user["uid"], target_type, target_id)
    if now_following is None:
        return jsonify({"ok": False, "error": "Could not update follow."}), 500
    return jsonify({"ok": True, "following": now_following,
                    "count": flp_store.follow_count(target_type, target_id)})


# --------------------------------------------------------------------------
# Changelog (per-FLP "what changed" feed)
# --------------------------------------------------------------------------

@app.route('/api/drive/changelog')
def drive_changelog_route():
    flp_id = (request.args.get("flp_id") or "").strip()
    if not flp_id:
        return jsonify({"ok": False, "error": "Missing FLP."}), 400
    items = []
    for c in flp_store.list_changelog(flp_id, limit=50):
        items.append({
            "id": c["id"], "kind": c["kind"], "detail": c.get("detail") or "",
            "username": c.get("username") or "anonymous",
            "when": _fmt_date(c.get("created_at"), "%b %d, %Y"),
        })
    return jsonify({"ok": True, "changelog": items})


# --------------------------------------------------------------------------
# Hover tooltips: a user's card (bio, links, rank) for any page
# --------------------------------------------------------------------------

# Short-TTL cache for hover usercards. Hovering usernames fires a request
# per user; without caching every first-hover is a remote DB round-trip, which
# feels slow (especially across Supabase blips). 60s TTL keeps hovers instant
# while staying fresh enough that profile edits show up quickly.
_usercard_cache = {}  # username_lower -> (expires_at, response_dict)
_usercard_cache_lock = __import__("threading").Lock()
_USERCARD_TTL = 60


@app.route('/api/drive/usercard/<username>')
def drive_usercard(username):
    uname_lower = (username or "").lower()
    now = time.time()
    with _usercard_cache_lock:
        cached = _usercard_cache.get(uname_lower)
        if cached and cached[0] > now:
            return jsonify(cached[1])
    target = flp_store.get_user_card(username)
    if not target:
        with _usercard_cache_lock:
            _usercard_cache[uname_lower] = (now + _USERCARD_TTL, {"ok": False, "error": "User not found."})
        return jsonify({"ok": False, "error": "User not found."}), 404
    resp = {
        "ok": True,
        "username": target["username"],
        "shown_name": target.get("display_name") or target["username"],
        "bio": target.get("bio") or "",
        "rank": rank_info(target["points"])["name"],
        "points": target["points"],
        "avatar_url": _avatar_url(target["username"], target.get("avatar_v")),
        "discord_verified": bool(target.get("discord_id") and target.get("discord_id") in DISCORD_VERIFIED_USER_IDS and not target.get("discord_review")),
        "verified": bool(target.get("verified")) or bool(target.get("discord_id") and target.get("discord_id") in DISCORD_VERIFIED_USER_IDS and not target.get("discord_review")) or _is_owner(target),
        "is_owner": _is_owner(target),
    }
    with _usercard_cache_lock:
        _usercard_cache[uname_lower] = (now + _USERCARD_TTL, resp)
    return jsonify(resp)


# --------------------------------------------------------------------------
# Discord identity linking and allowlisted verification
# --------------------------------------------------------------------------

def _discord_redirect_uri():
    """Build the absolute callback URL from the current request.

    Uses the request host so the callback matches whichever domain the user
    is actually on (vadrifts.onrender.com or valorium.onrender.com). Must
    match the URI registered in the Discord Developer Portal exactly.

    DISCORD_OAUTH_REDIRECT_URI env var only takes effect if set to a custom
    URL (not the default vadrifts fallback) - otherwise dynamic host wins.
    """
    if DISCORD_OAUTH_REDIRECT_URI and "vadrifts" not in DISCORD_OAUTH_REDIRECT_URI:
        return DISCORD_OAUTH_REDIRECT_URI
    base = request.host_url.rstrip("/")
    return base + "/drive/auth/discord/callback"


@app.route('/drive/auth/discord')
def drive_discord_auth():
    user = _current_user()
    if not user:
        return redirect("/drive?auth=login", 302)
    if not DISCORD_OAUTH_ENABLED:
        return redirect(f"/drive/u/{user['username']}?discord=unconfigured", 302)
    state = secrets.token_urlsafe(32)
    session["discord_oauth_state"] = state
    session["discord_oauth_uid"] = user["uid"]
    params = {"client_id": DISCORD_OAUTH_CLIENT_ID, "redirect_uri": _discord_redirect_uri(),
              "response_type": "code", "scope": "identify", "state": state, "prompt": "consent"}
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params), 302)


@app.route('/drive/auth/discord/callback')
def drive_discord_auth_callback():
    state = request.args.get("state", "")
    expected = session.pop("discord_oauth_state", None)
    uid = session.pop("discord_oauth_uid", None)
    if request.args.get("error"):
        return redirect("/drive?auth_error=discord_cancelled", 302)
    if not DISCORD_OAUTH_ENABLED or not uid or not state or state != expected or not request.args.get("code"):
        return redirect("/drive?auth_error=discord_state", 302)
    user = flp_store.get_user(uid)
    if not user:
        return redirect("/drive?auth_error=discord_account", 302)
    try:
        token_r = requests.post("https://discord.com/api/oauth2/token", data={
            "client_id": DISCORD_OAUTH_CLIENT_ID, "client_secret": DISCORD_OAUTH_CLIENT_SECRET,
            "grant_type": "authorization_code", "code": request.args["code"],
            "redirect_uri": _discord_redirect_uri(),
        }, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
        if token_r.status_code != 200:
            # Surface Discord's actual error so it isn't silently swallowed.
            logger.error("Discord token exchange failed: %s %s", token_r.status_code, token_r.text)
            raise ValueError(f"Discord token exchange failed: {token_r.text}")
        access_token = token_r.json().get("access_token")
        profile_r = requests.get("https://discord.com/api/users/@me",
                                headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
        if profile_r.status_code != 200:
            logger.error("Discord identity read failed: %s %s", profile_r.status_code, profile_r.text)
            raise ValueError("Could not read Discord identity")
        discord_profile = profile_r.json()
    except (requests.RequestException, ValueError, TypeError) as exc:
        logger.error("Discord OAuth callback error: %s", exc)
        return redirect(f"/drive/u/{user['username']}?discord=failed", 302)

    discord_id = str(discord_profile.get("id") or "")
    discord_name = str(discord_profile.get("global_name") or discord_profile.get("username") or "").strip()[:100]
    if not discord_id.isdigit() or not discord_name:
        return redirect(f"/drive/u/{user['username']}?discord=failed", 302)
    previous = flp_store.get_profile(uid)
    old_id, old_name = previous.get("discord_id") or "", previous.get("discord_username") or ""
    other_user = flp_store.get_user_by_discord_id(discord_id)
    collision = other_user and other_user["uid"] != uid
    changed_id = bool(old_id and old_id != discord_id)
    changed_name = bool(old_id == discord_id and old_name and old_name.casefold() != discord_name.casefold())
    if collision or changed_id:
        # Do not transfer a badge or overwrite the established identity. Keep
        # the old link and ask the owner to review this claim.
        flp_store.update_profile(uid, {"discord_review": True})
        why = "Discord account already linked to another Drive profile" if collision else "Previously linked Discord account changed"
        if collision:
            flp_store.update_profile(other_user["uid"], {"discord_review": True})
            flp_store.add_notification(other_user["uid"], "verification", "Discord claim needs review",
                                       f"Another Drive account tried to claim your linked Discord identity ({discord_name}). Your badge is paused while the owner checks it.",
                                       f"/drive/u/{other_user['username']}")
        for owner_uid in flp_store.get_owner_uids():
            flp_store.add_notification(owner_uid, "verification", "Discord identity needs review",
                                       f"{user.get('username')} attempted to link {discord_name} ({discord_id}): {why}.",
                                       f"/drive/u/{user.get('username')}")
        _notify_discord_moderation("Discord identity needs review",
                                   f"**{user.get('username')}** attempted to link `{discord_name}` (`{discord_id}`): {why}.")
        return redirect(f"/drive/u/{user['username']}?discord=review", 302)

    # A name change alone shouldn't block verification when the Discord ID
    # is already on the verified allowlist — the ID is the immutable identity.
    # Only flag for review if the ID isn't verified (potential account change).
    review = bool(previous.get("discord_review") or (changed_name and discord_id not in DISCORD_VERIFIED_USER_IDS))
    flp_store.update_profile(uid, {"discord_id": discord_id, "discord_username": discord_name,
                                   "discord_review": review})
    if changed_name:
        for owner_uid in flp_store.get_owner_uids():
            flp_store.add_notification(owner_uid, "verification", "Discord username changed",
                                       f"{user.get('username')}'s linked Discord display name changed from {old_name} to {discord_name}; badge paused pending review.",
                                       f"/drive/u/{user.get('username')}")
        _notify_discord_moderation("Discord username changed",
                                   f"**{user.get('username')}**: `{old_name}` → `{discord_name}` (`{discord_id}`). Review before restoring verification.")
    return redirect(f"/drive/u/{user['username']}?discord={'review' if review else 'linked'}", 302)


# --------------------------------------------------------------------------
# 2-step verification (authenticator app / TOTP) - free, no external service
# --------------------------------------------------------------------------

@app.route('/api/drive/verify/status')
def drive_verify_status():
    user = _current_user()
    if not user:
        return jsonify({"ok": True, "logged_in": False, "verified": False, "has_secret": False})
    return jsonify({"ok": True, "logged_in": True, "verified": bool(user.get("totp_verified")),
                    "has_secret": bool(user.get("totp_secret"))})


@app.route('/api/drive/verify/setup', methods=['POST'])
def drive_verify_setup():
    """Generate a TOTP secret + otpauth URI for the user to enter into their
    authenticator app. Does not verify yet - they must confirm a code."""
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    secret = _totp_new_secret()
    flp_store.update_profile(user["uid"], {"totp_secret": secret, "totp_verified": False})
    uri = _totp_otpauth_uri(secret, user["username"])
    return jsonify({"ok": True, "secret": secret, "otpauth_uri": uri})


@app.route('/api/drive/verify/confirm', methods=['POST'])
def drive_verify_confirm():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"ok": False, "error": "Enter the 6-digit code."}), 400
    secret = user.get("totp_secret")
    if not secret:
        return jsonify({"ok": False, "error": "Set up authenticator first."}), 400
    if not _totp_verify(secret, code):
        return jsonify({"ok": False, "error": "That code didn't work. Check your authenticator and try again."}), 400
    flp_store.update_profile(user["uid"], {"totp_verified": True})
    return jsonify({"ok": True, "verified": True})


@app.route('/api/drive/verify/reset', methods=['POST'])
def drive_verify_reset():
    """Clear the authenticator setup so the user can re-enroll."""
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    flp_store.update_profile(user["uid"], {"totp_secret": "", "totp_verified": False})
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Email verification (2-step) via Gmail SMTP, with a UI fallback if not configured
# --------------------------------------------------------------------------

@app.route('/api/drive/email/send', methods=['POST'])
def drive_email_send():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()[:120]
    if not email:
        return jsonify({"ok": False, "error": "Enter an email."}), 400
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return jsonify({"ok": False, "error": "That email doesn't look right."}), 400
    code = f"{random.randint(0, 999999):06d}"
    _email_verify_codes[user["uid"]] = (code, email, time.time() + 15 * 60)
    sent, err = _send_email(
        email, "Your Vadrifts verification code",
        f"<div style='font-family:sans-serif'><p>Your Vadrifts verification code is:</p>"
        f"<p style='font-size:28px;font-weight:700;letter-spacing:.3em'>{code}</p>"
        f"<p style='color:#666'>It expires in 15 minutes.</p></div>")
    if sent:
        return jsonify({"ok": True, "sent": True})
    # Email sending isn't configured, or SMTP rejected/failed the send.
    # We deliberately do NOT return the code: showing it in the UI defeats
    # the purpose of verification (it proves nothing if anyone can read the
    # code from the page). Surface the real reason instead so the user knows
    # to fix the sender config / use a deliverable address.
    logger.warning(f"drive_email_send: email send failed for {user['username']}: {err}")
    if err == "no_smtp":
        return jsonify({"ok": False, "sent": False,
                        "error": "Email sending isn't configured on this server. Set Gmail SMTP (SMTP_USER/SMTP_PASS or SMTP_ACCOUNTS with an app password) to enable verification."}), 503
    hint = " Check your SMTP account credentials and app password (Gmail requires an app password, not your login password) and that the account hasn't hit its daily send cap."
    return jsonify({"ok": False, "sent": False,
                    "error": "Email send failed - " + (err or "SMTP rejected it") + hint}), 502


@app.route('/api/drive/email/confirm', methods=['POST'])
def drive_email_confirm():
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    entry = _email_verify_codes.get(user["uid"])
    if not entry:
        return jsonify({"ok": False, "error": "Request a new code first."}), 400
    stored, email, expiry = entry
    if time.time() > expiry:
        _email_verify_codes.pop(user["uid"], None)
        return jsonify({"ok": False, "error": "That code expired. Request a new one."}), 400
    if code != stored:
        return jsonify({"ok": False, "error": "Wrong code. Try again."}), 400
    _email_verify_codes.pop(user["uid"], None)
    flp_store.update_profile(user["uid"], {"email": email, "email_verified": True})
    return jsonify({"ok": True, "verified": True, "email": email})


# --------------------------------------------------------------------------
# Avatar moderation (owner)
# --------------------------------------------------------------------------

@app.route('/api/drive/avatar/flag', methods=['POST'])
def drive_avatar_flag():
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target.get("role") == "owner":
        return jsonify({"ok": False, "error": "That's you."}), 400
    flagged = bool(data.get("flagged"))
    reason = (data.get("reason") or "").strip()[:300]
    flp_store.flag_avatar(target["uid"], flagged, reason)
    flp_store.add_notification(target["uid"], "moderation",
                               "Your profile picture was moderated",
                               reason or ("Hidden by the owner." if flagged else "Your picture is showing again."),
                               f"/drive/u/{target['username']}")
    return jsonify({"ok": True, "flagged": flagged})


@app.route('/api/drive/avatar/approve', methods=['POST'])
def drive_avatar_approve():
    """Owner: approve a pending avatar (so it shows) or reject it (hide it)."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target.get("role") == "owner":
        return jsonify({"ok": False, "error": "That's you."}), 400
    approved = bool(data.get("approved"))
    flp_store.update_profile(target["uid"], {"avatar_approved": approved})
    flp_store.add_notification(target["uid"], "moderation",
                               "Your profile picture was approved" if approved else "Your profile picture was rejected",
                               "It's now visible on your profile." if approved else "It's hidden until you upload a new one.",
                               f"/drive/u/{target['username']}")
    return jsonify({"ok": True, "approved": approved})


@app.route('/api/drive/user/discord-review', methods=['POST'])
def drive_discord_review_clear():
    """Owner confirms a flagged Discord identity after checking the claim."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    profile = flp_store.get_profile(target["uid"])
    if not profile.get("discord_id"):
        return jsonify({"ok": False, "error": "This profile has no linked Discord identity."}), 400
    flp_store.update_profile(target["uid"], {"discord_review": False})
    flp_store.add_notification(target["uid"], "verification", "Discord identity reviewed",
                               "The owner reviewed your linked Discord identity. If its ID is on the approved list, your badge is active again.",
                               f"/drive/u/{target['username']}")
    return jsonify({"ok": True})


@app.route('/api/drive/user/discord-reset', methods=['POST'])
def drive_discord_link_reset():
    """Owner removes a disputed Discord link so it can be safely relinked."""
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    data = request.get_json(silent=True) or {}
    target = flp_store.get_user_by_username(data.get("username") or "")
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target.get("role") == "owner":
        return jsonify({"ok": False, "error": "The owner identity cannot be reset here."}), 400
    flp_store.update_profile(target["uid"], {"discord_id": None, "discord_username": "", "discord_review": False})
    flp_store.add_notification(target["uid"], "verification", "Discord link removed",
                               "The owner removed the disputed Discord link. You can connect the correct account from Settings.",
                               f"/drive/u/{target['username']}")
    return jsonify({"ok": True})


@app.route('/api/drive/discord/unlink', methods=['POST'])
def drive_discord_self_unlink():
    """A user removes their OWN Discord link so they can re-verify cleanly."""
    user = _current_user()
    if not user:
        return jsonify({"ok": False, "error": "Log in first."}), 401
    if not user.get("discord_id"):
        return jsonify({"ok": False, "error": "You don't have a Discord link to remove."}), 400
    flp_store.update_profile(user["uid"], {"discord_id": None, "discord_username": "", "discord_review": False})
    return jsonify({"ok": True})


@app.route('/api/drive/report', methods=['POST'])
def drive_report():
    """Report a user or a comment. Creates an owner notification and pings
    the Discord bot. Anonymous-friendly: reports don't require login so victims
    can report without an account, but we rate-limit by IP."""
    data = request.get_json(silent=True) or {}
    target_type = (data.get("target_type") or "user").strip()   # user | comment
    target_id = (data.get("target_id") or "").strip()
    reason = (data.get("reason") or "").strip()[:500]
    if target_type not in ("user", "comment"):
        return jsonify({"ok": False, "error": "Invalid report target."}), 400
    if not target_id:
        return jsonify({"ok": False, "error": "Nothing to report."}), 400
    if not reason:
        return jsonify({"ok": False, "error": "Add a short reason."}), 400

    ip = _suggestion_client_ip()
    allowed, wait = _drive_action_allowed("report", ip, cooldown=15, limit=5)
    if not allowed:
        return jsonify({"ok": False, "error": f"Slow down—try again in {wait}s."}), 429

    who = ""
    link = "/drive"
    if target_type == "user":
        target = flp_store.get_user_by_username(target_id)
        who = f"user **{target_id}**" if target else f"user **{target_id}** (not found)"
        link = f"/drive/u/{target_id}" if target else "/drive"
    else:
        who = f"comment **{target_id}**"
        link = "/drive"

    for owner_uid in flp_store.get_owner_uids():
        flp_store.add_notification(owner_uid, "report", "New report",
                                   f"{who}: {reason}", link)
    _notify_discord_moderation("New report", f"**{who}**\n{reason}")
    return jsonify({"ok": True})


# Discord webhook for moderation alerts (reports, flags, verifications).
# Reuses SUGGESTION_WEBHOOK_URL unless REPORT_WEBHOOK_URL is set separately.
REPORT_WEBHOOK_URL = os.environ.get("REPORT_WEBHOOK_URL") or os.environ.get("SUGGESTION_WEBHOOK_URL") or ""


def _notify_discord_moderation(title, body):
    """Ping the Discord bot with a moderation alert (reports/flags only)."""
    if not REPORT_WEBHOOK_URL or requests is None:
        return
    embed = {"title": title, "description": body, "color": 0xe30000,
             "timestamp": datetime.utcnow().isoformat()}
    try:
        requests.post(REPORT_WEBHOOK_URL,
                      json={"username": "vadrifts", "embeds": [embed],
                            "allowed_mentions": {"parse": []}}, timeout=8)
    except requests.RequestException as exc:
        logger.warning(f"Moderation webhook failed (ignored): {exc}")


DRIVE_ADMIN_KEY = os.environ.get("FLP_ADMIN_KEY", "")


@app.route('/drive/guidelines')
def drive_guidelines_page():
    """Community guidelines / terms page for Wifiskeleton Drive."""
    return render_template('drive_guidelines.html', user=_user_ctx({}))


# NOTE: the /drive/admin moderation page was removed (replaced by the
# notification-driven review flow). The /api/drive/admin/* endpoints remain
# for backend moderation actions (decide/override/import-ids/profile-reset).


@app.route('/api/drive/admin/decide', methods=['POST'])
def drive_admin_decide():
    data = request.get_json(silent=True) or {}
    if not _admin_authorized(data.get("key")):
        return jsonify({"ok": False, "error": "Not authorized."}), 403

    rid = data.get("request_id")
    decision = data.get("decision")
    reason = (data.get("reason") or "").strip()[:300]
    if decision not in ("approve", "reject"):
        return jsonify({"ok": False, "error": "Invalid decision."}), 400

    pending = flp_store.list_requests(status="pending")
    req = next((r for r in pending if r.get("id") == rid), None)
    if not req:
        return jsonify({"ok": False, "error": "Request not found or already handled."}), 404

    flp_store.set_request_status(rid, "approved" if decision == "approve" else "rejected")
    flp = get_flp_by_id(flps_data, req["flp_id"], flp_store.get_overrides(), flp_store.get_drive_file_ids())
    flp_name = (flp or {}).get("display_name") or req["flp_id"]
    label = _KIND_LABEL.get(req["kind"], req["kind"]).lower()

    if decision == "approve":
        override, bonus = _apply_request(req)
        if req.get("user_uid"):
            flp_store.add_notification(
                req["user_uid"], "accepted", f"Your {label} suggestion was accepted",
                f"{flp_name}" + (f" · +{bonus} IQ" if bonus else ""), f"/drive/{req['flp_id']}")
        # Ping everyone following this track that it was updated.
        for fol in flp_store.list_flp_followers(req["flp_id"]):
            if req.get("user_uid") and fol["uid"] == req["user_uid"]:
                continue
            flp_store.add_notification(
                fol["uid"], "track", f"{flp_name} was updated",
                f"{req.get('username') or 'A contributor'}'s {label} suggestion was accepted",
                f"/drive/{req['flp_id']}")
        return jsonify({"ok": True, "applied": override, "bonus": bonus})

    if req.get("user_uid"):
        flp_store.add_notification(
            req["user_uid"], "rejected", f"Your {label} suggestion wasn't accepted",
            f"{flp_name}" + (f" · {reason}" if reason else ""), f"/drive/{req['flp_id']}")
    return jsonify({"ok": True})


@app.route('/api/drive/admin/override', methods=['POST'])
def drive_admin_override():
    data = request.get_json(silent=True) or {}
    if not _admin_authorized(data.get("key")):
        return jsonify({"ok": False, "error": "Not authorized."}), 403

    flp_id = (data.get("flp_id") or "").strip()
    flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides())
    if not flp:
        return jsonify({"ok": False, "error": "FLP not found."}), 404

    override = {}
    if "name" in data:
        override["name"] = (data.get("name") or "").strip() or None
    if "cover" in data:
        override["cover"] = (data.get("cover") or "").strip() or None
    if "soundcloud" in data:
        override["soundcloud"] = (data.get("soundcloud") or "").strip() or None
    if "has_instrumental" in data:
        override["has_instrumental"] = bool(data.get("has_instrumental"))
    if not override:
        return jsonify({"ok": False, "error": "Nothing to change."}), 400

    flp_store.save_override(flp_id, override)
    return jsonify({"ok": True, "override": override})


@app.route('/api/drive/admin/override/delete', methods=['POST'])
def drive_admin_override_delete():
    data = request.get_json(silent=True) or {}
    if not _admin_authorized(data.get("key")):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    flp_id = (data.get("flp_id") or "").strip()
    flp_store.delete_override(flp_id)
    return jsonify({"ok": True})


@app.route('/api/drive/admin/cache/warm', methods=['POST'])
def drive_admin_cache_warm():
    """Owner-only: manually prime the read cache so pages are fast right after a deploy.

    The in-memory cache is lost on every Render restart/redeploy. Hitting this
    once after deploying forces get_overrides() and get_drive_file_ids() to
    fetch from Postgres and cache the result, so the first real page loads don't
    pay the DB round-trip cost. Safe to hit whenever; it just refreshes the cache.
    """
    if not _is_owner(_current_user()):
        return jsonify({"ok": False, "error": "Not authorized."}), 403
    try:
        overrides = flp_store.get_overrides()
        file_ids = flp_store.get_drive_file_ids()
        return jsonify({
            "ok": True,
            "overrides_cached": len(overrides),
            "file_ids_cached": len(file_ids),
        })
    except Exception as e:
        logger.error(f"Cache warm failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/drive/admin/import-ids', methods=['POST'])
def drive_admin_import_ids():
    """Bulk-import per-FLP Drive file IDs from a pasted list.

    Accepts lines in any of these formats (one per line, blank lines ignored):
      filename, drive_id
      filename drive_id
      filename=drive_id
      https://drive.google.com/file/d/<drive_id>/view
      https://drive.google.com/file/d/<drive_id>/preview

    Matches filenames case-insensitively against the catalog. Existing mappings
    are replaced. Returns how many were matched vs. skipped.
    """
    data = request.get_json(silent=True) or {}
    if not _admin_authorized(data.get("key")):
        return jsonify({"ok": False, "error": "Not authorized."}), 403

    raw = (data.get("text") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "Nothing to import."}), 400

    # Build a case-insensitive filename -> flp_id lookup from the catalog.
    name_to_id = {}
    for flp in flps_data:
        name_to_id[flp.get("filename", "").strip().lower()] = flp.get("id") or flp.get("filename", "")

    mapping = {}
    skipped = []
    import re
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # Pull a Drive file ID out of a URL if present.
        url_match = re.search(r'/file/d/([A-Za-z0-9_-]+)', line)
        if url_match:
            drive_id = url_match.group(1)
            # filename is whatever precedes the URL, stripped of the URL host.
            prefix = line[:url_match.start()]
            # drop a leading "https://drive.google.com" or similar if the URL
            # was on its own with a filename separated by whitespace
            prefix = re.split(r'https?://', prefix)[0] if 'http' in prefix else prefix
            filename = prefix.strip().rstrip(",").strip()
        else:
            # split on common separators
            parts = re.split(r'[,\t=]|\s{2,}', line)
            if len(parts) >= 2:
                filename = parts[0].strip()
                drive_id = parts[1].strip()
            else:
                skipped.append(line)
                continue
        if not filename or not drive_id:
            skipped.append(line)
            continue
        flp_id = name_to_id.get(filename.lower())
        if not flp_id:
            skipped.append(line)
            continue
        mapping[flp_id] = drive_id

    if not mapping:
        return jsonify({"ok": False, "error": "No lines matched a project filename. Check the format.",
                        "matched": 0, "skipped": skipped}), 400

    flp_store.set_drive_file_ids(mapping)
    return jsonify({"ok": True, "matched": len(mapping), "skipped": skipped})


@lru_cache(maxsize=512)
def _soundcloud_artwork(url):
    """Fetch artwork for a SoundCloud track via the public oEmbed endpoint."""
    if not url or "soundcloud.com" not in url:
        return None
    try:
        r = requests.get(
            "https://soundcloud.com/oembed",
            params={"url": url, "format": "json"},
            timeout=4,
        )
        if r.status_code == 200:
            return r.json().get("thumbnail_url")
    except Exception:
        pass
    return None


@app.route('/api/drive/soundcloud/artwork')
def drive_soundcloud_artwork_preview():
    """Return SoundCloud oEmbed artwork for an authenticated Drive editor."""
    user, err_resp, err_status = _login_required_api()
    if err_resp:
        return err_resp, err_status
    value, error = moderation.clean_soundcloud_url(request.args.get("url", ""))
    if error:
        return jsonify({"error": error}), 400
    artwork = _soundcloud_artwork(value)
    if not artwork:
        return jsonify({"error": "SoundCloud did not provide cover art."}), 404
    return jsonify({"artwork": artwork})


def _soundcloud_track_info(url):
    """Fetch track title, author and (best-effort) upload date from SoundCloud.

    Uses the public oEmbed endpoint for title/author (no API key required),
    then best-effort scrapes the track page for the upload date. Returns a dict
    {title, author, created_at} or None if the track can't be resolved.
    """
    if not url or "soundcloud.com" not in url:
        return None
    sess = requests.Session()
    sess.headers.update({"User-Agent": _DRIVE_UA})
    info = {"title": "", "author": "", "created_at": None}
    try:
        r = sess.get("https://soundcloud.com/oembed",
                     params={"url": url, "format": "json"}, timeout=8)
        if r.status_code == 200:
            j = r.json()
            info["title"] = (j.get("title") or "").strip()
            info["author"] = (j.get("author_name") or "").strip()
    except Exception:
        return None
    if not info["title"]:
        return None
    # Best-effort upload date: SoundCloud embeds track JSON in the page.
    try:
        p = sess.get(url, timeout=8)
        if p.status_code == 200:
            m = re.search(r'"created_at"\s*:\s*"([^"]+)"', p.text)
            if m:
                raw = m.group(1)
                try:
                    info["created_at"] = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    try:
                        info["created_at"] = datetime.strptime(raw[:10], "%Y-%m-%d")
                    except ValueError:
                        info["created_at"] = None
    except Exception:
        pass
    return info



def _soundcloud_author(url):
    """Return the SoundCloud author/display name for a profile or track URL
    via the public oEmbed endpoint. Returns "" if it can't be resolved."""
    if not url or "soundcloud.com" not in url:
        return ""
    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": _DRIVE_UA})
        r = sess.get("https://soundcloud.com/oembed",
                     params={"url": url, "format": "json"}, timeout=8)
        if r.status_code == 200:
            return (r.json().get("author_name") or "").strip()
    except Exception:
        pass
    return ""


def _name_matches(track_title, flp):
    """Check whether a SoundCloud track title matches the FLP's name/filename.

    Compares against the FLP display name and filename using normalized token
    overlap. Returns True if the track title clearly refers to the same track.
    """
    if not track_title:
        return False
    def _norm(s):
        s = (s or "").lower()
        s = re.sub(r"[^a-z0-9\s]", " ", s)
        return re.sub(r"\s+", " ", s).strip()
    t = _norm(track_title)
    if not t:
        return False
    candidates = [flp.get("display_name") or "", flp.get("name") or "", flp.get("filename") or ""]
    for c in candidates:
        c = _norm(c)
        if not c:
            continue
        if c in t or t in c:
            return True
        toks = [w for w in t.split() if len(w) > 2]
        if not toks:
            return False
        hit = sum(1 for w in toks if w in c.split())
        if hit / len(toks) >= 0.6:
            return True
    return False


# Cutoff for SoundCloud auto-confirm: tracks uploaded before this date are
# considered "period-correct" and eligible for auto-approval. Override with
# SOUNDCLOUD_AUTOCONFIRM_CUTOFF (YYYY-MM-DD). Empty/unset = no date check.
SC_AUTOCONFIRM_CUTOFF = os.environ.get("SOUNDCLOUD_AUTOCONFIRM_CUTOFF", "").strip()


def _soundcloud_autoconfirm(flp, url):
    """Attempt to auto-confirm a SoundCloud request.

    Returns (auto_confirmed, reason, info). Auto-confirms when the track
    resolves, its title matches the FLP, and (if a cutoff is set) the upload
    date is before the cutoff. If the date can't be determined the date check
    is skipped (name match alone is enough) unless the cutoff is explicitly set.
    """
    info = _soundcloud_track_info(url)
    if not info:
        return False, "Couldn't load the SoundCloud track.", None
    if not _name_matches(info.get("title"), flp):
        return False, "Track title doesn't match the project name.", info
    if SC_AUTOCONFIRM_CUTOFF:
        created = info.get("created_at")
        if created is None:
            return False, "Couldn't verify the upload date.", info
        try:
            cutoff = datetime.strptime(SC_AUTOCONFIRM_CUTOFF, "%Y-%m-%d").date()
            created_d = created.date() if isinstance(created, datetime) else None
            if created_d and created_d > cutoff:
                return False, "Track is too recent for auto-confirm.", info
        except ValueError:
            pass
    return True, "SoundCloud match auto-confirmed.", info



if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    # threaded=True is critical: the Flask dev server is single-threaded by
    # default, so one slow request (YouTube scrape, image processing, Discord
    # API, DB connect) would block every other page load and cause timeouts/503s.
    threading.Thread(target=server_pinger, daemon=True).start()

    # Prime the read cache right after startup so the first page loads after a
    # deploy don't pay the DB round-trip cost. Runs in a background thread so
    # it never blocks the server from accepting requests.
    def _warm_cache():
        try:
            flp_store.get_overrides()
            flp_store.get_drive_file_ids()
            logger.info("Drive store: read cache warmed at startup")
        except Exception as e:
            logger.warning(f"Drive store: cache warm at startup failed ({e})")

    # Make the storage mode obvious in the deploy logs: durable Postgres vs
    # ephemeral JSON (which wipes all data on every redeploy).
    if flp_store._pg_available:
        logger.info("Drive store: STORAGE MODE = Postgres (durable)")
    else:
        logger.error("Drive store: STORAGE MODE = EPHEMERAL JSON — all data will be wiped on redeploy!")

    threading.Thread(target=_warm_cache, daemon=True).start()

    # Auto-sync vocals from Google Drive into durable storage. Runs in a
    # background thread so it never blocks the server; skips FLPs that already
    # have vocals (one-time per FLP since the data is durable). Gated by
    # SYNC_VOCALS_FROM_DRIVE=1 and only when Postgres is available. Bulk
    # downloads stay off during ordinary restarts and deploys.
    if flp_store._pg_available and os.environ.get("SYNC_VOCALS_FROM_DRIVE", "0") == "1":
        def _sync_vocals():
            try:
                _sync_vocals_from_drive()
            except Exception as e:
                logger.warning(f"Drive vocals sync crashed: {e}")
        threading.Thread(target=_sync_vocals, daemon=True).start()

    # Optional metadata-only recovery. Disable after reviewing the results.
    if flp_store._pg_available and os.environ.get("RECOVER_VOCAL_NAMES", "0") == "1":
        threading.Thread(target=_recover_vocal_names, daemon=True).start()

    # On Render, the previous instance can still be holding the assigned port
    # when the new one starts (deploy race). Werkzeug swallows the bind error,
    # prints "Address already in use" and sys.exit()s the process, which shows
    # up as "Application exited early" — leaving the old buggy build serving.
    # Wait for the port to actually free up before binding, with a backstop
    # around app.run() in case the race window is still open at bind time.
    def _port_free(p):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
            return _s.connect_ex(("127.0.0.1", p)) != 0  # 0 = in use

    for _attempt in range(10):
        if _port_free(port):
            break
        logger.warning(f"Startup: port {port} still busy; waiting 3s for it to free...")
        time.sleep(3)

    for _attempt in range(8):
        try:
            app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
            break
        except (OSError, SystemExit) as _e:
            if _attempt == 7:
                logger.error(f"Startup: could not bind port {port} after retries: {_e}")
                raise
            logger.warning(f"Startup: bind failed on port {port} ({_e}); retrying in 3s...")
            time.sleep(3)
