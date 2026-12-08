"""Constrained public collection using original Scrapling fetch and adaptive selectors."""
import argparse
from contextlib import closing
from http.client import HTTPSConnection, HTTPException
from importlib.metadata import version
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sys
from urllib.parse import urljoin, urlsplit

from antos_integrations import IntegrationBlocked, SCRAPLING


LIMIT = 1_000_000
AGENT = 'ANTOS research/6.3.2'
SELECTOR = re.compile(r'[A-Za-z0-9 _#.:>+~(),=\-*\[\]"\']{1,120}')


def checked_url(value, host=None):
    if not isinstance(value, str) or len(value) > 700 or not value.isascii() or any(ord(x) < 33 for x in value):
        raise ValueError('Expected a bounded public URL')
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or parsed.port not in (None, 443) or not parsed.hostname or parsed.username
            or parsed.password is not None or parsed.fragment or not re.fullmatch(r'[a-z0-9][a-z0-9.-]+\.[a-z]{2,}', parsed.hostname)
            or host is not None and parsed.hostname != host):
        raise ValueError('Only approved HTTPS origin is allowed')
    if '\\' in value or re.search(r'(?i)(token=|auth=|password=|secret=|key=|signature=|sk-or-|nvapi)', parsed.query):
        raise ValueError('Credential-bearing or ambiguous URL')
    return parsed


def ensure_public(host):
    addresses = {ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ValueError('Only publicly resolvable hosts are allowed')
    return min(addresses, key=lambda address: (address.version, int(address)))


def schema(raw):
    if not isinstance(raw, dict) or set(raw) - {'url', 'selector', 'next_selector', 'max_pages', 'render', 'adaptive'}:
        raise ValueError('Invalid public page input')
    parsed = checked_url(raw.get('url'))
    selectors = [raw.get('selector'), *([raw['next_selector']] if 'next_selector' in raw else [])]
    if not all(isinstance(value, str) and SELECTOR.fullmatch(value) for value in selectors):
        raise ValueError('Expected bounded CSS selectors for the items and next link')
    limit = raw.get('max_pages', 1)
    if type(limit) is not int or not 1 <= limit <= 5 or limit > 1 and len(selectors) != 2:
        raise ValueError('Use one to five pages with an explicit pagination selector')
    if raw.get('render', 'auto') not in {'auto', 'static', 'browser'} or type(raw.get('adaptive', False)) is not bool:
        raise ValueError('Invalid rendering or adaptation policy')
    return parsed.hostname


def static(url, address=None):
    from curl_cffi import CurlOpt
    from scrapling.fetchers import FetcherSession
    host = checked_url(url).hostname
    address = address or ensure_public(host)
    target = f'[{address}]' if address.version == 6 else str(address)
    size = 0
    chunks = []

    def count(data):
        nonlocal size
        size += len(data)
        if size > LIMIT:
            raise IntegrationBlocked('scrapling_response_limit')
        chunks.append(data)

    with FetcherSession(stealthy_headers=False, impersonate=None, follow_redirects=False, retries=0, timeout=18,
                        headers={'User-Agent': AGENT, 'Accept': 'text/html'}) as session:
        # Scrapling 0.5.3 exposes custom curl settings on its underlying session,
        # rather than accepting them as per-request options.
        curl_session = session._curl_session
        curl_session.trust_env = False
        curl_session.curl_options.update({CurlOpt.RESOLVE: [f'{host}:443:{target}'.encode('ascii')],
                                          CurlOpt.PROXY: b'', CurlOpt.NOPROXY: b'*'})
        page = session.get(url, content_callback=count)
    if page.status != 200 or len(page.body) > LIMIT or 'html' not in page.headers.get('content-type', '').casefold():
        raise IntegrationBlocked('scrapling_page_unavailable', http_status=page.status)
    return b''.join(chunks) if chunks else page.body


def browser_resource(url, host, address):
    parsed = checked_url(url, host)
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    # Pin the TCP destination while HTTPSConnection still verifies the original TLS hostname.
    with closing(HTTPSConnection(host, port=443, timeout=8)) as connection:
        connection._create_connection = lambda _, timeout, source_address: socket.create_connection(
            (str(address), 443), timeout, source_address)
        connection.request('GET', path, headers={'User-Agent': AGENT, 'Accept-Encoding': 'identity'})
        with closing(connection.getresponse()) as response:
            if response.status != 200 or response.headers.get('Content-Encoding', 'identity').casefold() != 'identity':
                raise ValueError('Browser subresource must be HTTP 200 without redirects or encoding')
            content = response.read(LIMIT + 1)
            if len(content) > LIMIT:
                raise ValueError('Browser subresource exceeds size limit')
            headers = {k.lower(): v for k, v in response.getheaders()
                       if k.lower() in {'content-type', 'content-language', 'cache-control', 'x-content-type-options'}}
            return headers, content


def rendered(url, host, address):
    # Current Scrapling uses its stealth backend for dynamic fetches. Use standard
    # Playwright for rendering and retain the original Scrapling extraction engine.
    from playwright.sync_api import Error, sync_playwright
    with sync_playwright() as driver:
        configured = os.environ.get('ANTOS_BROWSER_EXECUTABLE')
        if configured and (not Path(configured).is_absolute() or not Path(configured).is_file()):
            raise IntegrationBlocked('public_browser_path_invalid')
        options = {'args': ['--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND',
                            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']}
        if configured:
            options['executable_path'] = configured
        try:
            browser = driver.chromium.launch(headless=True, **options)
        except Error as error:
            try:
                browser = driver.chromium.launch(channel='chrome', headless=True, args=options['args'])
            except Error:
                raise IntegrationBlocked('public_browser_unavailable') from error
        with browser:
            context = browser.new_context(service_workers='block', user_agent=AGENT)
            if not hasattr(context, 'route_web_socket'):
                raise IntegrationBlocked('playwright_websocket_guard_unavailable')
            context.route_web_socket('**/*', lambda ws: ws.close())
            requests = 0

            def same_origin(route):
                nonlocal requests
                try:
                    checked_url(route.request.url, host)
                    if route.request.method != 'GET' or requests >= 36 or route.request.resource_type in {'image', 'media', 'font'}:
                        route.abort()
                        return
                    requests += 1
                    headers, body = browser_resource(route.request.url, host, address)
                    route.fulfill(status=200, headers=headers, body=body)
                except (ValueError, Error, OSError, HTTPException):
                    route.abort()

            context.route('**/*', same_origin)
            page = context.new_page()
            response = page.goto(url, wait_until='networkidle', timeout=18_000)
            if response is None or response.status != 200:
                raise IntegrationBlocked('scrapling_render_failed')
            data = page.content().encode('utf-8')
            if len(data) > LIMIT:
                raise IntegrationBlocked('scrapling_response_limit')
            return data


def collect(spec, storage, *, approved=False):
    if not approved:
        raise ValueError('Approve this exact public URL before collecting')
    from scrapling import Selector
    if version('scrapling') != SCRAPLING:
        raise IntegrationBlocked('scrapling_version_mismatch')
    host = schema(spec)
    address = ensure_public(host)
    limit = spec.get('max_pages', 1)
    preference = spec.get('render', 'auto')
    adaptive = spec.get('adaptive', False)
    url = spec['url']
    selected = spec['selector']
    pages, visited = [], set()
    for _ in range(limit):
        if url in visited:
            break
        visited.add(url)
        mode = 'browser' if preference == 'browser' else 'static'
        for attempt in range(2):
            body = rendered(url, host, address) if mode == 'browser' else static(url, address)
            page = Selector(content=body, url=url, adaptive=adaptive, storage_args={'storage_file': str(storage), 'url': url})
            exact = page.css(selected)
            items = page.css(selected, adaptive=True, auto_save=True, identifier=selected) if adaptive else exact
            if items or mode == 'browser' or preference != 'auto':
                break
            mode = 'browser'
        texts = []
        usable = 6_800
        for match in items[:90]:
            clean = ' '.join(match.get_all_text().split())[:800]
            size = len(clean.encode('utf-8'))
            if size > usable:
                break
            if size:
                texts.append(clean)
                usable -= size
        if not any(texts):
            raise IntegrationBlocked('scrapling_selectors_empty')
        pages.append({'url': url, 'rendering': mode, 'adaptive_relocation': bool(items and not exact),
                      'items': texts})
        if not spec.get('next_selector'):
            break
        link = page.css(spec['next_selector']).get()
        if len(pages) >= limit or not link:
            break
        url = urljoin(url, link)
        checked_url(url, host)
    return {'provider': 'Scrapling', 'package_version': SCRAPLING, 'pages': pages,
            'item_count': sum(len(page['items']) for page in pages)}


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec', type=Path)
    parser.add_argument('--storage', type=Path, required=True)
    parser.add_argument('--public-url', action='store_true')
    args = parser.parse_args()
    value = json.loads(args.spec.read_bytes())
    print(json.dumps(collect(value, args.storage, approved=args.public_url), ensure_ascii=True))


if __name__ == '__main__':
    try:
        cli()
    except IntegrationBlocked as error:
        print(json.dumps({'blocked': error.reason} | error.details), file=sys.stderr)
        sys.exit(2)
