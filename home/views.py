import hashlib
import os
import uuid
import bleach
import markdown2
from google import genai
from google.genai import types
from django.conf import settings
from django.core.cache import cache
from django.shortcuts import render
from django.http import JsonResponse, HttpResponse
from django.contrib.auth.decorators import login_required
import logging

# Add logging
logger = logging.getLogger(__name__)

MAX_PROMPT_LENGTH = 1000
INFLIGHT_LOCK_TIMEOUT = 120  # Fail-safe auto-release (seconds) if a worker dies mid-request
RATE_LIMIT_MAX_REQUESTS = 15
RATE_LIMIT_IP_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SECONDS = 30


def _hash_identifier(value: str) -> str:
    """Return a short cache-safe digest for arbitrary client identifiers."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _get_client_ip(request) -> str:
    """Extract the client IP address, ignoring spoofable headers in local debug mode."""
    remote_addr = request.META.get("REMOTE_ADDR", "unknown")
    if settings.DEBUG and remote_addr in ("127.0.0.1", "::1"):
        return remote_addr
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return remote_addr


def _get_lock_keys(request) -> list[str]:
    """Build deterministic cache lock keys covering session, CSRF cookie, and IP."""
    keys = []
    session_key = getattr(request.session, "session_key", None)
    if session_key:
        keys.append(f"chat_inflight:sess:{_hash_identifier(session_key)}")

    csrf_cookie_name = getattr(settings, "CSRF_COOKIE_NAME", "csrftoken")
    csrf_token = request.COOKIES.get(csrf_cookie_name, "")
    if csrf_token:
        keys.append(f"chat_inflight:csrf:{_hash_identifier(csrf_token)}")

    client_ip = _get_client_ip(request)
    keys.append(f"chat_inflight:ip:{_hash_identifier(client_ip)}")
    return keys


def _release_chat_locks(keys: list[str], token: str) -> None:
    """Release only locks still owned by this request's unique token."""
    for key in keys:
        if cache.get(key) == token:
            cache.delete(key)


def _acquire_chat_locks(request) -> tuple[list[str], str] | None:
    """Atomically acquire non-blocking in-flight locks; return None if any is already busy."""
    token = uuid.uuid4().hex
    keys = _get_lock_keys(request)
    acquired = []
    for key in keys:
        if not cache.add(key, token, timeout=INFLIGHT_LOCK_TIMEOUT):
            _release_chat_locks(acquired, token)
            return None
        acquired.append(key)
    return acquired, token


def _exceeds_rate_limit(rate_key: str, limit: int, window: int) -> bool:
    """Atomically increment a cache-backed request counter and check against limit."""
    if cache.add(rate_key, 1, timeout=window):
        return False
    try:
        return cache.incr(rate_key) > limit
    except ValueError:
        cache.add(rate_key, 1, timeout=window)
        return False


def _is_rate_limited(request) -> bool:
    """Enforce rolling request caps per session and per IP to block script floods."""
    session_key = getattr(request.session, "session_key", None)
    if session_key and _exceeds_rate_limit(
        f"chat_rate:sess:{_hash_identifier(session_key)}",
        RATE_LIMIT_MAX_REQUESTS,
        RATE_LIMIT_WINDOW_SECONDS,
    ):
        return True

    ip_key = f"chat_rate:ip:{_hash_identifier(_get_client_ip(request))}"
    return _exceeds_rate_limit(
        ip_key,
        RATE_LIMIT_IP_MAX_REQUESTS,
        RATE_LIMIT_WINDOW_SECONDS,
    )

# Strict allowlist of safe HTML tags and attributes for LLM markdown rendering
ALLOWED_HTML_TAGS = list(set(list(bleach.sanitizer.ALLOWED_TAGS) + [
    'p', 'pre', 'code', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'table', 'thead', 'tbody', 'tr', 'th', 'td', 'hr', 'br',
    'span', 'blockquote', 'strong', 'em', 'b', 'i', 'u', 's', 'strike',
    'ul', 'ol', 'li', 'a',
]))

ALLOWED_HTML_ATTRIBUTES = {
    '*': ['class'],
    'a': ['href', 'title', 'target', 'rel'],
}

ALLOWED_URL_PROTOCOLS = ['http', 'https', 'mailto']

def render_markdown_safe(text: str) -> str:
    """
    Parses LLM markdown into HTML while guaranteeing full XSS protection.
    1. markdown2 converts fenced code blocks with language classes (highlightjs-lang).
    2. bleach sanitizes the HTML against a strict allowlist, stripping arbitrary scripts.
    """
    if not text:
        return ""

    # Parse markdown into HTML
    html_output = markdown2.markdown(
        text.strip(),
        extras=[
            "fenced-code-blocks",
            "highlightjs-lang",
            "code-friendly",
            "cuddled-lists",
            "tables",
        ],
        safe_mode="escape",
    )

    # Sanitize tags and attributes against whitelist
    clean_html = bleach.clean(
        html_output,
        tags=ALLOWED_HTML_TAGS,
        attributes=ALLOWED_HTML_ATTRIBUTES,
        protocols=ALLOWED_URL_PROTOCOLS,
        strip=True,
    )
    return clean_html

def home(request):
    return render(request, "index.html")

def chat(request):
    if not request.session.session_key:
        request.session.create()
    return render(request, "chat.html")


def chatAPI(request):
    if request.method != "POST":
        return HttpResponse("Bad Request", status=400)

    prompt = request.POST.get("prompt", "").strip()
    if not prompt:
        return JsonResponse({"error": "No prompt provided"}, status=400)

    if len(prompt) > MAX_PROMPT_LENGTH:
        return JsonResponse(
            {"error": f"Message too long. Maximum {MAX_PROMPT_LENGTH} characters allowed."},
            status=400,
        )

    lock_result = _acquire_chat_locks(request)
    if lock_result is None:
        return JsonResponse(
            {"error": "Please wait for the current response to finish before sending another message."},
            status=429,
        )

    acquired_keys, lock_token = lock_result
    try:
        if _is_rate_limited(request):
            return JsonResponse(
                {"error": "Too many requests. Please wait a moment before sending another message."},
                status=429,
            )

        # 1. Use the new SDK's configuration object
        config = types.GenerateContentConfig(
            temperature=1,
            top_p=0.95,
            top_k=40,
            max_output_tokens=8192,
            response_mime_type="text/plain",
        )

        try:
            # 2. Initialize the Client with your API key
            client = genai.Client(api_key=os.environ.get("GOOGLE_GENAI_API_KEY"))

            # 3. Load chat history from Django session
            chat_history = request.session.get("chat_history", [])

            # 4. Safety check: Clear history if it's using the old SDK's formatting 
            # (Old SDK used strings in parts, new SDK uses {"text": prompt} dicts)
            if chat_history:
                first_msg = chat_history[0]
                if "content" in first_msg or (first_msg.get("parts") and isinstance(first_msg["parts"][0], str)):
                    chat_history = []
                    request.session["chat_history"] = []

            # 5. Create the chat session
            chat_session = client.chats.create(
                model="gemini-3.5-flash-lite",
                config=config,
                history=chat_history
            )

            # 6. Send the prompt
            response = chat_session.send_message(prompt)

            # 7. Sync the complete chat history back to the Django session
            # We iterate through the SDK's history and convert it to JSON-serializable dicts
            updated_history = []
            for msg in chat_session.get_history():
                updated_history.append({
                    "role": msg.role,
                    "parts": [{"text": part.text} for part in msg.parts if part.text]
                })
            
            request.session["chat_history"] = updated_history

            # 8. Convert to HTML and return using render_markdown_safe
            raw_text = response.text.strip() if response.text else ""
            html_reply = render_markdown_safe(raw_text)
            return JsonResponse({"message": html_reply})

        except Exception as e:
            # logger.error(f"Error occurred: {e}") # Ensure logger is imported at the top of your file
            return JsonResponse({"error": f"Error processing request: {str(e)}"}, status=500)
    finally:
        _release_chat_locks(acquired_keys, lock_token)
