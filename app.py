"""
Flask application for an admin‑only CatchMail dashboard (mobile friendly).

This variant generates a single random email address from the
configured domain list each time the home page is loaded.  The
interface is designed to work well on both desktop and mobile: the
email inbox occupies the full width of the page, and on narrow
screens the message list stacks vertically above the message content
for better readability.  The inbox polls the CatchMail API every few
seconds, updating automatically without manual refresh.  Clicking a
message reveals its contents and any OTP detected in the body.  No
login is required — simply load the page and an email is generated.
"""

import html
from html.parser import HTMLParser
import json
import os
import random
import re
import time
from urllib.parse import urlparse
from flask import Flask, jsonify, render_template_string, request
import requests

# Configuration -----------------------------------------------------------------
API_MAILBOX = "https://api.catchmail.io/api/v1/mailbox"
API_MESSAGE = "https://api.catchmail.io/api/v1/message/{}"

DOMAINS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "domains.json")

# Vietnamese style name components (without diacritics)
HO = [
    "nguyen", "tran", "le", "pham", "hoang", "huynh", "phan",
    "vu", "vo", "dang", "bui", "do", "ho", "ngo", "duong", "ly",
]
TEN_DEM = [
    "van", "minh", "quang", "duc", "gia", "thanh", "tuan",
    "bao", "anh", "nhat", "hoai", "trung", "ngoc", "huu",
]
TEN = [
    "anh", "hieu", "huy", "long", "nam", "phuc", "khang",
    "dat", "son", "duy", "tuan", "phong", "linh", "trang",
    "vy", "ngan", "thao", "han", "nhi", "my",
]


def load_domains():
    """Read domains from the JSON file.  Returns a list of unique domain names."""
    try:
        with open(DOMAINS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        domains = [d.strip().lower() for d in data if d and isinstance(d, str)]
        return list(dict.fromkeys(domains))  # remove duplicates preserving order
    except Exception:
        return []


def random_email(domain: str) -> str:
    """Generate a random Vietnamese-style username at the given domain."""
    ho = random.choice(HO)
    dem = random.choice(TEN_DEM)
    ten = random.choice(TEN)
    suffix = random.randint(1000, 9999)
    return f"{ho}{dem}{ten}{suffix}@{domain}"


def parse_otp(text: str):
    """Extract an OTP (prefer 6 digits, else 4-8) from a text body."""
    if not text:
        return None
    m6 = re.search(r"\b\d{6}\b", text)
    if m6:
        return m6.group(0)
    m = re.search(r"\b\d{4,8}\b", text)
    return m.group(0) if m else None


VOID_HTML_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
DROP_CONTENT_TAGS = {"script", "iframe", "frame", "frameset", "object", "applet"}
DROP_VOID_TAGS = {"base", "embed"}

ACTION_TEXT_KEYWORDS = (
    "sign in", "log in", "login", "verify", "confirm", "activate",
    "continue", "accept", "approve", "authorize", "authenticate",
    "reset", "recover", "magic link", "get code", "complete",
    "validate", "claim", "open ", "click here",
    "xác minh", "xác nhận", "đăng nhập", "kích hoạt", "tiếp tục",
)
STRONG_AUTH_TEXT_KEYWORDS = (
    "sign in", "log in", "login", "verify", "confirm", "activate",
    "reset", "magic link", "xác minh", "xác nhận", "đăng nhập", "kích hoạt",
)
ACTION_URL_KEYWORDS = (
    "magic-link", "magic_link", "magiclink", "verify", "confirm",
    "signin", "sign-in", "login", "log-in", "auth", "activate",
    "token", "oauth", "callback", "validate", "reset", "code",
    "invite", "action", "sso",
)
NOISE_TEXT_KEYWORDS = (
    "unsubscribe", "privacy", "terms", "cookie", "help", "support",
    "contact", "opt out", "opt-out", "manage preferences", "email preferences",
    "view in browser", "view online", "twitter", "linkedin", "youtube",
    "instagram", "facebook", "tiktok", "status", "blog", "about us", "careers",
)
SOCIAL_HOSTS = (
    "twitter.com", "x.com", "linkedin.com", "youtube.com",
    "instagram.com", "facebook.com", "tiktok.com",
)
NOISE_URL_KEYWORDS = ("unsubscribe", "privacy", "terms", "optout", "opt-out", "preferences")


def is_safe_url(url, allow_mailto=False, allow_data_image=False):
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if not u or any(ord(c) < 32 or ord(c) == 127 for c in u):
        return False
    if allow_data_image and re.match(
        r"^data:image/(?:png|jpe?g|gif|webp|bmp|ico);base64,[a-z0-9+/=\s]+$", u, re.I
    ):
        return True
    try:
        parsed = urlparse(u)
    except Exception:
        return False
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        return bool(parsed.netloc)
    if allow_mailto and scheme == "mailto":
        return bool(parsed.path)
    return False


def html_to_text(raw_html):
    if not raw_html:
        return ""
    text = re.sub(r"<!--.*?-->", " ", raw_html, flags=re.S)
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|div|tr|li|h[1-6]|table|section|blockquote)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def get_body_parts(msg):
    body = msg.get("body", "")
    if isinstance(body, dict):
        body_text = body.get("text") or ""
        body_html = body.get("html") or ""
        if body_html and not body_text:
            body_text = html_to_text(body_html)
        if not body_text and not body_html:
            body_text = str(body)
        return str(body_text), str(body_html)
    raw = "" if body is None else str(body)
    if re.search(r"<(?:!doctype|html|body|div|table|p|a|br)\b", raw, re.I):
        return html_to_text(raw), raw
    return raw, ""


class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._stack = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if t == "a" and self._current is None:
            href = attr_map.get("href", "").strip()
            parent_style = ""
            parent_class = ""
            for pt, pstyle, pclass in reversed(self._stack):
                if pt in ("td", "div", "span", "p", "th"):
                    parent_style = pstyle
                    parent_class = pclass
                    break
            self._current = {
                "url": href,
                "parts": [],
                "has_img": False,
                "img_alt": "",
                "style": attr_map.get("style", ""),
                "class": attr_map.get("class", ""),
                "parent_style": parent_style,
                "parent_class": parent_class,
            }
        elif t == "img" and self._current is not None:
            self._current["has_img"] = True
            alt = attr_map.get("alt", "").strip()
            if alt and not self._current["img_alt"]:
                self._current["img_alt"] = alt
        if t not in VOID_HTML_TAGS:
            self._stack.append((t, attr_map.get("style", ""), attr_map.get("class", "")))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "a" and self._current is not None:
            label = re.sub(r"\s+", " ", "".join(self._current["parts"])).strip()
            self.links.append({
                "url": self._current["url"],
                "label": label,
                "has_img": self._current["has_img"],
                "img_alt": self._current["img_alt"],
                "style": self._current["style"],
                "class": self._current["class"],
                "parent_style": self._current["parent_style"],
                "parent_class": self._current["parent_class"],
            })
            self._current = None
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                del self._stack[idx:]
                break

    def handle_data(self, data):
        if self._current is not None:
            self._current["parts"].append(data)


def _is_noise_link(label, img_alt, has_img, url):
    label_low = label.lower()
    alt_low = img_alt.lower()
    if not label and has_img:
        return True
    has_strong_auth = any(k in label_low for k in STRONG_AUTH_TEXT_KEYWORDS)
    if not has_strong_auth:
        if any(k in label_low for k in NOISE_TEXT_KEYWORDS) or any(k in alt_low for k in NOISE_TEXT_KEYWORDS):
            return True
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        path_q = f"{parsed.path}?{parsed.query}".lower()
    except Exception:
        host, path_q = "", ""
    if any(host == sh or host.endswith("." + sh) for sh in SOCIAL_HOSTS):
        return True
    if not has_strong_auth and any(k in path_q for k in NOISE_URL_KEYWORDS):
        return True
    return False


def _score_action_link(item):
    label = item["label"]
    url = item["url"]
    if not is_safe_url(url):
        return -1
    if _is_noise_link(label, item.get("img_alt", ""), item.get("has_img", False), url):
        return -1
    label_low = label.lower()
    url_low = url.lower()
    style_blob = " ".join([
        item.get("style", ""),
        item.get("class", ""),
        item.get("parent_style", ""),
        item.get("parent_class", ""),
    ]).lower()
    score = 0
    if any(k in label_low for k in ACTION_TEXT_KEYWORDS):
        score += 10
    if any(k in url_low for k in ACTION_URL_KEYWORDS):
        score += 8
    if any(k in style_blob for k in ("padding", "background", "border-radius", "inline-block", "btn", "button")):
        score += 4
    return score


def extract_action_links(body_html, body_text):
    candidates = []
    seen_urls = {}
    if body_html:
        extractor = _LinkExtractor()
        try:
            extractor.feed(body_html)
            extractor.close()
        except Exception:
            pass
        for item in extractor.links:
            url = item["url"]
            if not is_safe_url(url):
                continue
            if url in seen_urls:
                prev = candidates[seen_urls[url]]
                if not prev["label"] and item["label"]:
                    prev["label"] = item["label"]
                continue
            seen_urls[url] = len(candidates)
            candidates.append(item)

    if body_text:
        for raw_url in re.findall(r"https?://[^\s<>\"'\)\]]+", body_text):
            url = raw_url.rstrip(".,;:!?")
            if not is_safe_url(url) or url in seen_urls:
                continue
            seen_urls[url] = len(candidates)
            candidates.append({
                "url": url,
                "label": "",
                "has_img": False,
                "img_alt": "",
                "style": "",
                "class": "",
                "parent_style": "",
                "parent_class": "",
            })

    scored = []
    for idx, item in enumerate(candidates):
        score = _score_action_link(item)
        if score > 0:
            label = item["label"] or "Mở liên kết xác minh"
            if len(label) > 60:
                label = label[:57] + "..."
            scored.append((score, -idx, {"label": label, "url": item["url"]}))

    if scored:
        scored.sort(reverse=True)
        return [x[2] for x in scored[:5]]

    if not body_html and candidates:
        fallback = []
        for item in candidates:
            if not _is_noise_link(item["label"], "", False, item["url"]):
                fallback.append({"label": item["label"] or "Mở liên kết", "url": item["url"]})
            if len(fallback) >= 3:
                break
        return fallback
    return []


class _EmailHTMLSanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out = []
        self.drop_depth = 0
        self.in_style = False
        self.has_html = False
        self.has_head = False
        self.base_injected = False

    def _emit_tag(self, tag, attrs):
        t = tag.lower()
        if t in DROP_VOID_TAGS:
            return
        if t in DROP_CONTENT_TAGS:
            self.drop_depth += 1
            return
        if self.drop_depth > 0:
            return
        if t == "meta" and any(k and k.lower() == "http-equiv" for k, _ in attrs):
            return
        if t == "form":
            t = "div"
        if t == "html":
            self.has_html = True
        elif t == "head":
            self.has_head = True
        elif t == "style":
            self.in_style = True

        cleaned_attrs = []
        for k, v in attrs:
            if not k:
                continue
            kl = k.lower()
            if kl.startswith("on") or kl == "srcdoc":
                continue
            if t == "a":
                if kl in ("target", "rel"):
                    continue
                if kl == "href":
                    if v is None:
                        continue
                    vs = v.strip()
                    if not (vs.startswith("#") or is_safe_url(vs, allow_mailto=True)):
                        continue
                    v = vs
            elif t in ("img", "source") and kl == "src":
                if v is None or not is_safe_url(v, allow_data_image=True):
                    continue
            elif kl in ("action", "formaction", "poster", "background"):
                if v is None or not is_safe_url(v):
                    continue
            cleaned_attrs.append((k, v))

        if t == "a":
            cleaned_attrs.append(("target", "_blank"))
            cleaned_attrs.append(("rel", "noopener noreferrer"))

        attr_str = ""
        for k, v in cleaned_attrs:
            if v is None:
                attr_str += f" {k}"
            else:
                attr_str += f' {k}="{html.escape(v, quote=True)}"'
        self.out.append(f"<{t}{attr_str}>")
        if t == "head" and not self.base_injected:
            self.out.append('<base target="_blank">')
            self.base_injected = True

    def handle_starttag(self, tag, attrs):
        self._emit_tag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        t = tag.lower()
        if t in DROP_CONTENT_TAGS or t in DROP_VOID_TAGS:
            return
        self._emit_tag(tag, attrs)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in DROP_CONTENT_TAGS:
            if self.drop_depth > 0:
                self.drop_depth -= 1
            return
        if self.drop_depth > 0 or t in VOID_HTML_TAGS:
            return
        if t == "form":
            t = "div"
        if t == "style":
            self.in_style = False
        self.out.append(f"</{t}>")

    def handle_data(self, data):
        if self.drop_depth > 0:
            return
        if self.in_style:
            safe_css = re.sub(r"javascript\s*:", "blocked:", data, flags=re.I)
            safe_css = re.sub(r"expression\s*\(", "blocked(", safe_css, flags=re.I)
            self.out.append(safe_css.replace("<", "&lt;"))
        else:
            self.out.append(data.replace("<", "&lt;").replace(">", "&gt;"))

    def handle_entityref(self, name):
        if self.drop_depth == 0:
            self.out.append(f"&{name};")

    def handle_charref(self, name):
        if self.drop_depth == 0:
            self.out.append(f"&#{name};")

    def handle_decl(self, decl):
        if self.drop_depth == 0:
            self.out.append(f"<!{decl}>")

    def handle_comment(self, data):
        return


def sanitize_email_html(raw_html):
    if not raw_html or not raw_html.strip():
        return ""
    parser = _EmailHTMLSanitizer()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return ""
    cleaned = "".join(parser.out).strip()
    if not cleaned:
        return ""
    if not parser.has_html:
        return (
            '<!doctype html><html><head><meta charset="utf-8"><base target="_blank">'
            "<style>body{font-family:Arial,sans-serif;font-size:14px;color:#111;margin:12px;"
            "word-break:break-word}img{max-width:100%;height:auto}</style></head>"
            f"<body>{cleaned}</body></html>"
        )
    if not parser.base_injected:
        cleaned = re.sub(
            r"(<html\b[^>]*>)",
            r'\1<head><meta charset="utf-8"><base target="_blank"></head>',
            cleaned,
            count=1,
            flags=re.I,
        )
    return cleaned


app = Flask(__name__)


@app.route("/")
def index():
    """Serve the home page with one random email and its inbox."""
    domains = load_domains()
    if not domains:
        return render_template_string("""
        <h2>Lỗi cấu hình</h2>
        <p>domains.json trống hoặc thiếu, cần ít nhất 1 domain.</p>
        """)
    # Choose one domain at random
    domain = random.choice(domains)
    email = random_email(domain)
    return render_template_string(TEMPLATE, email=email)


MAILBOX_CACHE_TTL = 20
MESSAGE_CACHE_TTL = 3600
MAILBOX_CACHE = {}
MESSAGE_CACHE = {}


class CatchMailRateLimitError(Exception):
    def __init__(self, retry_after=20, detail=""):
        super().__init__(detail or f"Rate limit exceeded. Retry after {retry_after}s.")
        self.retry_after = retry_after
        self.detail = detail


class CatchMailError(Exception):
    def __init__(self, status_code=500, detail=""):
        super().__init__(detail or f"CatchMail HTTP {status_code}")
        self.status_code = status_code
        self.detail = detail


def _parse_catchmail_error(resp):
    detail = ""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            detail = str(payload.get("detail") or payload.get("error") or "")
    except Exception:
        detail = ""
    if not detail:
        detail = f"CatchMail HTTP {resp.status_code}"
    retry_after = 20
    raw_ra = resp.headers.get("Retry-After") if hasattr(resp, "headers") and resp.headers else None
    if raw_ra:
        try:
            retry_after = max(1, min(60, int(float(str(raw_ra).strip()))))
        except Exception:
            retry_after = 20
    return retry_after, detail


def _set_cache(cache, key, value, max_size):
    if key not in cache and len(cache) >= max_size:
        try:
            cache.pop(next(iter(cache)))
        except StopIteration:
            pass
    cache[key] = value


def get_mailbox(email, force=False):
    if not force:
        entry = MAILBOX_CACHE.get(email)
        if entry and (time.time() - entry[0]) < MAILBOX_CACHE_TTL:
            return entry[1]
    resp = requests.get(API_MAILBOX, params={"address": email}, timeout=10)
    if resp.status_code == 429:
        retry_after, detail = _parse_catchmail_error(resp)
        raise CatchMailRateLimitError(retry_after, detail)
    if not resp.ok:
        _, detail = _parse_catchmail_error(resp)
        raise CatchMailError(resp.status_code, detail)
    data = resp.json()
    if not isinstance(data, dict):
        raise CatchMailError(resp.status_code, "Phản hồi CatchMail không hợp lệ.")
    messages = data.get("messages", []) or []
    simplified = []
    for msg in messages:
        simplified.append({
            "id": msg.get("id"),
            "from": msg.get("from", ""),
            "subject": msg.get("subject", ""),
            "date": msg.get("date", ""),
            "size": msg.get("size", 0),
        })
    _set_cache(MAILBOX_CACHE, email, (time.time(), simplified), 100)
    return simplified


def get_message_detail(email, message_id):
    entry = MESSAGE_CACHE.get((email, message_id))
    if entry and (time.time() - entry[0]) < MESSAGE_CACHE_TTL:
        return entry[1]
    resp = requests.get(API_MESSAGE.format(message_id), params={"mailbox": email}, timeout=10)
    if resp.status_code == 429:
        retry_after, detail = _parse_catchmail_error(resp)
        raise CatchMailRateLimitError(retry_after, detail)
    if not resp.ok:
        _, detail = _parse_catchmail_error(resp)
        raise CatchMailError(resp.status_code, detail)
    msg = resp.json()
    if not isinstance(msg, dict):
        raise CatchMailError(resp.status_code, "Phản hồi CatchMail không hợp lệ.")
    body_text, body_html = get_body_parts(msg)
    sanitized_html = sanitize_email_html(body_html) if body_html else ""
    links = extract_action_links(body_html, body_text)
    detail_payload = {
        "id": message_id,
        "subject": msg.get("subject", ""),
        "from": msg.get("from", ""),
        "date": msg.get("date", ""),
        "body": body_text,
        "body_html": sanitized_html,
        "otp": parse_otp(body_text),
        "links": links,
    }
    _set_cache(MESSAGE_CACHE, (email, message_id), (time.time(), detail_payload), 200)
    return detail_payload


@app.route("/api/messages")
def api_messages():
    """Return list of messages for the given email."""
    email = request.args.get("email", "").strip().lower()
    if not email:
        return jsonify({"error": "Missing email parameter"}), 400
    force = request.args.get("force") == "1"
    try:
        simplified = get_mailbox(email, force=force)
        return jsonify({"messages": simplified, "count": len(simplified)})
    except CatchMailRateLimitError as e:
        return jsonify({
            "error": f"CatchMail giới hạn 1 lượt/20s. Tự thử lại sau {e.retry_after}s.",
            "rate_limited": True,
            "retry_after": e.retry_after,
        }), 429
    except CatchMailError as e:
        return jsonify({"error": e.detail}), 502
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/message/<string:message_id>")
def api_message(message_id):
    """Return detailed message content and extracted OTP."""
    email = request.args.get("email", "").strip().lower()
    if not email:
        return jsonify({"error": "Missing email parameter"}), 400
    try:
        detail_payload = get_message_detail(email, message_id)
        return jsonify(detail_payload)
    except CatchMailRateLimitError as e:
        return jsonify({
            "error": f"CatchMail giới hạn 1 lượt/20s. Tự tải mail sau {e.retry_after}s.",
            "rate_limited": True,
            "retry_after": e.retry_after,
        }), 429
    except CatchMailError as e:
        return jsonify({"error": e.detail}), 502
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# -----------------------------------------------------------------------------
# Additional endpoint to generate a new random email on demand.  Returns a
# JSON object with a new email address selected from the configured domains.
@app.route("/api/new-email")
def api_new_email():
    """
    Generate a new random email address using one of the configured domains.
    This endpoint is used by the front‑end to avoid reloading the page when
    the admin wants to start over with a fresh inbox.
    """
    domains = load_domains()
    if not domains:
        return jsonify({"error": "No domains configured"}), 500
    domain = random.choice(domains)
    email = random_email(domain)
    return jsonify({"email": email})


# HTML template with mobile responsive styles and JS
TEMPLATE = r"""
<!DOCTYPE html>
<html lang="vi">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>CatchMail Admin Mobile</title>
    <style>
        body {
            font-family: Arial, sans-serif;
            margin: 0;
            padding: 0;
            background-color: #f7f7f7;
        }
        .container {
            padding: 16px;
        }
        .email-box {
            background-color: #fff;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
            padding: 16px;
            margin-bottom: 20px;
            width: 100%;
            box-sizing: border-box;
        }
        .header {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 12px;
        }
        .email-address {
            font-weight: bold;
            font-size: 1.1em;
            word-break: break-all;
        }
        .actions {
            margin-top: 8px;
        }
        .copy-btn, .refresh-btn, .new-btn {
            padding: 6px 10px;
            margin-left: 6px;
            border: none;
            border-radius: 4px;
            color: #fff;
            font-size: 0.9em;
            cursor: pointer;
        }
        .copy-btn {
            background-color: #4CAF50;
        }
        .refresh-btn {
            background-color: #9C27B0;
        }
        .copy-btn:hover { background-color: #45a049; }
        .refresh-btn:hover { background-color: #8e24aa; }
        .new-btn {
            background-color: #ff9800;
        }
        .new-btn:hover { background-color: #f57c00; }
        .inbox {
            display: flex;
            flex-direction: row;
            gap: 12px;
        }
        .message-list {
            width: 35%;
            max-height: 620px;
            overflow-y: auto;
            border-right: 1px solid #ddd;
            padding-right: 10px;
        }
        .message-list ul { list-style: none; padding: 0; margin: 0; }
        .message-item { padding: 6px; border-bottom: 1px solid #eee; cursor: pointer; }
        .message-item:hover { background-color: #f0f0f0; }
        .message-item.active { background-color: #e8f5e9; }
        .message-content {
            width: 65%;
            max-height: 620px;
            overflow-y: auto;
        }
        .otp {
            background-color: #ffeb3b;
            padding: 6px;
            border-radius: 4px;
            display: inline-block;
            margin-top: 8px;
            font-weight: bold;
        }
        .otp-copy {
            margin-left: 8px;
            padding: 4px 6px;
            background-color: #2196F3;
            color: #fff;
            border: none;
            border-radius: 4px;
            cursor: pointer;
            font-size: 0.85em;
        }
        .otp-copy:hover { background-color: #1e88e5; }
        .action-links-box {
            margin: 10px 0;
            padding: 10px;
            border: 1px solid #b6d4fe;
            background: #f0f6ff;
            border-radius: 8px;
        }
        .action-links-title {
            font-weight: bold;
            font-size: 13px;
            margin-bottom: 8px;
            color: #084298;
        }
        .action-link-row {
            display: flex;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
            margin-bottom: 6px;
        }
        .action-link-row:last-child { margin-bottom: 0; }
        .action-btn {
            display: inline-block;
            padding: 8px 14px;
            background: #1677ff;
            color: #fff;
            text-decoration: none;
            border-radius: 6px;
            font-weight: bold;
            font-size: 14px;
        }
        .action-btn:hover { background: #0958d9; }
        .copy-link-btn {
            padding: 7px 10px;
            font-size: 13px;
            border: 1px solid #bbb;
            background: #fff;
            border-radius: 5px;
            cursor: pointer;
        }
        .copy-link-btn:hover { background: #f2f2f2; }
        .action-link-url {
            font-size: 12px;
            color: #555;
            max-width: 100%;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            word-break: break-all;
        }
        .body-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            margin: 10px 0 8px;
        }
        .body-header h4 { margin: 0; }
        .body-tabs { display: flex; gap: 6px; }
        .body-tab-btn {
            padding: 5px 10px;
            font-size: 12px;
            border: 1px solid #bbb;
            background: #fff;
            border-radius: 5px;
            cursor: pointer;
        }
        .body-tab-btn.active {
            background: #111;
            color: #fff;
            border-color: #111;
        }
        .email-frame {
            width: 100%;
            height: 420px;
            border: 1px solid #ddd;
            border-radius: 6px;
            background: #fff;
            display: block;
        }
        .body-box {
            border: 1px solid #ddd;
            padding: 10px;
            min-height: 150px;
            white-space: pre-wrap;
            overflow-wrap: anywhere;
            background: #fff;
            font-size: 13px;
            border-radius: 6px;
        }
        .body-box a { color: #06c; word-break: break-all; }
        .poll-status { font-size: 12px; color: #666; margin-bottom: 8px; min-height: 16px; }
        .rate-notice {
            background: #fff8e1;
            border: 1px solid #ffe082;
            color: #7a4f01;
            padding: 10px 12px;
            border-radius: 6px;
            font-size: 13px;
            margin: 8px 0;
        }
        /* Responsive design for narrow screens */
        @media (max-width: 600px) {
            .inbox { flex-direction: column; }
            .message-list, .message-content { width: 100%; border-right: none; padding-right: 0; }
            .message-content { margin-top: 12px; max-height: none; }
        }
    </style>
</head>
<body>
    <div class="container">
        <h2 style="text-align:center;">CatchMail Admin Dashboard</h2>
        <div class="email-box" id="box-1" data-email="{{ email }}">
            <div class="header">
                <span class="email-address">{{ email }}</span>
                <div class="actions">
                    <button class="copy-btn" onclick="copyText('{{ email }}', this)">Copy email</button>
                    <button class="refresh-btn" onclick="manualRefresh('{{ email }}', 1)">Refresh</button>
                    <button class="new-btn" onclick="newEmail()">Tạo email mới</button>
                </div>
            </div>
            <div class="poll-status" id="poll-status-1">Tự cập nhật mỗi 22 giây</div>
            <div class="inbox">
                <div class="message-list" id="list-1">
                    <ul></ul>
                </div>
                <div class="message-content" id="content-1">
                    <em>No message selected.</em>
                </div>
            </div>
        </div>
    </div>
    <script>
        const emails = ["{{ email }}"];
        const POLL_INTERVAL = 22000;
        const msgCache = {};
        const state = {};
        function initEmailState(email) {
            state[email] = {
                selectedId: null,
                hasList: false,
                timer: null,
                countdownTimer: null,
                msgRetryTimer: null,
                msgCountdownTimer: null,
            };
        }
        emails.forEach(initEmailState);
        function esc(t) {
            if (t === null || t === undefined) return '';
            return String(t)
                .replaceAll('&', '&amp;')
                .replaceAll('<', '&lt;')
                .replaceAll('>', '&gt;')
                .replaceAll('"', '&quot;')
                .replaceAll("'", '&#039;');
        }
        function linkifyText(t) {
            if (!t) return '';
            const s = String(t);
            const re = /https?:\/\/[^\s<>"'\)\]]+/g;
            let out = '', last = 0, m;
            while ((m = re.exec(s)) !== null) {
                const raw = m[0];
                const url = raw.replace(/[.,;:!?]+$/, '');
                const trail = raw.slice(url.length);
                out += esc(s.slice(last, m.index));
                const eu = esc(url);
                out += `<a href="${eu}" target="_blank" rel="noopener noreferrer">${eu}</a>${esc(trail)}`;
                last = m.index + raw.length;
            }
            out += esc(s.slice(last));
            return out;
        }
        function toggleBodyMode(btn, mode) {
            const view = btn.closest('.message-content');
            if (!view) return;
            const frame = view.querySelector('.email-frame');
            const box = view.querySelector('.body-box');
            view.querySelectorAll('.body-tab-btn').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
            if (frame) frame.style.display = mode === 'html' ? 'block' : 'none';
            if (box) box.style.display = mode === 'text' ? 'block' : 'none';
        }
        async function copyText(text, btn) {
            try {
                await navigator.clipboard.writeText(text);
            } catch (e) {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                ta.remove();
            }
            if (btn) {
                const old = btn.dataset.origLabel || btn.textContent;
                btn.dataset.origLabel = old;
                btn.textContent = 'Đã copy!';
                clearTimeout(btn._copyTimer);
                btn._copyTimer = setTimeout(() => { btn.textContent = old; }, 1500);
            } else {
                alert('Đã copy: ' + text);
            }
        }
        function setPollStatus(boxIndex, text, isError=false) {
            const el = document.getElementById('poll-status-' + boxIndex);
            if (!el) return;
            el.textContent = text || '';
            el.style.color = isError ? '#b00020' : '#666';
        }
        function clearEmailTimers(email) {
            const st = state[email];
            if (!st) return;
            if (st.timer) { clearTimeout(st.timer); st.timer = null; }
            if (st.countdownTimer) { clearInterval(st.countdownTimer); st.countdownTimer = null; }
            if (st.msgRetryTimer) { clearTimeout(st.msgRetryTimer); st.msgRetryTimer = null; }
            if (st.msgCountdownTimer) { clearInterval(st.msgCountdownTimer); st.msgCountdownTimer = null; }
        }
        function clearPollTimers(email) {
            const st = state[email];
            if (!st) return;
            if (st.timer) { clearTimeout(st.timer); st.timer = null; }
            if (st.countdownTimer) { clearInterval(st.countdownTimer); st.countdownTimer = null; }
        }
        function schedulePoll(email, boxIndex, delayMs=POLL_INTERVAL, prefix='Tự cập nhật sau') {
            if (emails[0] !== email || !state[email]) return;
            clearPollTimers(email);
            let secs = Math.max(1, Math.ceil(delayMs / 1000));
            setPollStatus(boxIndex, `${prefix} ${secs}s`);
            state[email].countdownTimer = setInterval(() => {
                secs -= 1;
                if (secs <= 0 || emails[0] !== email || !state[email]) {
                    if (state[email] && state[email].countdownTimer) {
                        clearInterval(state[email].countdownTimer);
                        state[email].countdownTimer = null;
                    }
                    return;
                }
                setPollStatus(boxIndex, `${prefix} ${secs}s`);
            }, 1000);
            state[email].timer = setTimeout(() => fetchMessages(email, boxIndex, false), delayMs);
        }
        function manualRefresh(email, boxIndex) {
            fetchMessages(email, boxIndex, true);
        }
        async function fetchMessages(email, boxIndex, manual=false) {
            if (emails[0] !== email || !state[email]) return;
            clearPollTimers(email);
            if (manual) setPollStatus(boxIndex, 'Đang làm mới...');
            try {
                const resp = await fetch('/api/messages?email=' + encodeURIComponent(email) + (manual ? '&force=1' : ''), { cache: 'no-store' });
                let data = {};
                try { data = await resp.json(); } catch (e) {}
                if (emails[0] !== email || !state[email]) return;
                if (!resp.ok || data.error) {
                    if (data.rate_limited) {
                        const waitSec = Math.max(1, Number(data.retry_after) || 20);
                        if (!state[email].hasList) {
                            document.querySelector('#list-' + boxIndex + ' ul').innerHTML = `<li class="rate-notice">⏳ CatchMail giới hạn tốc độ, tự tải lại sau ${waitSec}s...</li>`;
                        }
                        schedulePoll(email, boxIndex, (waitSec + 1) * 1000, '⏳ CatchMail giới hạn tốc độ, tự thử lại sau');
                        return;
                    }
                    setPollStatus(boxIndex, data.error || 'Lỗi tải danh sách mail', true);
                    schedulePoll(email, boxIndex, POLL_INTERVAL, 'Tự thử lại sau');
                    return;
                }
                state[email].hasList = true;
                const listEl = document.querySelector('#list-' + boxIndex + ' ul');
                const currentSelected = state[email].selectedId;
                listEl.innerHTML = '';
                if (data.messages && data.messages.length > 0) {
                    const ids = data.messages.map(m => m.id);
                    const selected = (currentSelected && ids.includes(currentSelected)) ? currentSelected : data.messages[0].id;
                    data.messages.forEach(msg => {
                        const li = document.createElement('li');
                        li.classList.add('message-item');
                        if (msg.id === selected) li.classList.add('active');
                        li.dataset.messageId = msg.id;
                        li.innerHTML = `<strong>${esc(msg.subject || '(no subject)')}</strong><br><small>From: ${esc(msg.from || '')}</small>`;
                        li.addEventListener('click', () => {
                            state[email].selectedId = msg.id;
                            listEl.querySelectorAll('.message-item').forEach(item => item.classList.remove('active'));
                            li.classList.add('active');
                            fetchMessageDetail(email, msg.id, boxIndex);
                        });
                        listEl.appendChild(li);
                    });
                    if (currentSelected !== selected || manual) {
                        state[email].selectedId = selected;
                        await fetchMessageDetail(email, selected, boxIndex);
                    } else {
                        schedulePoll(email, boxIndex, POLL_INTERVAL);
                    }
                } else {
                    const li = document.createElement('li');
                    li.innerHTML = '<em>Không có mail.</em>';
                    listEl.appendChild(li);
                    document.getElementById('content-' + boxIndex).innerHTML = '<em>No message.</em>';
                    state[email].selectedId = null;
                    schedulePoll(email, boxIndex, POLL_INTERVAL);
                }
            } catch (err) {
                console.error('Error fetching messages', err);
                if (emails[0] === email && state[email]) {
                    setPollStatus(boxIndex, 'Lỗi mạng, giữ nguyên danh sách hiện tại', true);
                    schedulePoll(email, boxIndex, POLL_INTERVAL, 'Tự thử lại sau');
                }
            }
        }
        function renderMessageDetail(contentEl, data) {
            const otpHtml = data.otp ? `<div class="otp">OTP: ${esc(data.otp)} <button type="button" class="otp-copy" data-copy="${esc(data.otp)}" onclick="copyText(this.dataset.copy, this)">Copy</button></div>` : '';
            let linksHtml = '';
            if (data.links && data.links.length) {
                const rows = data.links.map(l => `<div class="action-link-row"><a class="action-btn" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer">${esc(l.label || 'Mở liên kết')} ↗</a><button type="button" class="copy-link-btn" data-copy="${esc(l.url)}" onclick="copyText(this.dataset.copy, this)">Copy link</button><span class="action-link-url" title="${esc(l.url)}">${esc(l.url)}</span></div>`).join('');
                linksHtml = `<div class="action-links-box"><div class="action-links-title">🔗 Nút / Link xác minh phát hiện được</div>${rows}</div>`;
            }
            let bodySection = '';
            if (data.body_html) {
                bodySection = `<div class="body-header"><h4>Nội dung mail</h4><div class="body-tabs"><button type="button" class="body-tab-btn active" data-mode="html" onclick="toggleBodyMode(this, 'html')">HTML (có nút)</button><button type="button" class="body-tab-btn" data-mode="text" onclick="toggleBodyMode(this, 'text')">Text thuần</button></div></div><iframe class="email-frame" sandbox="allow-popups allow-popups-to-escape-sandbox" referrerpolicy="no-referrer" srcdoc="${esc(data.body_html)}"></iframe><div class="body-box" style="display:none">${linkifyText(data.body || '')}</div>`;
            } else {
                bodySection = `<div class="body-header"><h4>Nội dung mail</h4></div><div class="body-box">${linkifyText(data.body || '')}</div>`;
            }
            const formattedDate = data.date ? new Date(data.date).toLocaleString() : '';
            contentEl.innerHTML = `
                <p><strong>Subject:</strong> ${esc(data.subject || '(no subject)')}</p>
                <p><strong>From:</strong> ${esc(data.from || '')}</p>
                <p><strong>Date:</strong> ${esc(formattedDate)}</p>
                ${otpHtml}
                ${linksHtml}
                ${bodySection}
            `;
        }
        async function fetchMessageDetail(email, messageId, boxIndex) {
            if (emails[0] !== email || !state[email]) return;
            const st = state[email];
            if (st.msgRetryTimer) { clearTimeout(st.msgRetryTimer); st.msgRetryTimer = null; }
            if (st.msgCountdownTimer) { clearInterval(st.msgCountdownTimer); st.msgCountdownTimer = null; }
            const contentEl = document.getElementById('content-' + boxIndex);
            const cacheKey = email + '::' + messageId;
            if (msgCache[cacheKey]) {
                renderMessageDetail(contentEl, msgCache[cacheKey]);
                schedulePoll(email, boxIndex, POLL_INTERVAL);
                return;
            }
            contentEl.innerHTML = '<em>Đang tải nội dung mail...</em>';
            try {
                const resp = await fetch(`/api/message/${encodeURIComponent(messageId)}?email=` + encodeURIComponent(email), { cache: 'no-store' });
                let data = {};
                try { data = await resp.json(); } catch (e) {}
                if (emails[0] !== email || !state[email] || state[email].selectedId !== messageId) return;
                if (!resp.ok || data.error) {
                    if (data.rate_limited) {
                        const waitSec = Math.max(1, Number(data.retry_after) || 20);
                        contentEl.innerHTML = `<div class="rate-notice">⏳ CatchMail giới hạn 1 lượt/20s — tự tải nội dung mail sau <b class="msg-retry-sec">${waitSec}</b>s... <button type="button" id="retry-msg-btn">Thử lại ngay</button></div>`;
                        const retryBtn = document.getElementById('retry-msg-btn');
                        if (retryBtn) retryBtn.addEventListener('click', () => fetchMessageDetail(email, messageId, boxIndex));
                        schedulePoll(email, boxIndex, (waitSec + 23) * 1000, 'Tự cập nhật inbox sau');
                        let left = waitSec;
                        st.msgCountdownTimer = setInterval(() => {
                            left -= 1;
                            const sp = contentEl.querySelector('.msg-retry-sec');
                            if (sp) sp.textContent = String(Math.max(0, left));
                            if (left <= 0 && st.msgCountdownTimer) {
                                clearInterval(st.msgCountdownTimer);
                                st.msgCountdownTimer = null;
                            }
                        }, 1000);
                        st.msgRetryTimer = setTimeout(() => {
                            if (emails[0] === email && state[email] && state[email].selectedId === messageId) {
                                fetchMessageDetail(email, messageId, boxIndex);
                            }
                        }, (waitSec + 1) * 1000);
                        return;
                    }
                    contentEl.innerHTML = `<span style="color:red;">${esc(data.error || 'Error fetching message.')}</span>`;
                    schedulePoll(email, boxIndex, POLL_INTERVAL);
                    return;
                }
                msgCache[cacheKey] = data;
                renderMessageDetail(contentEl, data);
                schedulePoll(email, boxIndex, POLL_INTERVAL);
            } catch (err) {
                console.error('Error fetching message detail', err);
                contentEl.innerHTML = '<span style="color:red;">Error fetching message.</span>';
                schedulePoll(email, boxIndex, POLL_INTERVAL, 'Tự thử lại sau');
            }
        }
        // Generate a new random email without reloading the page.
        function newEmail() {
            const currentEmail = emails[0];
            fetch('/api/new-email')
            .then(r => r.json())
            .then(data => {
                if (data.error) {
                    alert('Lỗi tạo email mới');
                    return;
                }
                const newAddr = data.email;
                clearEmailTimers(currentEmail);
                delete state[currentEmail];
                emails[0] = newAddr;
                document.querySelector('.email-address').textContent = newAddr;
                const copyBtn = document.querySelector('.copy-btn');
                copyBtn.setAttribute('onclick', "copyText('" + newAddr + "', this)");
                const refreshBtn = document.querySelector('.refresh-btn');
                refreshBtn.setAttribute('onclick', "manualRefresh('" + newAddr + "', 1)");
                initEmailState(newAddr);
                document.querySelector('#list-1 ul').innerHTML = '';
                document.getElementById('content-1').innerHTML = '<em>Đang tải...</em>';
                fetchMessages(newAddr, 1);
            })
            .catch(err => {
                console.error('Error generating new email', err);
            });
        }
        // Poll messages periodically
        emails.forEach((email) => {
            fetchMessages(email, 1);
        });
    </script>
</body>
</html>
"""


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=True)
