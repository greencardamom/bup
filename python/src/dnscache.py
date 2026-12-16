# -*- coding: utf-8 -*-
#
# Per-worker DNS cache for every outbound connection bup makes: the Wikipedia
# API (requests), meta.wikimedia.org (mwoauth) and ToolsDB (PyMySQL). It wraps
# socket.getaddrinfo, so all three libraries use it without changes.
#
# Why: since 2026-12-11 the Toolforge resolver often hangs ~10s (and sometimes
# fails) - seen by TSS (acre:~/repos/gh/tss/python/src/db.py), which caches
# ToolsDB's address the same way. bup also looks names up through the pod's
# ndots:5 search list, so one lookup of en.wikipedia.org is five queries.
#
#   - first lookup of a name in a worker: resolve inline (no answer yet)
#   - answer younger than TTL: return it, no lookup
#   - answer older than TTL: still return it, and re-resolve AFTER the response
#     has gone to the client (response.call_on_close) - nobody waits. uwsgi here
#     runs without --enable-threads, so a background thread is not an option.
#     Outside a request (verify.py, CLI) the refresh is done inline.
#   - lookup fails: keep the last good answer
#   - forget(host): drop a name, so the next connection resolves it inline -
#     callers use it when connecting to the cached address fails.

import socket
import time

TTL = 600.0          # seconds before a cached answer is re-resolved (after the response)

_real_getaddrinfo = socket.getaddrinfo
_cache = {}          # (host, port, family, type, proto, flags) -> [infos, resolved_at]
_installed = False


def _is_literal(host):
    """True for an IP address (or no host): nothing to look up."""
    if not host:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(fam, host)
            return True
        except (OSError, ValueError):
            pass
    return False


def _refresh(key):
    try:
        _cache[key] = [_real_getaddrinfo(*key), time.monotonic()]
    except OSError:
        if key in _cache:
            _cache[key][1] = time.monotonic()   # keep the last good answer; retry after TTL


def _schedule_refresh(key):
    try:
        from flask import after_this_request, g, has_request_context
    except ImportError:
        has_request_context = lambda: False
    if not has_request_context():
        _refresh(key)
        return
    pending = g.setdefault("_dns_refresh", set())
    if key in pending:
        return
    pending.add(key)
    if len(pending) == 1:
        @after_this_request
        def _after(resp):
            def _run():
                for k in list(pending):
                    _refresh(k)
            resp.call_on_close(_run)
            return resp


def _getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if _is_literal(host):
        return _real_getaddrinfo(host, port, family, type, proto, flags)
    key = (host, port, family, type, proto, flags)
    hit = _cache.get(key)
    if hit is None:
        infos = _real_getaddrinfo(*key)          # raises on failure: nothing to fall back to
        _cache[key] = [infos, time.monotonic()]
        return infos
    if time.monotonic() - hit[1] > TTL:
        hit[1] = time.monotonic()                # one refresh per TTL, not one per request
        _schedule_refresh(key)
    return hit[0]


def forget(host):
    """Drop every cached answer for `host` (connecting to it failed)."""
    for key in [k for k in _cache if k[0] == host]:
        del _cache[key]


def install():
    """Route socket.getaddrinfo through the cache (idempotent)."""
    global _installed
    if not _installed:
        socket.getaddrinfo = _getaddrinfo
        _installed = True
