import ipaddress
import json
import logging
import re
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import DisallowedHost, RequestDataTooBig
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.core import is_ratelimited

from .formspec import public_spec, validate
from .logic import build_report

logger = logging.getLogger(__name__)

RATE_GROUP = "app.views.recommend"
UNKNOWN_CLIENT = "unknown"

_RATE_RE = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)?([smhd])")
_PERIODS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_rate(rate):
    match = _RATE_RE.fullmatch(rate)
    if not match:
        raise ValueError(f"invalid rate: {rate!r}")
    count = int(match.group(1))
    multiplier = int(match.group(2) or 1)
    return count, _PERIODS[match.group(3)] * multiplier


def _normalise_ip(value):
    value = (value or "").strip()
    if not value:
        return None
    if value.startswith("[") and "]" in value: 
        value = value[1:value.index("]")]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        host, sep, port = value.rpartition(":")
        if not sep or not port.isdigit():
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def client_ip(group, request):
    """The visitor's address, for rate limiting. X-Forwarded-For is ignored:
    nothing trusted sits in front of the app, so a client could write it."""
    address = _normalise_ip(request.META.get("REMOTE_ADDR", ""))
    if address is None:
        logger.warning("Could not determine the client address; grouping it as unknown.")
        return UNKNOWN_CLIENT
    return address


@require_GET
def health(request):
    return JsonResponse({"status": "ok"})


@require_GET
def form_spec(request):
    return JsonResponse(public_spec())



REFUSAL_LOG_SECONDS = 60
_refusal_log = LocMemCache("recommendations-refusal-log", {})


def _log_refusal(request, reason):
    key = client_ip(RATE_GROUP, request)
    if _refusal_log.add(f"{reason}:{key}", 1, REFUSAL_LOG_SECONDS):
        logger.warning(
            "refused reason=%s client=%s (logged at most once per %ss)", reason, key, REFUSAL_LOG_SECONDS,
        )


def _is_allowed_origin(request):
    if request.META.get("HTTP_SEC_FETCH_SITE", "").lower() == "cross-site":
        return False
    origin = request.META.get("HTTP_ORIGIN")
    if not origin:
        return True
    if origin in settings.CSRF_TRUSTED_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError: 
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    try:
        host = request.get_host().lower()
    except DisallowedHost:
        return False
    return parsed.netloc.lower() == host


def _declared_too_large(request):
    length = request.META.get("CONTENT_LENGTH", "")
    return length.isdigit() and int(length) > settings.DATA_UPLOAD_MAX_MEMORY_SIZE


def over_rate_limit(request):
    key = client_ip(RATE_GROUP, request)
    return is_ratelimited(
        request, group=RATE_GROUP, key=lambda group, request: key,
        rate=settings.RECOMMEND_RATE_LIMIT, method="POST", increment=True,
    )


@csrf_exempt
@require_POST
def recommend(request):
    if not _is_allowed_origin(request):
        _log_refusal(request, "cross-site")
        return JsonResponse(
            {"errors": [{"field": "", "message": "Cross-site requests are not accepted."}]},
            status=403,
        )
    if request.content_type.split(";")[0].strip().lower() != "application/json":
        return JsonResponse(
            {"errors": [{"field": "answers", "message": "Send Content-Type: application/json."}]},
            status=415,
        )
    if over_rate_limit(request):
        _log_refusal(request, "rate-limit")
        response = JsonResponse(
            {"errors": [{"field": "", "message": "Too many requests. Please wait a minute and try again."}]},
            status=429,
        )
        response["Retry-After"] = str(_parse_rate(settings.RECOMMEND_RATE_LIMIT)[1])
        return response
    if _declared_too_large(request):
        return JsonResponse(
            {"errors": [{"field": "answers", "message": "Request is too large."}]},
            status=413,
        )
    try:
        payload = json.loads(request.body)
    except RequestDataTooBig:
        return JsonResponse(
            {"errors": [{"field": "answers", "message": "Request is too large."}]},
            status=413,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        payload = None
    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, dict):
        return JsonResponse(
            {"errors": [{"field": "answers", "message": 'Send a JSON object like {"answers": {...}}.'}]},
            status=422,
        )

    clean, errors = validate(answers)
    if errors:
        return JsonResponse({"errors": errors}, status=422)

    report = build_report(clean)
    logger.info(
        "recommendation top=%r baseline=%s confidence=%.2f",
        report["packages"][0]["id"], report["archetype"]["id"], report["archetype"]["confidence"],
    )
    return JsonResponse(report)
