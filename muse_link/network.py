"""Shared environment proxy and CA policy; never load ambient netrc credentials."""
import os
import ssl
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests


def proxy_for(url):
    # Use HTTP scheme selection for both transports, including NO_PROXY rules.
    parts = urlsplit(url)
    scheme = {'ws': 'http', 'wss': 'https'}.get(parts.scheme, parts.scheme)
    http_url = urlunsplit(parts._replace(scheme=scheme))
    return requests.utils.select_proxy(http_url, requests.utils.get_environ_proxies(http_url))


def ca_bundle():
    return (os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE')
            or os.environ.get('SSL_CERT_FILE') or requests.certs.where())


def http_session(url):
    session = requests.Session()
    # trust_env also enables .netrc, which could replace our Bearer authorization.
    # Select only proxy/CA settings explicitly, leaving credentials node-scoped.
    session.trust_env = False
    proxy = proxy_for(url)
    if proxy:
        session.proxies = {'http': proxy, 'https': proxy}
    session.verify = ca_bundle()
    return session


def tls_context():
    bundle = ca_bundle()
    return ssl.create_default_context(**({'capath': bundle} if Path(bundle).is_dir() else {'cafile': bundle}))


def websocket_options(url):
    proxy = proxy_for(url)
    options = {'proxy': proxy}
    if urlsplit(url).scheme == 'wss':
        options['ssl'] = tls_context()
    if proxy and urlsplit(proxy).scheme == 'https':
        options['proxy_ssl'] = tls_context()
    return options
