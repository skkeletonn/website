"""Content moderation for Wifiskeleton Drive accounts and suggestions.

Everything user-written (usernames, display names, bios, suggestion values and
notes) goes through here before it is stored or sent anywhere.

Three jobs:
  1. Block the hard-r slur (plus anything in BLOCKED_TERMS), including
     leetspeak, accents, zero-width characters and spaced-out versions.
  2. Block malicious / shortened / IP-grabber links and anything that is not on
     the allowlist of sites we actually expect.
  3. Block impersonation of protected names (Wifiskeleton, the SoundCloud skel
     archive accounts, staff-style names) including look-alike spellings.

Environment variables (all optional, comma separated):
  BLOCKED_TERMS       extra words to block (whole-word match)
  PROTECTED_NAMES     extra names nobody but the owner may use (brand-style:
                      also blocks look-alikes and names that contain them)
  EXTRA_ALLOWED_HOSTS extra hostnames links may point to
  OWNER_USERNAME      the one account that may use protected names
"""

import io
import os
import re
import json
import unicodedata
from urllib.parse import urlparse

try:
    import requests
except ImportError:  # requests is always present in this app, but stay safe
    requests = None

# --------------------------------------------------------------------------
# Text normalisation
# --------------------------------------------------------------------------

_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿­]")

_LEET = str.maketrans({
    "0": "o", "1": "i", "!": "i", "|": "i", "¡": "i",
    "3": "e", "4": "a", "@": "a", "5": "s", "$": "s",
    "7": "t", "+": "t", "6": "g", "9": "g", "8": "b",
})


def _fold(text):
    """Lowercase, strip accents / invisible chars, undo common leetspeak."""
    text = _INVISIBLE.sub("", text or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower().translate(_LEET)


def _csv_env(name):
    return [x.strip().lower() for x in os.environ.get(name, "").split(",") if x.strip()]


# --------------------------------------------------------------------------
# Slurs
# --------------------------------------------------------------------------

# The hard-r slur, written as a pattern so the word itself is never spelled out.
# Needs two g/q's, so the country name and normal words are not touched.
# SEP lets people sneak separators between letters ("n.i.g.g.e.r").
_SEP = r"[\W_]*"
_HARD_R = (
    r"n+" + _SEP + r"i+" + _SEP + r"(?:[gq]+" + _SEP + r"){2,}" + r"e+" + _SEP + r"r+"
)
_HARD_R_LOOSE = re.compile(_HARD_R)                       # anywhere (usernames)
_HARD_R_WORD = re.compile(r"(?<![a-z])" + _HARD_R)         # not inside a longer word


def _extra_terms_regex():
    terms = _csv_env("BLOCKED_TERMS")
    if not terms:
        return None
    return re.compile(r"(?<![a-z])(?:" + "|".join(re.escape(_fold(t)) for t in terms) + r")(?![a-z])")


def has_slur(text, strict=False):
    """True if the text contains a blocked term.

    strict=True (usernames, display names): matches anywhere in the string, so
    "xxsomethingxx" style names cannot hide it. Free text uses word boundaries
    so innocent words that merely contain it are not flagged.
    """
    folded = _fold(text)
    if (_HARD_R_LOOSE if strict else _HARD_R_WORD).search(folded):
        return True
    extra = _extra_terms_regex()
    if extra and extra.search(folded):
        return True
    # Block adult/porn site references even when obfuscated with spaces,
    # dots, dashes or leetspeak ("porn hub . com" -> "pornhubcom").
    stripped = re.sub(r"[^a-z0-9]", "", folded)
    for term in _ADULT_TERMS:
        if term in stripped:
            return True
    return False


# --------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------

DEFAULT_ALLOWED_HOSTS = {
    "soundcloud.com", "on.soundcloud.com", "m.soundcloud.com", "i1.sndcdn.com",
    "imgur.com", "i.imgur.com",
    "cdn.discordapp.com", "media.discordapp.net",
    "i.ibb.co", "i.postimg.cc",
    "youtube.com", "youtu.be", "music.youtube.com",
    "open.spotify.com", "genius.com",
    "twitter.com", "x.com", "instagram.com", "tiktok.com",
    "github.com", "twitch.tv",
}

SOUNDCLOUD_HOSTS = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}

# Shorteners, IP loggers and other things we never want in a profile.
BLOCKED_HOSTS = {
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "is.gd", "cutt.ly", "rb.gy", "ow.ly",
    "shorturl.at", "tiny.cc", "buff.ly", "rebrand.ly", "bl.ink", "lnkd.in", "s.id",
    "grabify.link", "iplogger.org", "iplogger.com", "iplogger.ru", "2no.co", "yip.su",
    "leakix.net", "ipgrabber.ru", "blasze.tk", "stopify.co", "freegiftcards.co",
    "discord.gift", "discordapp.gift", "discord-nitro.com", "dlscord.com",
    "linkvertise.com", "adf.ly", "ouo.io",
}

_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")

# Adult / porn site identifiers. Checked after stripping all separators, so
# "porn hub . com", "p0rn-huB", "p.o.r.n hub" etc. all collapse to a match.
_ADULT_TERMS = (
    "porn", "porno", "porne", "pornhub", "xvideos", "xnxx", "xhamster",
    "youporn", "tube8", "beeg", "tnaflix", "hqporner", "eporner", "gotporn",
    "cumlouder", "perfectgirls", "extremetube", "manyvids", "onlyfans",
    "chaturbate", "bongacams", "livejasmin", "camshow", "fapdu",
)

# Things that look like a link: scheme URLs, www., or bare domains with a real TLD.
_TLDS = (
    "com|net|org|io|gg|ly|co|me|xyz|info|biz|app|dev|site|online|top|club|link|click|live|"
    "tk|ml|ga|cf|gq|ru|cn|su|to|cc|ws|vip|shop|store|icu|fun|pro|zip|mov|gift|tv|fm"
)
_URL_RE = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.-]{1,15}://[^\s<>\"']+)"          # scheme://anything
    r"|(?:\b(?:javascript|data|vbscript|file):[^\s]+)"          # script-ish schemes
    r"|(?:\bwww\.[^\s<>\"']+)"                                   # www.thing
    r"|(?:\b(?:[a-z0-9-]+\.)+(?:" + _TLDS + r")\b(?:/[^\s<>\"']*)?)"  # bare domain
)
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _host_allowed(host, allowed):
    return any(host == a or host.endswith("." + a) for a in allowed)


def _allowed_hosts():
    return DEFAULT_ALLOWED_HOSTS | set(_csv_env("EXTRA_ALLOWED_HOSTS"))


def _parse_host(candidate):
    c = candidate.strip().rstrip(".,;:!?)]}'\"")
    if "://" not in c:
        if re.match(r"(?i)^(javascript|data|vbscript|file):", c):
            return None, c
        c = "http://" + c
    try:
        p = urlparse(c)
        return (p.hostname or "").lower().rstrip("."), c
    except ValueError:
        return None, c


def check_links(text, allow_links=True):
    """Return (ok, reason). Rejects dangerous links; allowlists the rest."""
    for m in _URL_RE.finditer(_INVISIBLE.sub("", text or "")):
        if not allow_links:
            return False, "Links aren't allowed here."
        host, raw = _parse_host(m.group(0))
        if not host:
            return False, "That link isn't allowed."
        if _IPV4.match(host) or host.startswith("[") or ":" in host:
            return False, "Links to raw IP addresses aren't allowed."
        if "xn--" in host:
            return False, "That link isn't allowed."
        if _host_allowed(host, BLOCKED_HOSTS):
            return False, "Shortened or tracking links aren't allowed."
        if not _host_allowed(host, _allowed_hosts()):
            return False, "Links to that site aren't allowed."
        if "@" in urlparse(raw).netloc:
            return False, "That link isn't allowed."
    return True, None


def clean_soundcloud_url(value):
    """Validate a SoundCloud track URL. Returns (cleaned_url, error)."""
    try:
        p = urlparse((value or "").strip())
    except ValueError:
        return None, "That isn't a valid SoundCloud link."
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or host not in SOUNDCLOUD_HOSTS or p.username or p.port:
        return None, "Use a soundcloud.com track link."
    segs = [s for s in p.path.split("/") if s]
    if host != "on.soundcloud.com" and len(segs) < 2:
        return None, "Use the link to the track itself (soundcloud.com/artist/track)."
    if host == "on.soundcloud.com" and not segs:
        return None, "Use a soundcloud.com track link."
    # Drop tracking params and fragments.
    return f"https://{host}{p.path}", None


def clean_image_url(value):
    """Validate a cover image URL. Returns (cleaned_url, error)."""
    try:
        p = urlparse((value or "").strip())
    except ValueError:
        return None, "That isn't a valid image link."
    host = (p.hostname or "").lower()
    if p.scheme != "https" or p.username or p.port:
        return None, "Use a direct https image link."
    if _IPV4.match(host) or _host_allowed(host, BLOCKED_HOSTS) or not _host_allowed(host, _allowed_hosts()):
        return None, "Covers have to be hosted on imgur, Discord, SoundCloud or similar."
    if not p.path.lower().endswith(_IMAGE_EXT):
        return None, "Use a direct image link ending in .png, .jpg, .webp or .gif."
    return value.strip(), None


# --------------------------------------------------------------------------
# Impersonation
# --------------------------------------------------------------------------

# brand: blocks look-alikes and anything containing it.  exact: only the name itself.
_DEFAULT_BRAND = ["wifiskeleton", "wifiskel", "vadrifts", "skelarchive", "skeletonarchive"]
# "skkeletonn" is exact-only: after look-alike folding it equals the everyday word
# "skeleton", and we don't want to block "skeletonfan99". (Exact still stops
# "skeleton", "sk3leton", "skkeletonnn" and friends.)
_DEFAULT_EXACT = ["skkeletonn", "admin", "administrator", "moderator", "mod", "staff",
                  "owner", "support", "system", "official", "root"]

_CONFUSABLE = str.maketrans({"l": "i", "1": "i", "!": "i", "|": "i", "0": "o", "3": "e",
                             "4": "a", "@": "a", "5": "s", "$": "s", "7": "t", "+": "t",
                             "6": "g", "9": "g", "8": "b", "q": "g", "y": "i"})


def _canon(name):
    """Collapse look-alikes so 'W1fi_Skel3ton' and 'wifiskeleton' compare equal."""
    s = _INVISIBLE.sub("", name or "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("rn", "m").replace("vv", "w")
    s = s.translate(_CONFUSABLE)
    s = re.sub(r"[^a-z0-9]", "", s)
    return re.sub(r"(.)\1+", r"\1", s)


def _edit_distance_le1(a, b):
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = diff = 0
    while i < len(short) and j < len(long_):
        if short[i] != long_[j]:
            diff += 1
            if diff > 1:
                return False
            j += 1
        else:
            i += 1
            j += 1
    return True


def is_impersonation(name, owner_name=None):
    """True if `name` is, contains, or closely imitates a protected name."""
    if owner_name and (name or "").strip().lower() == owner_name.strip().lower():
        return False
    c = _canon(name)
    if not c:
        return False
    brands = {_canon(b) for b in _DEFAULT_BRAND + _csv_env("PROTECTED_NAMES")}
    for b in brands:
        if not b:
            continue
        if b in c:
            return True
        if len(b) >= 7 and any(_edit_distance_le1(c[i:i + len(b)], b)
                               for i in range(max(1, len(c) - len(b) + 2))):
            return True
    return c in {_canon(e) for e in _DEFAULT_EXACT}


# --------------------------------------------------------------------------
# Public checks. Each returns (ok, error_message_or_None).
# --------------------------------------------------------------------------

def check_username(name, owner_name=None):
    owner_name = owner_name or os.environ.get("OWNER_USERNAME")
    if has_slur(name, strict=True):
        return False, "That username isn't allowed."
    if is_impersonation(name, owner_name):
        return False, "That name is reserved. Pick something that's yours."
    return True, None


def check_display_name(text, owner_name=None):
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return False, "Display name can't be empty."
    if len(text) > 32:
        return False, "Display names are 32 characters max."
    if any(unicodedata.category(c).startswith("C") for c in text):
        return False, "Display name has characters that aren't allowed."
    if has_slur(text, strict=True):
        return False, "That display name isn't allowed."
    ok, why = check_links(text, allow_links=False)
    if not ok:
        return False, why
    if is_impersonation(text, owner_name or os.environ.get("OWNER_USERNAME")):
        return False, "That name is reserved. Pick something that's yours."
    return True, None


def check_bio(text):
    text = (text or "").strip()
    if len(text) > 200:
        return False, "Bios are 200 characters max."
    if has_slur(text):
        return False, "That bio isn't allowed."
    ok, why = check_links(text, allow_links=True)
    if not ok:
        return False, why
    return check_openai_moderation(text)


def check_free_text(text, label="That", light=False):
    """Notes / names typed into a suggestion, and comments.

    light=True skips the hosted OpenAI moderation pass and relies only on the
    built-in slur + link filters. Use this for short free-text fields like
    FLP name suggestions, where the hosted "harassment" heuristic wrongly
    flags legitimate titles — the hard-r slur filter already covers real
    hate speech.
    """
    if has_slur(text):
        return False, f"{label} contains language that isn't allowed."
    ok, why = check_links(text, allow_links=False)
    if not ok:
        return False, why
    if light:
        return True, None
    return check_openai_moderation(text)


def check_request_value(kind, value, flp_id=None):
    """Validate a suggestion's main value. Returns (cleaned_value, error)."""
    value = (value or "").strip()
    if kind == "soundcloud":
        return clean_soundcloud_url(value)
    if kind == "soundcloud_links":
        urls = [line.strip() for line in value.splitlines() if line.strip()]
        if not urls or len(urls) > 10:
            return None, "Add between 1 and 10 SoundCloud links, one per line."
        clean = []
        for url in urls:
            item, error = clean_soundcloud_url(url)
            if error:
                return None, error
            if item not in clean:
                clean.append(item)
        return "\n".join(clean), None
    if kind == "soundcloud_tracks":
        try:
            tracks = json.loads(value)
        except (ValueError, TypeError):
            return None, "Track details must be valid JSON."
        if not isinstance(tracks, list) or len(tracks) > 20:
            return None, "Provide up to 20 track entries."
        cleaned = []
        for track in tracks:
            if not isinstance(track, dict):
                return None, "Each track needs title, url, cover, and aliases fields."
            title = re.sub(r"\s+", " ", str(track.get("title") or "")).strip()
            if not title or len(title) > 200:
                return None, "Every track needs a title (200 characters max)."
            ok, why = check_free_text(title, "That track title", light=True)
            if not ok:
                return None, why
            url, why = clean_soundcloud_url(str(track.get("url") or ""))
            if why:
                return None, why
            cover = str(track.get("cover") or "").strip()
            if cover:
                cover, why = clean_image_url(cover)
                if why:
                    return None, why
            aliases = track.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [line.strip() for line in aliases.splitlines() if line.strip()]
            if not isinstance(aliases, list) or len(aliases) > 20:
                return None, "Each track can have up to 20 alternate names."
            safe_aliases = []
            for alias in aliases:
                alias = re.sub(r"\s+", " ", str(alias)).strip()
                if not alias or len(alias) > 100:
                    return None, "Alternate names must be 100 characters or fewer."
                ok, why = check_free_text(alias, "That alternate name", light=True)
                if not ok:
                    return None, why
                if alias.casefold() not in {a.casefold() for a in safe_aliases}:
                    safe_aliases.append(alias)
            kind = str(track.get("kind") or "track").casefold()
            if kind not in ("track", "instrumental"):
                return None, "Version type must be track or instrumental."
            instrumental_url = str(track.get("instrumental_url") or "").strip()
            if instrumental_url:
                instrumental_url, why = clean_soundcloud_url(instrumental_url)
                if why:
                    return None, why
            instrumental_filename = re.sub(r"[\\\\/:*?\"<>|]+", "_", str(track.get("instrumental_filename") or "").strip())[:300]
            cleaned.append({"title": title, "url": url, "cover": cover,
                            "aliases": safe_aliases, "kind": kind,
                            "instrumental_url": instrumental_url,
                            "instrumental_filename": instrumental_filename})
        return json.dumps(cleaned, ensure_ascii=False), None
    if kind == "alt_titles":
        titles = [re.sub(r"\s+", " ", line).strip() for line in value.splitlines() if line.strip()]
        if len(titles) > 20 or any(len(title) > 100 for title in titles):
            return None, "Add up to 20 alternate titles, each 100 characters or fewer."
        clean = []
        for title in titles:
            ok, why = check_free_text(title, "That alternate title", light=True)
            if not ok:
                return None, why
            if title.casefold() not in {x.casefold() for x in clean}:
                clean.append(title)
        return "\n".join(clean), None
    if kind == "cover":
        return clean_image_url(value)
    if kind in ("instrumental", "vocals"):
        slot = kind
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "", str(flp_id or ""))
        internal = re.fullmatch(
            r"/drive/media/" + slot + r"/([A-Za-z0-9_.-]+)/[a-f0-9]{32}\.(?:mp3|wav|ogg|m4a|flac)", value
        )
        if internal and safe_id and internal.group(1) == safe_id:
            return value, None
        return clean_soundcloud_url(value)
    if kind in ("about", "lyrics"):
        # Longer free-text fields: full check (slur + links + hosted moderation).
        ok, why = check_free_text(value, f"That {kind}")
        if not ok:
            return None, why
        return value, None
    # name: plain text only — skip hosted moderation so legitimate titles
    # aren't flagged as harassment; the slur filter still blocks real hate.
    ok, why = check_free_text(value, "That name", light=True)
    if not ok:
        return None, why
    return value, None


# --------------------------------------------------------------------------
# Profiles: linked accounts and look-alike display names
# --------------------------------------------------------------------------

# platform -> (label, hostnames that count as that platform)
PROFILE_PLATFORMS = {
    "soundcloud": ("SoundCloud", {"soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"}),
    "youtube":    ("YouTube",    {"youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}),
    "spotify":    ("Spotify",    {"open.spotify.com"}),
    "twitter":    ("X",          {"twitter.com", "x.com", "mobile.twitter.com"}),
    "instagram":  ("Instagram",  {"instagram.com"}),
    "tiktok":     ("TikTok",     {"tiktok.com", "vm.tiktok.com"}),
    "twitch":     ("Twitch",     {"twitch.tv", "m.twitch.tv"}),
    "github":     ("GitHub",     {"github.com"}),
}


def names_clash(a, b):
    """True if two names are the same once look-alikes are collapsed."""
    ca, cb = _canon(a), _canon(b)
    return bool(ca) and ca == cb


def check_profile_link(platform, value, is_owner=False):
    """Validate one linked account. Returns (cleaned_url, error).

    The link has to be on that platform's own domain, and the account name in it
    can't be a slur or imitate a protected name (so nobody can link themselves to
    a fake Wifiskeleton / skel archive SoundCloud). The owner is exempt from the
    impersonation check because the real accounts are theirs.
    """
    if platform not in PROFILE_PLATFORMS:
        return None, "Unknown account type."
    label, hosts = PROFILE_PLATFORMS[platform]
    value = (value or "").strip()
    if not value:
        return "", None
    if len(value) > 200:
        return None, f"That {label} link is too long."
    try:
        p = urlparse(value if "://" in value else "https://" + value)
    except ValueError:
        return None, f"That isn't a valid {label} link."
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if p.scheme not in ("http", "https") or p.username or p.port or host not in hosts:
        return None, f"Use a link to your {label} profile."
    segs = [x for x in p.path.split("/") if x]
    if not segs:
        return None, f"Use a link to your {label} profile, not the {label} homepage."
    handle = segs[0].lstrip("@")
    if platform in ("youtube",) and segs[0] in ("channel", "c", "user") and len(segs) > 1:
        handle = segs[1]
    if platform == "spotify" and segs[0] in ("user", "artist") and len(segs) > 1:
        handle = segs[1]
    if has_slur(handle, strict=True) or has_slur(p.path, strict=True):
        return None, "That link isn't allowed."
    if not is_owner and is_impersonation(handle):
        return None, "That account name is reserved."
    path = "/" + "/".join(segs)
    return f"https://{host}{path}", None


def check_links_dict(links, is_owner=False):
    """Validate {platform: url}. Returns (clean_dict, error)."""
    clean = {}
    for platform, value in (links or {}).items():
        url, why = check_profile_link(platform, value, is_owner)
        if why:
            return None, why
        if url:
            clean[platform] = url
    return clean, None



# ==========================================================================
# API-based moderation (optional - activates when env keys are set)
# ==========================================================================
# All checks here fail OPEN: if a key is missing or the API errors out, we
# fall back to the built-in heuristics above rather than blocking the user.
# This keeps the site working with zero external accounts and just gets
# stricter once you add keys.

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
# Sightengine's current image-check API requires the API user + secret pair.
SIGHTENGINE_API_USER = os.environ.get("SIGHTENGINE_API_USER", "").strip()
SIGHTENGINE_API_SECRET = os.environ.get("SIGHTENGINE_API_SECRET", "").strip()
NSFWJS_API_KEY = os.environ.get("NSFWJS_API_KEY", "").strip()
# Self-hosted NSFWJS (e.g. docker run -p 3333:3333 andresribeiroo/nsfwjs) needs
# no API key - point this at http://127.0.0.1:3333 (or the container host).
# Leave unset to use the hosted api.nsfwjs.com endpoint (API key required).
NSFWJS_BASE_URL = os.environ.get("NSFWJS_BASE_URL", "").strip().rstrip("/")

# OpenAI Moderation is free and flags hate / violence / sexual / self-harm etc.
_OPENAI_CATEGES = {
    "hate": "hate", "violence": "violence", "sexual": "sexual",
    "self-harm": "self-harm", "harassment": "harassment",
}


def check_openai_moderation(text):
    """Return (ok, reason). Uses OpenAI Moderation when OPENAI_API_KEY is set.

    Fails open (ok=True) if the key is absent or the API errors, so the
    built-in text filters still run.
    """
    if not OPENAI_API_KEY or requests is None or not (text or "").strip():
        return True, None
    try:
        r = requests.post(
            "https://api.openai.com/v1/moderations",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json={"input": (text or "")[:4000]},
            timeout=10,
        )
        if r.status_code != 200:
            return True, None
        result = r.json().get("results", [{}])[0]
        if not result.get("flagged"):
            return True, None
        cats = [label for key, label in _OPENAI_CATEGES.items()
                if result.get("categories", {}).get(key)]
        return False, "That content was flagged (" + ", ".join(cats) + ")."
    except requests.RequestException:
        return True, None
    except (ValueError, TypeError, KeyError, IndexError):
        # r.json() can raise JSONDecodeError (a ValueError) if OpenAI returns
        # a non-JSON body. Moderation must never crash the request - fail open.
        return True, None


def _sightengine(raw):
    """Run current Sightengine nudity and gore models on an uploaded image."""
    if requests is None or not (SIGHTENGINE_API_USER and SIGHTENGINE_API_SECRET):
        return None, None
    try:
        r = requests.post(
            "https://api.sightengine.com/1.0/check.json",
            files={"media": ("avatar.jpg", raw, "image/jpeg")},
            data={"models": "nudity-2.1,gore-2.0",
                  "api_user": SIGHTENGINE_API_USER,
                  "api_secret": SIGHTENGINE_API_SECRET},
            timeout=15,
        )
        if r.status_code != 200:
            return None, None
        result = r.json()
        if (result.get("status") != "success" or
                not isinstance(result.get("nudity"), dict) or
                not isinstance(result.get("gore"), dict)):
            return None, None
        return result, None
    except (requests.RequestException, ValueError, TypeError):
        return None, None


def _nsfwjs(raw):
    """POST an image to NSFWJS. Returns (nsfw_score, None) or (None, None).

    Uses the hosted api.nsfwjs.com endpoint (needs NSFWJS_API_KEY), or a
    self-hosted container (NSFWJS_BASE_URL, no key needed) - e.g.
    `docker run -p 3333:3333 andresribeiroo/nsfwjs` then set
    NSFWJS_BASE_URL=http://127.0.0.1:3333. Fails open on any error.
    """
    if requests is None:
        return None, None
    self_hosted = bool(NSFWJS_BASE_URL)
    if not self_hosted and not NSFWJS_API_KEY:
        return None, None
    try:
        headers = {} if self_hosted else {"X-NSFWJS-API-KEY": NSFWJS_API_KEY}
        r = requests.post(
            f"{NSFWJS_BASE_URL}/classify" if self_hosted else "https://api.nsfwjs.com/v2/classify",
            files={"image": ("img.jpg", raw, "image/jpeg")},
            headers=headers,
            timeout=15,
        )
        if r.status_code != 200:
            return None, None
        return r.json().get("nsfw"), None
    except requests.RequestException:
        return None, None


def check_avatar_moderation(raw):
    """Return (held_for_review, reason); only clear images with complete scans."""
    # NSFWJS is an optional extra porn detector. A high score immediately holds
    # the image; a low score does not clear it because NSFWJS does not check gore.
    nsfw_score, _ = _nsfwjs(raw)
    if nsfw_score is not None:
        try:
            nsfw_score = float(nsfw_score)
        except (TypeError, ValueError):
            nsfw_score = None
        if nsfw_score is not None and nsfw_score >= 0.7:
            return True, "flagged as NSFW by NSFWJS (auto-hidden for review)"

    # Sightengine's current endpoint returns calibrated probabilities for both
    # models. Missing config, API errors, or incomplete results are inconclusive.
    result, _ = _sightengine(raw)
    if result is None:
        return True, "Automated image checks unavailable; held for owner review."
    nudity = result["nudity"]
    gore = result["gore"]
    try:
        explicit = max(float(nudity[k]) for k in ("sexual_activity", "sexual_display", "erotica"))
        gore_score = float(gore["prob"])
    except (KeyError, TypeError, ValueError):
        return True, "Automated image checks returned incomplete results; held for owner review."
    if explicit >= 0.65:
        return True, "flagged as explicit by image moderation (auto-hidden for review)"
    if gore_score >= 0.5:
        return True, "flagged as gore by image moderation (auto-hidden for review)"
    return False, ""
