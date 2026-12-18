"""SSRF-safe HTTP fetchers for outbound calls to user-supplied URLs.

Two guard levels are provided, since Loom's outbound calls fall into two
different trust models:

- ``safe_get``/``safe_post`` (strict, public-only): used for OAuth2/OIDC
  discovery ("well-known") documents and the token endpoints they advertise,
  since both are attacker-influenced (an MCP server or A2A agent
  registration supplies the well-known URL, and the discovery document
  supplies the token endpoint) and legitimate identity providers are always
  public internet-facing services. Every call is forced to HTTPS, resolved
  via DNS, and validated against private/loopback/link-local (including the
  169.254.169.254 cloud metadata address) and other non-public ranges.

- ``guarded_get``/``guarded_post`` (permissive, connection sinks): used for
  the actual MCP server / A2A agent connection targets
  (``endpoint_url``/``base_url``). Unlike OAuth infrastructure, reaching a
  private/VPC-internal address is a legitimate, documented use case here —
  the backend runs in private subnets specifically to support VPC-internal
  MCP servers and A2A agents, and HTTP (not just HTTPS) is a supported
  scheme for local/internal deployments. These guards therefore allow
  private (RFC 1918/RFC 4193) addresses through, but still always block the
  cloud metadata address, loopback, link-local, multicast, reserved, and
  unspecified addresses, since none of those are legitimate MCP/A2A targets.

Both levels resolve the hostname once and pin the connection to the
validated IP so a second DNS lookup at connect time can't rebind the
hostname to a different, disallowed address after the check has passed
(DNS rebinding). ``guarded_get``/``guarded_post`` additionally re-validate
every redirect hop before following it, since an initial target can pass
validation and then redirect to a disallowed address.
"""
import ipaddress
import logging
import socket
import threading
import time
import urllib.parse

import httpx

from app.services.redaction import CallerSafeError

logger = logging.getLogger(__name__)

# Maximum number of redirect hops guarded_get/guarded_post will follow,
# re-validating the target at each hop.
_MAX_REDIRECTS = 5


class SSRFBlockedError(CallerSafeError, ValueError):
    """Raised when a URL is blocked by outbound SSRF protections.

    The message reaches API callers (a URL an admin is configuring is refused
    with it), so it names the host and the kind of refusal but never the
    address the host resolved to: that would let anyone who can submit a URL
    map internal DNS. The resolved address is logged instead.
    """


# "This network" — 0.0.0.0/8. Only 0.0.0.0 itself is `is_unspecified`, so the
# rest of the block used to pass the always-disallowed check while Linux
# treats connect() to any 0.0.0.0/8 address as local. That made
# http://0.0.0.1:<port>/ a working alias for a loopback listener.
_THIS_NETWORK_V4 = ipaddress.ip_network("0.0.0.0/8")

# The IPv6 instance metadata address. It is a unique-local address, so it is
# only `is_private` — which the permissive guard level deliberately allows, for
# VPC-internal MCP servers. It has to be named explicitly, the same way
# 169.254.169.254 is covered by is_link_local.
_IMDS_V6 = ipaddress.ip_address("fd00:ec2::254")

# NAT64 prefixes — the well-known 64:ff9b::/96 (RFC 6052) and the local-use
# 64:ff9b:1::/48 (RFC 8215). A NAT64 gateway (e.g. an AWS NAT gateway with
# DNS64) translates these to the embedded IPv4 address, so they are an IPv6
# spelling of arbitrary IPv4 targets, including private and metadata ones.
# Both happen to sit inside ::/8 and so are already `is_reserved` in Python,
# but that is incidental; they are named here so the block doesn't depend on
# it. Note 64:ff9b::/96 is `is_global`, so an `is_global` check alone would
# let it through — which is why the explicit list stays.
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _is_always_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ip must never be reachable, regardless of guard level.

    Covers both cloud metadata addresses (IPv4 link-local and the IPv6
    unique-local one), loopback, other link-local addresses, multicast,
    reserved, unspecified, and the whole of 0.0.0.0/8 — none of which are
    legitimate targets for either OAuth infrastructure or a user-configured
    MCP server / A2A agent.

    Deliberately not `is_private`: RFC 1918 and ULA addresses are legitimate
    targets at the permissive guard level, since the backend runs in private
    subnets specifically to reach VPC-internal MCP servers and A2A agents.
    That is why each locally-routable range that is *not* a valid target has
    to be named here rather than caught by a blanket private check.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _THIS_NETWORK_V4:
        return True
    if ip == _IMDS_V6:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and any(ip in net for net in _NAT64_NETWORKS):
        return True
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ip is not a routable public address (strict/public-only mode).

    ``not is_global`` catches special-purpose ranges that are neither
    ``is_private`` nor in the explicit list — notably 100.64.0.0/10 (RFC 6598
    shared address space, used for carrier-grade NAT and as a VPC secondary
    CIDR), which the previous ``is_private``-only predicate let through. The
    explicit always-disallowed list is kept alongside it, because some ranges
    that must stay blocked (NAT64's 64:ff9b::/96) are ``is_global``.

    The permissive level (``allow_private``) deliberately still allows
    100.64.0.0/10: it is a legitimate VPC-internal range for MCP servers and
    A2A agents in the same way RFC 1918 is.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_private or not ip.is_global or _is_always_disallowed_ip(ip)


def _resolve_and_validate(hostname: str, *, allow_private: bool = False) -> str:
    """Resolve hostname and return a single validated IP to connect to.

    Raises SSRFBlockedError if resolution fails, or if any resolved address
    is disallowed for the requested guard level (always-disallowed
    addresses are rejected regardless of ``allow_private``). Returning one
    pinned address (rather than letting the HTTP client re-resolve at
    connect time) prevents DNS-rebinding between the check and the actual
    connection.
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        logger.info("SSRF guard: DNS resolution failed for %r: %s", hostname, e)
        raise SSRFBlockedError(f"DNS resolution failed for {hostname!r}") from None

    resolved_ips = {info[4][0] for info in infos}
    if not resolved_ips:
        raise SSRFBlockedError(f"No addresses resolved for {hostname!r}")

    is_disallowed = _is_always_disallowed_ip if allow_private else _is_disallowed_ip
    for ip_str in resolved_ips:
        ip = ipaddress.ip_address(ip_str)
        if is_disallowed(ip):
            logger.warning("SSRF guard: %r resolves to disallowed address %s", hostname, ip_str)
            raise SSRFBlockedError(f"{hostname!r} resolves to a disallowed address")

    return next(iter(resolved_ips))


def _validate_url(
    url: str,
    *,
    require_https: bool,
    allow_private: bool,
    https_for_public: bool = False,
) -> tuple[urllib.parse.ParseResult, str]:
    """Validate a URL's scheme and resolved address; return (parsed, pinned_ip).

    ``https_for_public`` allows plain http only when the pinned address is not
    globally routable (a VPC-internal target). It is checked against the
    address the request will actually connect to, so a name that resolves
    privately at save time and publicly later still can't carry a credential
    over plain http to the internet.
    """
    parsed = urllib.parse.urlparse(url)
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if parsed.scheme not in allowed_schemes:
        raise SSRFBlockedError(f"Disallowed URL scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise SSRFBlockedError(f"URL has no hostname: {url!r}")

    validated_ip = _resolve_and_validate(parsed.hostname, allow_private=allow_private)
    if https_for_public and parsed.scheme == "http" and ipaddress.ip_address(validated_ip).is_global:
        logger.warning("SSRF guard: plain http to %r refused; it resolves to public address %s",
                       parsed.hostname, validated_ip)
        raise SSRFBlockedError(
            f"{parsed.hostname!r} resolves to a public address; plain http is only "
            "allowed to private addresses"
        )
    return parsed, validated_ip


def validate_connection_url(url: str, *, https_for_public: bool = False) -> None:
    """Check a connection-sink URL at the permissive level without fetching it.

    For validating a URL when it is saved, so a bad target is rejected up
    front instead of only failing at request time. Applies exactly the checks
    ``guarded_get``/``guarded_post`` apply before connecting (scheme, hostname,
    resolved address), so a URL that passes here is one the guarded calls will
    attempt. It is not a substitute for them: DNS can change between the save
    and the request, so the request-time check is the one that counts.

    Raises SSRFBlockedError if the URL is not an allowed target.
    """
    _validate_url(url, require_https=False, allow_private=True, https_for_public=https_for_public)


def _build_pinned_request(
    method: str,
    parsed: urllib.parse.ParseResult,
    validated_ip: str,
    *,
    data: dict | None = None,
    json: dict | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Request:
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port or default_port
    is_ipv6 = ":" in validated_ip
    pinned_host = f"[{validated_ip}]" if is_ipv6 else validated_ip
    pinned_netloc = f"{pinned_host}:{port}"
    pinned_url = parsed._replace(netloc=pinned_netloc).geturl()

    request_headers = dict(headers or {})
    request_headers.setdefault("Host", parsed.hostname)

    extensions = {"sni_hostname": parsed.hostname} if parsed.scheme == "https" else {}
    return httpx.Request(
        method,
        pinned_url,
        data=data,
        json=json,
        headers=request_headers,
        extensions=extensions,
    )


def _safe_request(
    method: str,
    url: str,
    *,
    data: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
) -> httpx.Response:
    """Strict, public-only guarded request. Used by safe_get/safe_post."""
    parsed, validated_ip = _validate_url(url, require_https=True, allow_private=False)
    request = _build_pinned_request(method, parsed, validated_ip, data=data, headers=headers)
    with httpx.Client(timeout=timeout) as client:
        return client.send(request)


def safe_get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 10) -> httpx.Response:
    """SSRF-guarded GET, public addresses only. Use for well-known/OIDC discovery documents."""
    return _safe_request("GET", url, headers=headers, timeout=timeout)


def safe_post(
    url: str,
    *,
    data: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
) -> httpx.Response:
    """SSRF-guarded POST, public addresses only. Use for token endpoints discovered from a well-known document."""
    return _safe_request("POST", url, data=data, headers=headers, timeout=timeout)


def _guarded_request(
    method: str,
    url: str,
    *,
    json: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
    follow_redirects: bool = True,
    https_for_public: bool = False,
) -> httpx.Response:
    """Permissive guarded request for MCP/A2A connection targets.

    Allows private (RFC 1918/RFC 4193) addresses and both http/https, but
    always blocks cloud metadata, loopback, link-local, multicast, reserved,
    and unspecified addresses. Each redirect hop is independently validated
    before being followed — the initial target passing validation does not
    grant a later redirect target a pass.
    """
    current_url = url
    with httpx.Client(timeout=timeout) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            parsed, validated_ip = _validate_url(
                current_url, require_https=False, allow_private=True, https_for_public=https_for_public,
            )
            request = _build_pinned_request(
                method, parsed, validated_ip,
                json=json,
                headers=headers,
            )
            resp = client.send(request)
            if not follow_redirects or not resp.is_redirect:
                return resp
            location = resp.headers.get("location")
            if not location:
                return resp
            current_url = str(httpx.URL(current_url).join(location))
        raise SSRFBlockedError(f"Exceeded maximum redirect count ({_MAX_REDIRECTS}) fetching {url!r}")


def guarded_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
    follow_redirects: bool = True,
    https_for_public: bool = False,
) -> httpx.Response:
    """SSRF-guarded GET for MCP/A2A connection targets (private addresses allowed).

    Use for MCP server endpoint_url and A2A agent base_url calls — these
    legitimately reach VPC-internal addresses, unlike OAuth infrastructure.
    """
    return _guarded_request(
        "GET", url, headers=headers, timeout=timeout,
        follow_redirects=follow_redirects, https_for_public=https_for_public,
    )


def guarded_post(
    url: str,
    *,
    json: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
    follow_redirects: bool = True,
    https_for_public: bool = False,
) -> httpx.Response:
    """SSRF-guarded POST for MCP/A2A connection targets (private addresses allowed)."""
    return _guarded_request(
        "POST", url, json=json, headers=headers, timeout=timeout,
        follow_redirects=follow_redirects, https_for_public=https_for_public,
    )


# Token endpoint hosts named by admin-registered authorizer discovery
# documents, keyed by discovery URL. Only successful lookups are cached; a
# failed fetch is retried on the next call and contributes nothing meanwhile.
_TOKEN_HOST_CACHE_TTL_SECONDS = 3600
_token_host_cache: dict[str, tuple[str, float]] = {}
_token_host_cache_lock = threading.Lock()


def _authorizer_token_endpoint_host(discovery_url: str) -> str | None:
    """Return the token endpoint host an authorizer's discovery document names.

    Only called for ``AuthorizerConfig.discovery_url`` values, which only a
    ``security:write`` admin can set. Fails closed: if the document can't be
    fetched, or its token endpoint isn't HTTPS, the result is None and no
    host is added.
    """
    now = time.monotonic()
    with _token_host_cache_lock:
        cached = _token_host_cache.get(discovery_url)
        if cached and cached[1] > now:
            return cached[0]
    try:
        resp = safe_get(discovery_url, timeout=10)
        resp.raise_for_status()
        token_endpoint = resp.json().get("token_endpoint")
    except Exception as e:
        logger.warning("Could not read token endpoint from authorizer discovery %s: %s", discovery_url, e)
        return None
    if not isinstance(token_endpoint, str):
        return None
    parsed = urllib.parse.urlparse(token_endpoint)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    with _token_host_cache_lock:
        _token_host_cache[discovery_url] = (host, now + _TOKEN_HOST_CACHE_TTL_SECONDS)
    return host


def get_trusted_oauth_hosts() -> set[str]:
    """Hostnames of OAuth2/OIDC providers this deployment has explicitly configured.

    ``safe_get``/``safe_post`` guarantee an OAuth2 well-known/token-endpoint
    fetch can't reach an internal or metadata address, but on their own they
    still allow *any* public HTTPS host. That's exactly the gap client-
    credentials (M2M) and on-behalf-of (OBO) token exchange can't tolerate:
    the well-known URL is supplied by whoever holds ``mcp:write``/
    ``a2a:write`` — a delegated-admin scope, not the platform's top trust
    level — and the discovery document it returns is equally attacker-
    influenced. Sending the resource's own ``client_secret`` (M2M) or, worse,
    the calling user's real access token (OBO) to whatever ``token_endpoint``
    that document names would hand either straight to an attacker-chosen
    public server.

    The resolved token endpoint must therefore also match a host this
    deployment already trusts as an identity provider: the platform's own
    federated-login IdP(s) (``IdentityProvider.issuer_url``) or one of the
    authorizers a ``security:write`` admin has registered
    (``AuthorizerConfig.discovery_url``). Both are populated only through
    admin UI flows gated by a higher-trust scope than ``mcp:write``/
    ``a2a:write``, so a resource admin alone can no longer redirect a token
    exchange to infrastructure they control. Registering a brand-new
    downstream IdP for a single MCP server/A2A agent now requires first
    adding it as an Authorizer config (Security tab) — a deliberate one-time
    step, not a regression: see SECURITY.md / SPECIFICATIONS.md.

    Each of those trusted sources contributes its token endpoint host as
    well as its discovery/issuer host, because some providers serve the two
    from different hosts. Cognito publishes discovery on the regional,
    multi-tenant ``cognito-idp.<region>.amazonaws.com`` host but serves
    ``/oauth2/token`` from the pool's own domain
    (``<prefix>.auth.<region>.amazoncognito.com``), so trusting only the
    discovery host rejects every Cognito token exchange. The token endpoint
    hosts come from the IdP row's stored ``token_endpoint`` and from the
    discovery document of each admin-registered authorizer, so the trust
    anchor is unchanged: a resource admin's own well-known URL never adds a
    host. Hosts are compared exactly, so trusting one pool's domain does not
    trust another pool's domain.
    """
    from app.db import SessionLocal
    from app.models.authorizer_config import AuthorizerConfig
    from app.models.identity_provider import IdentityProvider

    hosts: set[str] = set()
    try:
        db = SessionLocal()
        try:
            for issuer_url, token_endpoint in db.query(
                IdentityProvider.issuer_url, IdentityProvider.token_endpoint
            ).all():
                for url in (issuer_url, token_endpoint):
                    host = urllib.parse.urlparse(url or "").hostname
                    if host:
                        hosts.add(host.lower())
            discovery_urls = [
                url for (url,) in db.query(AuthorizerConfig.discovery_url).all() if url
            ]
        finally:
            db.close()
        for discovery_url in discovery_urls:
            host = urllib.parse.urlparse(discovery_url).hostname
            if host:
                hosts.add(host.lower())
            token_host = _authorizer_token_endpoint_host(discovery_url)
            if token_host:
                hosts.add(token_host)
    except Exception:
        # Fail closed, not crashed: if the trust set can't be determined
        # (e.g. a transient DB error), treat it as empty rather than letting
        # an OAuth2 token exchange proceed unchecked or the request 500.
        logger.exception("Failed to load trusted OAuth host set; treating as empty (fail closed)")
        return set()
    return hosts


def is_trusted_oauth_host(url: str, trusted_hosts: set[str]) -> bool:
    """Return True if url's hostname is (case-insensitively) in trusted_hosts."""
    host = urllib.parse.urlparse(url).hostname
    return bool(host) and host.lower() in trusted_hosts
