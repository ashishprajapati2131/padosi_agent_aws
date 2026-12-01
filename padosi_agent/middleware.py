import logging
from django.utils.deprecation import MiddlewareMixin
from django.middleware.csrf import get_token
import re

logger = logging.getLogger(__name__)


class OgImageCdnCacheMiddleware:
    """Agent share JPEGs are cached at the CDN; they must not vary on session cookies."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.method not in ('GET', 'HEAD') or '/og-image/' not in request.path:
            return response
        content_type = (response.get('Content-Type') or '').split(';')[0].strip().lower()
        if response.status_code != 200 or content_type != 'image/jpeg':
            return response
        vary = response.get('Vary')
        if not vary:
            return response
        kept = [
            part.strip() for part in vary.split(',')
            if part.strip() and part.strip().lower() != 'cookie'
        ]
        if kept:
            response['Vary'] = ', '.join(kept)
        else:
            del response['Vary']
        return response


class StaleCookieSanitizerMiddleware:
    """
    Sanitizes malformed or corrupted HTTP_COOKIE header strings before Django parses them.
    Prevents 400 Bad Request or Cookie parsing crashes for end clients.
    Also bridges alternative CSRF headers like HTTP_X_CSRF_TOKEN to HTTP_X_CSRFTOKEN
    so legacy or third-party frontend fetch calls aren't rejected by Django's CsrfViewMiddleware.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        raw_cookie = request.META.get('HTTP_COOKIE', '')
        if raw_cookie:
            sanitized = re.sub(r'[\x00-\x1F\x7F]', '', raw_cookie)
            if sanitized != raw_cookie:
                request.META['HTTP_COOKIE'] = sanitized

        if 'HTTP_X_CSRF_TOKEN' in request.META and 'HTTP_X_CSRFTOKEN' not in request.META:
            request.META['HTTP_X_CSRFTOKEN'] = request.META['HTTP_X_CSRF_TOKEN']

        return self.get_response(request)


class AutoCsrfCookieMiddleware:
    """
    Ensures every GET HTML response guarantees a valid CSRF cookie on the client's browser,
    so client forms never render with a blank or missing CSRF token.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # HTML only: a Set-Cookie on images/JSON (e.g. the WhatsApp share image) stops Cloudflare caching them.
        if (request.method == 'GET' and response.status_code == 200
                and 'text/html' in (response.get('Content-Type') or '')):
            token = get_token(request)
            if token and 'padosi_csrf_token' not in request.COOKIES:
                response.set_cookie(
                    'padosi_csrf_token',
                    token,
                    path='/',
                    samesite='Lax',
                    secure=request.is_secure(),
                    httponly=False,
                )
        return response


class WwwRedirectMiddleware:
    """One host for search engines: www.<domain> -> <domain>.

    Sits right after WhiteNoise so the redirect skips sessions, auth and the
    threat monitor. Only safe methods, so form/app POSTs to www are never
    dropped by a redirect.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = request.get_host()
        if host.startswith('www.') and request.method in ('GET', 'HEAD'):
            from django.http import HttpResponsePermanentRedirect
            return HttpResponsePermanentRedirect(
                f"{request.scheme}://{host[4:]}{request.get_full_path()}"
            )
        return self.get_response(request)


class SEOMiddleware(MiddlewareMixin):
    """
    Adds X-Robots-Tag to HTTP headers for private paths to prevent indexing.
    """
    def __init__(self, get_response):
        super().__init__(get_response)
        self.private_paths = [
            r'^/admin/',
            r'^/django-admin/',
            r'^/agent-login/',
            r'^/agent-logout/',
            r'^/forgot-password/',
            r'^/reset-password/',
            r'^/agent/dashboard/',
            r'^/agent/edit-profile/',
            r'^/agent/plans/',
            r'^/agent/renew-plan/',
            r'^/agent/referral/',
            r'^/insurance-login/',
            r'^/media/app/private/',
            r'^/api/',
            # Public but not useful search results: placeholder page and the
            # JS-loaded AI picks fragment (no title/content of its own).
            r'^/coming-soon/',
            r'^/find-agents/ai-picks/',
            r'^/agent-register-',
            r'^/agent-registration/progress/',
            r'^/chooseplan/',
            r'^/agent-register/',
            r'^/payment-',
        ]
        self.compiled_paths = [re.compile(path) for path in self.private_paths]

    # Loose on purpose: pages rely on inline scripts/styles and many CDNs, so this is NOT an XSS
    # defence. It blocks <base> hijacking, plugins and plain-http loads; connect-src allows wss: sockets.
    BASE_CSP = (
        "base-uri 'self'; object-src 'none'; "
        "default-src 'self' https: data: blob: 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
        "connect-src 'self' https: wss:"
    )

    def process_response(self, request, response):
        path = request.path
        if any(regex.match(path) for regex in self.compiled_paths):
            response['X-Robots-Tag'] = 'noindex, nofollow'
        content_type = response.get('Content-Type', '') or ''
        if 'text/html' in content_type and 'Content-Security-Policy' not in response:
            response['Content-Security-Policy'] = self.BASE_CSP
        return response


class NoCacheHtmlMiddleware:
    """Prevent browsers and shared caches (CDN/proxy) from caching HTML responses.

    HTML pages contain user-specific content (e.g. logged-in header vs
    anonymous header), so caching them causes stale/wrong content to be served.
    Only HTML responses are affected; static assets served by WhiteNoise or
    matched by the Apache FilesMatch directive keep their long cache times.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        content_type = response.get('Content-Type', '') or ''
        if 'text/html' in content_type:
            from django.utils.cache import add_never_cache_headers, patch_cache_control, patch_vary_headers
            add_never_cache_headers(response)
            patch_cache_control(response, private=True)
            # Append, don't overwrite: GZip/Locale add their own Vary values.
            patch_vary_headers(response, ('Cookie',))
        return response
