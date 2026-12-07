"""Retrieve full X Articles through the authenticated, read-only Twitter CLI."""

import math
import multiprocessing
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import json
import html
import re
import ipaddress
import os
import ssl
import socket
import subprocess
import time
import zlib
from threading import BoundedSemaphore
from bs4 import BeautifulSoup, Comment
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
import httpcore
import truststore
from readability import Document
from markdownify import markdownify
from app.feed import cli_python_command
from app.twitter_auth import cli_environment
from app.twitter_cli import CliExecutionError, CliNotFoundError, CliTimeoutError, InvalidCliOutputError


class ArticleLinkError(ValueError):
    pass


class ArticleContentError(ValueError):
    pass


class ArticleImageTimeout(ArticleContentError):
    pass


_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="article-dns")
_DNS_SLOTS = BoundedSemaphore(8)


def _resolve_public_addresses(host: str, port: int, timeout: float) -> tuple[str, ...]:
    deadline = time.monotonic() + timeout
    if timeout <= 0 or not _DNS_SLOTS.acquire(timeout=timeout):
        raise ArticleImageTimeout("Loading this article timed out. Please retry.")
    lookup = _DNS_EXECUTOR.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    lookup.add_done_callback(lambda _: _DNS_SLOTS.release())
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            lookup.cancel()
            raise ArticleImageTimeout("Loading this article timed out. Please retry.")
        results = lookup.result(timeout=remaining)
    except FutureTimeoutError as exc:
        lookup.cancel()
        raise ArticleImageTimeout("Loading this article timed out. Please retry.") from exc
    addresses = {item[4][0] for item in results}
    if not addresses or any(
        not ipaddress.ip_address(address).is_global or ipaddress.ip_address(address).is_multicast
        for address in addresses
    ):
        raise ValueError("URL must resolve only to public addresses")
    return tuple(sorted(addresses))


def _validated_web_url(value: str, timeout: float = 5) -> tuple[str, str, tuple[str, ...]]:
    """Validate a public URL and return the exact addresses the connection must use."""
    try:
        normalized = httpx.URL(value.strip())
        normalized_url = str(normalized.copy_with(fragment=None))
        parsed = urlsplit(normalized_url)
        host = normalized.raw_host.decode("ascii").lower().rstrip(".")
        if (parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password
                or parsed.port not in {None, 80, 443}):
            raise ValueError()
        addresses = _resolve_public_addresses(host, parsed.port or (443 if parsed.scheme == "https" else 80), timeout)
        return normalized_url, host, addresses
    except ArticleContentError:
        raise
    except socket.gaierror as exc:
        if exc.errno == socket.EAI_AGAIN:
            raise ArticleImageTimeout("The publisher could not be reached temporarily. Please retry.") from exc
        raise ArticleLinkError("Enter a public http or https article link.") from None
    except (httpx.InvalidURL, ValueError, TypeError, AttributeError, OSError):
        raise ArticleLinkError("Enter a public http or https article link.") from None


def _web_url(value: str) -> str:
    """Validate a public http or https URL."""
    return _validated_web_url(value)[0]


class _PinnedNetworkBackend(httpcore.NetworkBackend):
    """Connect only to IPs validated for the current request's hostnames."""

    def __init__(self, addresses: dict[str, tuple[str, ...]], deadline: float):
        self.addresses = addresses
        self.backend = httpcore.SyncBackend()
        self.deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        pinned = self.addresses.get(host.lower().rstrip("."))
        if not pinned:
            raise httpcore.ConnectError("No validated address for article host")
        last_error = None
        connect_deadline = self.deadline if timeout is None else min(self.deadline, time.monotonic() + timeout)
        for address in pinned:
            remaining = connect_deadline - time.monotonic()
            reserve = remaining / (len(pinned) - pinned.index(address))
            if remaining <= 0:
                raise httpcore.ConnectTimeout("Article connection timed out") from last_error
            try:
                stream = self.backend.connect_tcp(address, port, min(remaining, reserve), local_address, socket_options)
                return _DeadlineNetworkStream(stream, self.deadline)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError("Unable to connect to article host")

    def sleep(self, seconds):
        return self.backend.sleep(seconds)


class _DeadlineNetworkStream:
    def __init__(self, stream, deadline: float):
        self.stream = stream
        self.deadline = deadline

    def _remaining(self, timeout):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ReadTimeout("Article fetch deadline exceeded")
        return remaining if timeout is None else min(timeout, remaining)

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, timeout=self._remaining(timeout))

    def write(self, buffer, timeout=None):
        return self.stream.write(buffer, timeout=self._remaining(timeout))

    def close(self):
        return self.stream.close()

    def start_tls(self, ssl_context, server_hostname, timeout=None):
        stream = self.stream.start_tls(
            ssl_context, server_hostname, timeout=self._remaining(timeout)
        )
        return _DeadlineNetworkStream(stream, self.deadline)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


def _safe_metadata_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        value.encode("utf-8", "strict")
    except UnicodeEncodeError:
        return ""
    return value


def _visible_html_text(element) -> str:
    """Collect rendered text while preserving block boundaries and inline adjacency."""
    if element is None:
        return ""
    pieces: list[str] = []
    block_tags = {"address", "article", "blockquote", "br", "div", "dl", "dt", "dd", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "ol", "p", "pre", "section", "table", "tr", "ul"}
    def visit(node):
        name = getattr(node, "name", None)
        if isinstance(node, Comment):
            return
        if name is None:
            pieces.append(str(node))
            return
        attrs = getattr(node, "attrs", {})
        style = str(attrs.get("style", "")).replace(" ", "").lower() if isinstance(attrs, dict) else ""
        if ("hidden" in attrs or str(attrs.get("aria-hidden", "")).lower() == "true"
                or "display:none" in style or "visibility:hidden" in style):
            return
        is_block = name.lower() in block_tags
        if is_block:
            pieces.append("\n\n")
        for child in getattr(node, "children", ()):
            visit(child)
        if is_block:
            pieces.append("\n\n")
    visit(element)
    lines = [" ".join(line.split()) for line in "".join(pieces).splitlines()]
    paragraphs = []
    current = []
    for line in lines:
        if line:
            current.append(line)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n\n".join(paragraphs)


def _last_visible_text_node(element):
    if element is None:
        return None
    for node in reversed(element.find_all(string=True)):
        if isinstance(node, Comment) or not str(node).strip():
            continue
        parent = node.parent
        hidden = False
        while parent is not None and getattr(parent, "attrs", None) is not None:
            style = str(parent.get("style", "")).replace(" ", "").lower()
            if (parent.has_attr("hidden") or str(parent.get("aria-hidden", "")).lower() == "true"
                    or "display:none" in style or "visibility:hidden" in style):
                hidden = True
                break
            parent = parent.parent
        if not hidden:
            return node
    return None


def _structured_prefix_end(source: str, prefix: str) -> int | None:
    """Match a whitespace-normalized prefix in one pass with constant extra space."""
    target = " ".join(prefix.split())
    if not target:
        return None
    target_index = 0
    in_space = False
    for source_index, character in enumerate(source):
        if character.isspace():
            if in_space:
                continue
            character = " "
            in_space = True
        else:
            in_space = False
        if target_index >= len(target) or character != target[target_index]:
            return None
        target_index += 1
        if target_index == len(target):
            return source_index + 1
    return None


def _escape_plain_markdown(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|>=~])", r"\\\1", value)

def _structured_article(html: bytes | str, source_url: str = ""):
    """Use publisher Article JSON-LD only when it describes the fetched page."""
    soup = BeautifulSoup(html, "html.parser")
    found = []

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            kind = value.get("@type", "")
            types = kind if isinstance(kind, list) else [kind]
            if any(str(item).lower() in {"article", "newsarticle", "blogposting", "report"} for item in types):
                body = value.get("articleBody")
                body = _safe_metadata_text(body)
                if len(body.strip()) > 200:
                    author = value.get("author") or {}
                    if isinstance(author, list):
                        author = author[0] if author else {}
                    author_name = _safe_metadata_text(author.get("name", "") if isinstance(author, dict) else str(author))
                    headline = _safe_metadata_text(value.get("headline") or value.get("name") or "")
                    published = _safe_metadata_text(value.get("datePublished") or "")
                    page_ref = value.get("url") or value.get("mainEntityOfPage") or value.get("@id") or ""
                    if isinstance(page_ref, dict):
                        page_ref = page_ref.get("@id") or page_ref.get("url") or ""
                    found.append((headline, body.strip(), author_name, published, str(page_ref)))
            for item in value.values():
                visit(item)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            visit(json.loads(script.string or script.get_text()))
        except (ValueError, TypeError, RecursionError):
            continue
    if not found:
        return "", "", "", ""
    def page_key(value):
        try:
            parsed = urlsplit(urljoin(source_url, value) if value else value)
            query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                     if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid", "mc_cid", "mc_eid"}]
            grouped = {}
            for key, item in query:
                grouped.setdefault(key, []).append(item)
            ordered_query = tuple(sorted((key, tuple(values)) for key, values in grouped.items()))
            return (parsed.scheme.lower(), (parsed.hostname or "").lower().rstrip("."), parsed.port or (443 if parsed.scheme == "https" else 80), parsed.path.rstrip("/") or "/", ordered_query)
        except ValueError:
            return None
    requested = page_key(source_url)
    if len(found) == 1 and found[0][4] and requested and page_key(found[0][4]) == requested:
        return found[0][:4]
    matching = [entry for entry in found if requested and page_key(entry[4]) == requested]
    return matching[0][:4] if len(matching) == 1 else ("", "", "", "")


def _read_bounded_response(response, deadline: float, max_size: int = 5_000_000) -> bytes:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding in {"", "identity"}:
        decoder = None
    elif encoding == "gzip":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decoder = None
    else:
        raise ArticleContentError("This article page uses an unsupported compression format.")

    if encoding == "deflate":
        wire_chunks, wire_size = [], 0
        for raw in response.iter_raw():
            if time.monotonic() >= deadline:
                raise ArticleImageTimeout("Loading this article timed out. Please retry.")
            wire_size += len(raw)
            if wire_size > max_size:
                raise ArticleContentError("This article page is too large to load.")
            wire_chunks.append(raw)
        wire = b"".join(wire_chunks)
        for window_bits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decoder = zlib.decompressobj(window_bits)
                output = decoder.decompress(wire, max_size + 1)
                if len(output) > max_size:
                    raise ArticleContentError("This article page is too large to load.")
                if decoder.unconsumed_tail:
                    raise ArticleContentError("This article page is too large to load.")
                output += decoder.flush(max_size - len(output) + 1)
                if len(output) > max_size:
                    raise ArticleContentError("This article page is too large to load.")
                if decoder.eof and not decoder.unused_data:
                    return output
            except zlib.error:
                continue
        raise ArticleContentError("This article page has invalid compressed content.")

    chunks, size, wire_size = [], 0, 0

    def keep(chunk: bytes):
        nonlocal size
        size += len(chunk)
        if size > max_size:
            raise ArticleContentError("This article page is too large to load.")
        chunks.append(chunk)

    for raw in response.iter_raw():
        if time.monotonic() >= deadline:
            raise ArticleImageTimeout("Loading this article timed out. Please retry.")
        wire_size += len(raw)
        if wire_size > max_size:
            raise ArticleContentError("This article page is too large to load.")
        if decoder is None:
            keep(raw)
            continue
        if encoding == "gzip" and decoder.eof:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        pending = raw
        while pending:
            if time.monotonic() >= deadline:
                raise ArticleImageTimeout("Loading this article timed out. Please retry.")
            decoded = decoder.decompress(pending, max_size - size + 1)
            keep(decoded)
            if encoding == "gzip" and decoder.eof:
                pending = decoder.unused_data
                if pending:
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    continue
                break
            next_pending = decoder.unconsumed_tail
            if next_pending == pending and not decoded:
                raise ArticleContentError("This article page has invalid compressed content.")
            pending = next_pending
    if decoder is not None and not decoder.eof:
        raise ArticleContentError("This article page has invalid compressed content.")
    return b"".join(chunks)


_HTTPCORE_ERRORS = (
    httpcore.ConnectError, httpcore.ConnectTimeout, httpcore.LocalProtocolError,
    httpcore.NetworkError, httpcore.PoolTimeout, httpcore.ProtocolError,
    httpcore.ProxyError, httpcore.ReadError, httpcore.ReadTimeout,
    httpcore.RemoteProtocolError, httpcore.WriteError, httpcore.WriteTimeout,
)


def _translate_core_error(exc: Exception, request: httpx.Request):
    error_type = getattr(httpx, type(exc).__name__, httpx.RequestError)
    if not isinstance(error_type, type) or not issubclass(error_type, httpx.RequestError):
        error_type = httpx.RequestError
    return error_type(str(exc), request=request)


class _CoreResponseStream(httpx.SyncByteStream):
    def __init__(self, response, request: httpx.Request):
        self.response = response
        self.request = request

    def __iter__(self):
        try:
            yield from self.response.iter_stream()
        except _HTTPCORE_ERRORS as exc:
            raise _translate_core_error(exc, self.request) from exc
        finally:
            self.response.close()

    def close(self):
        self.response.close()


class _PinnedHTTPTransport(httpx.BaseTransport):
    def __init__(self, addresses: dict[str, tuple[str, ...]], deadline: float):
        self.pool = httpcore.ConnectionPool(
            ssl_context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            network_backend=_PinnedNetworkBackend(addresses, deadline),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        core_request = httpcore.Request(
            method=request.method,
            url=str(request.url),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            core_response = self.pool.handle_request(core_request)
        except _HTTPCORE_ERRORS as exc:
            raise _translate_core_error(exc, request) from exc
        return httpx.Response(
            status_code=core_response.status,
            headers=core_response.headers,
            stream=_CoreResponseStream(core_response, request),
            extensions=core_response.extensions,
            request=request,
        )

    def close(self):
        self.pool.close()


def _article_http_client(addresses: dict[str, tuple[str, ...]], deadline: float, headers: dict[str, str]):
    transport = _PinnedHTTPTransport(addresses, deadline)
    return httpx.Client(transport=transport, timeout=httpx.Timeout(15, connect=5), headers=headers)


def fetch_web_article(value: str):
    """Fetch and extract a public web article, following only validated redirects."""
    deadline = time.monotonic() + 30
    url, host, addresses = _validated_web_url(value, timeout=deadline - time.monotonic())
    pinned_addresses = {host: addresses}
    try:
        # Some publisher CDNs reject explicitly identified bots with a 403.
        # Use ordinary browser request headers, then still extract only the main article.
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.9",
        }
        with _article_http_client(pinned_addresses, deadline, headers) as client:
            for _ in range(6):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ArticleImageTimeout("Loading this article image timed out.")
                with client.stream(
                    "GET", url, follow_redirects=False,
                    timeout=httpx.Timeout(min(15, remaining), connect=min(5, remaining)),
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ArticleContentError("This page redirected without a destination.")
                        url, host, addresses = _validated_web_url(
                            urljoin(url, location), timeout=deadline - time.monotonic()
                        )
                        pinned_addresses[host] = addresses
                        try:
                            tweet_id, source_url = parse_article_link(url)
                        except ArticleLinkError:
                            pass
                        else:
                            try:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0: raise ArticleImageTimeout("Loading this article timed out. Please retry.")
                                return normalize_article(_read_article(tweet_id, timeout=remaining), source_url)
                            except (CliExecutionError, InvalidCliOutputError) as exc:
                                raise ArticleContentError("The X client could not retrieve this article. Confirm the saved X account can access the original post, then retry.") from exc
                        continue
                    response.raise_for_status()
                    if "html" not in response.headers.get("content-type", "").lower():
                        raise ArticleContentError("That link did not return an HTML article page.")
                    page = _read_bounded_response(response, deadline)
                    if not page.strip():
                        raise ArticleContentError("The publisher returned an empty article page.")
                    charset_match = re.search(r"\bcharset\s*=\s*[\"']?([^;\s\"']+)", response.headers.get("content-type", ""), re.IGNORECASE)
                    if charset_match:
                        try:
                            page = page.decode(charset_match.group(1), errors="replace")
                        except LookupError:
                            page = page.decode("utf-8", errors="replace")
                    document = Document(page, url=url)
                    if time.monotonic() >= deadline:
                        raise ArticleImageTimeout("Loading this article timed out. Please retry.")
                    structured_title, structured_body, author_name, published_at = _structured_article(page, url)
                    if time.monotonic() >= deadline:
                        raise ArticleImageTimeout("Loading this article timed out. Please retry.")
                    title = html.unescape(structured_title.strip()) if isinstance(structured_title, str) and structured_title.strip() else document.title().strip()
                    soup = BeautifulSoup(page, "html.parser")
                    article_base_url = url
                    base_tag = soup.find("base", href=True)
                    if base_tag:
                        try:
                            proposed_base = urljoin(url, str(base_tag["href"]))
                            parsed_base = urlsplit(proposed_base)
                            if parsed_base.scheme in {"http", "https"} and parsed_base.hostname and not parsed_base.username and not parsed_base.password:
                                article_base_url = proposed_base
                        except (TypeError, ValueError):
                            pass
                    article_html = None
                    hidden_article_nodes = set()
                    for element in soup.find_all(True):
                        parent = element.parent
                        parent_hidden = id(parent) in hidden_article_nodes
                        style = str(element.get("style", "")).replace(" ", "").lower()
                        if parent_hidden or element.has_attr("hidden") or str(element.get("aria-hidden", "")).lower() == "true" or "display:none" in style or "visibility:hidden" in style:
                            hidden_article_nodes.add(id(element))
                    for selector in (
                        '[itemprop="articleBody"]', ".post-content", ".article-body",
                        ".article-content", ".entry-content",
                    ):
                        article_html = next((candidate for candidate in soup.select(selector)
                                             if id(candidate) not in hidden_article_nodes
                                             and len(candidate.get_text(" ", strip=True)) > 80), None)
                        if article_html:
                            break
                    if article_html is None:
                        article_html = BeautifulSoup(document.summary(), "html.parser")
                    if article_html:
                        for node in list(article_html.find_all(True)):
                            if getattr(node, "decomposed", False):
                                continue
                            style = str(node.get("style", "")).replace(" ", "").lower()
                            if (node.has_attr("hidden") or str(node.get("aria-hidden", "")).lower() == "true"
                                    or "display:none" in style or "visibility:hidden" in style):
                                node.decompose()
                        for node in article_html.select("script, style, iframe, button, .ie-mobile-ad-carousel, .ad-bg-container, [class*='advert'], [id*='advert']"):
                            node.decompose()
                        for link in article_html.find_all("a"):
                            if re.fullmatch(r"\s*(?:read more|continue reading|read the full (?:story|article))\s*[›»…]?\s*", link.get_text(" ", strip=True), re.I):
                                link.decompose()
                        for node in article_html.find_all(string=lambda value: value and value.strip().lower() == "advertisement"):
                            if getattr(node, "parent", None):
                                node.extract()
                        for link in article_html.find_all("a", href=True):
                            try:
                                link["href"] = urljoin(article_base_url, link["href"])
                            except (TypeError, ValueError):
                                del link["href"]
                        for image in article_html.find_all("img", src=True):
                            try:
                                image["src"] = urljoin(article_base_url, image["src"])
                            except (TypeError, ValueError):
                                del image["src"]
                        content = markdownify(str(article_html), heading_style="ATX", strip=["script", "style", "button"]).strip()
                    else:
                        content = ""
                    structured_text = html.unescape(structured_body) if structured_body else ""
                    prefix_html = BeautifulSoup(str(article_html), "html.parser") if article_html else None
                    visible_with_headings = _visible_html_text(prefix_html)
                    if visible_with_headings.endswith("…"):
                        visible_with_headings = visible_with_headings[:-1].rstrip()
                    elif visible_with_headings.endswith("..."):
                        visible_with_headings = visible_with_headings[:-3].rstrip()
                    visible_content = visible_with_headings
                    source_offset = _structured_prefix_end(structured_text, visible_with_headings) if visible_with_headings else None
                    if source_offset is None and prefix_html:
                        headingless_html = BeautifulSoup(str(prefix_html), "html.parser")
                        for heading in headingless_html.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
                            heading.decompose()
                        visible_content = _visible_html_text(headingless_html)
                        if visible_content.endswith("…"):
                            visible_content = visible_content[:-1].rstrip()
                        elif visible_content.endswith("..."):
                            visible_content = visible_content[:-3].rstrip()
                        source_offset = _structured_prefix_end(structured_text, visible_content) if visible_content else None
                    is_teaser = (
                        source_offset is not None
                        and source_offset < len(structured_text)
                    )
                    if structured_text and (not content or not visible_content):
                        recovered_text = _escape_plain_markdown(structured_text)
                        content = f"{recovered_text}\n\n{content}" if content else recovered_text
                    elif is_teaser:
                        last_visible = visible_content[-1:]
                        next_source = structured_text[source_offset:source_offset + 1]
                        tail_node = _last_visible_text_node(prefix_html)
                        if tail_node is not None:
                            tail_text = str(tail_node)
                            clean_tail = re.sub(r"(?:…|\.{3})\s*$", "", tail_text)
                            if clean_tail != tail_text:
                                replacement = type(tail_node)(clean_tail)
                                tail_node.replace_with(replacement)
                                tail_node = replacement
                        if last_visible.isalnum() and next_source.isalnum():
                            source_start = source_offset
                            while source_start > 0 and not structured_text[source_start - 1].isspace():
                                source_start -= 1
                            source_end_match = re.search(r"\S+", structured_text[source_offset:])
                            partial = visible_content.split()[-1] if visible_content.split() else ""
                            source_end = source_offset + source_end_match.end() if source_end_match else source_offset
                            source_word = structured_text[source_start:source_end]
                            if tail_node is not None and partial and str(tail_node).rstrip().endswith(partial):
                                original_tail = str(tail_node)
                                trimmed = original_tail.rstrip()
                                tail_node.replace_with(trimmed[:-len(partial)] + source_word + original_tail[len(trimmed):])
                                content = markdownify(str(prefix_html), heading_style="ATX", strip=["script", "style", "button"]).strip()
                                continuation = structured_text[source_end:]
                                paragraph_break = bool(re.match(r"\s*\n\s*\n", continuation))
                                suffix = continuation.lstrip()
                                if suffix:
                                    separator = "\n\n" if paragraph_break else (" " if continuation[:1].isspace() else "")
                                    content = f"{content}{separator}{_escape_plain_markdown(suffix)}"
                            else:
                                content = _escape_plain_markdown(structured_text)
                        else:
                            continuation = structured_text[source_offset:]
                            paragraph_break = bool(re.match(r"\s*\n\s*\n", continuation))
                            suffix = continuation.lstrip()
                            if suffix:
                                content = markdownify(str(prefix_html), heading_style="ATX", strip=["script", "style", "button"]).strip()
                                separator = "\n\n" if paragraph_break else (" " if continuation[:1].isspace() else "")
                                content = f"{content}{separator}{_escape_plain_markdown(suffix)}"
                    if not content:
                        fallback = BeautifulSoup(document.summary(), "html.parser")
                        for node in fallback.select("script, style, iframe, button, [hidden], [aria-hidden='true'], [class*='advert'], [id*='advert']"):
                            node.decompose()
                        for link in fallback.find_all("a", href=True): link["href"] = urljoin(article_base_url, link["href"])
                        for image in fallback.find_all("img", src=True): image["src"] = urljoin(article_base_url, image["src"])
                        content = markdownify(str(fallback), heading_style="ATX", strip=["script", "style", "button"]).strip()
                    if not title or not content:
                        raise ArticleContentError("Could not extract readable article text from this page.")
                    words = len(re.findall(r"\S+", content))
                    return {"id": url, "source_url": url, "title": title, "markdown": content,
                            "author_name": author_name, "author_handle": "",
                            "published_at": published_at if isinstance(published_at, str) else "",
                            "word_count": words, "reading_minutes": max(1, math.ceil(words / 220))}
            raise ArticleContentError("This page redirected too many times.")
    except ArticleContentError:
        raise
    except httpx.TimeoutException as exc:
        raise ArticleImageTimeout("Loading this article timed out. Please retry.") from exc
    except (httpx.HTTPError, UnicodeError, ValueError, zlib.error, RecursionError) as exc:
        raise ArticleContentError("Could not fetch this article page. It may block automated access; try another link.") from exc


def _sanitize_svg_for_raster(body: bytes) -> bytes:
    from defusedxml import ElementTree

    try:
        root = ElementTree.fromstring(body)
    except Exception as exc:
        raise ArticleContentError("The article image has invalid SVG content.") from exc
    forbidden = {"script", "foreignobject", "iframe", "object", "embed"}
    local_ids = {element.attrib.get("id") for element in root.iter() if element.attrib.get("id")}
    for parent in root.iter():
        for child in list(parent):
            if child.tag.rsplit("}", 1)[-1].lower() in forbidden:
                parent.remove(child)
        for key in list(parent.attrib):
            local = key.rsplit("}", 1)[-1].lower()
            raw_value = parent.attrib[key].strip()
            value = raw_value.lower()
            parent_name = parent.tag.rsplit("}", 1)[-1].lower()
            same_document_use = (local == "href" and raw_value.startswith("#") and raw_value[1:] in local_ids
                                 and (parent_name == "use" or "gradient" in parent_name))
            same_document_paint = (local in {"fill", "stroke", "clip-path", "mask"}
                                   and re.fullmatch(r'url\(\s*["\']?#[-\w.]+["\']?\s*\)', raw_value, re.IGNORECASE))
            if local == "style":
                allowed = {"color", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-opacity", "opacity", "display", "visibility", "font-size", "font-family", "font-weight", "text-anchor", "clip-path", "mask"}
                declarations = []
                for declaration in raw_value.split(";"):
                    name, separator, value = declaration.partition(":")
                    value = value.strip()
                    declaration_name = name.strip().lower()
                    declaration_paint = declaration_name in {"fill", "stroke", "clip-path", "mask"} and re.fullmatch(r'url\(\s*["\']?#[-\w.]+["\']?\s*\)', value, re.IGNORECASE)
                    if separator and declaration_name in allowed and ("url(" not in value.lower() or declaration_paint):
                        declarations.append(f"{name.strip().lower()}:{value}")
                if declarations: parent.attrib[key] = ";".join(declarations)
                else: del parent.attrib[key]
            elif local.startswith("on") or (local in {"href", "src"} and not same_document_use):
                del parent.attrib[key]
            elif ("url(" in value and not same_document_paint) or "javascript:" in value or "data:" in value:
                del parent.attrib[key]
    import re as _re
    for parent in root.iter():
        if parent.tag.rsplit("}", 1)[-1].lower() == "style" and parent.text:
            css = _re.sub(r"@import[^;]+;?", "", parent.text, flags=_re.I)
            css = _re.sub(r"url\((?!\s*['\"]?#)[^)]+\)", "none", css, flags=_re.I)
            parent.text = css
    return ElementTree.tostring(root, encoding="utf-8")


def _svg_raster_worker(connection, svg: bytes) -> None:
    try:
        import cairosvg
        sanitized = _sanitize_svg_for_raster(svg)
        from defusedxml import ElementTree
        root = ElementTree.fromstring(sanitized)
        def dimension(name):
                match = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)(px|in|cm|mm|pt|pc)?\s*$", root.attrib.get(name, ""), re.I)
                if not match:
                    return None
                unit = match.group(2).lower() if match.group(2) else None
                return float(match.group(1)) * {None: 1, "px": 1, "in": 96, "cm": 96 / 2.54, "mm": 96 / 25.4, "pt": 96 / 72, "pc": 16}[unit]
        width, height = dimension("width"), dimension("height")
        if not width or not height:
            view_box = re.split(r"[\s,]+", root.attrib.get("viewBox", "").strip())
            try: width, height = float(view_box[2]), float(view_box[3])
            except (IndexError, ValueError): width, height = 1.0, 1.0
        ratio = max(width, height, 1.0)
        output_width = max(1, round(1024 * width / ratio))
        output_height = max(1, round(1024 * height / ratio))
        result = cairosvg.svg2png(bytestring=sanitized, output_width=output_width, output_height=output_height, unsafe=False)
        connection.send((True, result))
    except Exception:
        try:
            connection.send((False, b""))
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        connection.close()


def _rasterize_svg(svg: bytes, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ArticleImageTimeout("Loading this article image timed out.")
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_svg_raster_worker, args=(sender, svg), daemon=True)
    try:
        process.start()
        sender.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not receiver.poll(remaining):
            process.terminate()
            process.join(timeout=1)
            raise ArticleImageTimeout("Loading this article image timed out.")
        succeeded, result = receiver.recv()
        process.join(timeout=1)
        if process.is_alive():
            process.terminate()
            process.join(timeout=1)
        if not succeeded:
            raise ArticleContentError("Could not safely convert this SVG article image.")
        return result
    except ArticleContentError:
        raise
    except (OSError, EOFError, RuntimeError) as exc:
        raise ArticleContentError("Could not safely convert this SVG article image.") from exc
    finally:
        receiver.close()
        sender.close()
        if process.is_alive():
            process.terminate()
            process.join(timeout=1)


def _validate_raster_image(body: bytes, media_type: str) -> bytes:
    compatible_avif = False
    if media_type == "image/avif" and len(body) >= 16 and body[4:8] == b"ftyp":
        box_size = int.from_bytes(body[:4], "big")
        box = body[8:min(len(body), box_size if box_size >= 16 else len(body))]
        compatible_avif = any(box[offset:offset + 4] in {b"avif", b"avis"} for offset in range(8, len(box), 4))
    valid = {
        "image/png": body.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": body.startswith((b"GIF87a", b"GIF89a")),
        "image/jpeg": body.startswith(b"\xff\xd8\xff"),
        "image/webp": len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP",
        "image/avif": len(body) >= 12 and body[4:8] == b"ftyp" and (body[8:12] in {b"avif", b"avis"} or compatible_avif),
    }
    if not valid.get(media_type, False):
        raise ArticleContentError("The article image body does not match its declared format.")
    return body


def fetch_web_image(value: str, deadline: float | None = None) -> tuple[bytes, str]:
    """Fetch and validate a small public image, including sanitized SVG rasterization."""
    deadline = deadline or (time.monotonic() + 20)
    url, host, addresses = _validated_web_url(value, timeout=deadline - time.monotonic())
    pinned_addresses = {host: addresses}
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,image/svg+xml",
        "Accept-Encoding": "identity",
    }
    try:
        with _article_http_client(pinned_addresses, deadline, headers) as client:
            for _ in range(6):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ArticleImageTimeout("Loading this article image timed out.")
                with client.stream(
                    "GET", url, follow_redirects=False,
                    timeout=httpx.Timeout(min(15, remaining), connect=min(5, remaining)),
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ArticleContentError("This image redirected without a destination.")
                        url, host, addresses = _validated_web_url(
                            urljoin(url, location), timeout=deadline - time.monotonic()
                        )
                        pinned_addresses[host] = addresses
                        continue
                    response.raise_for_status()
                    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if media_type == "image/jpg":
                        media_type = "image/jpeg"
                    if media_type not in {"image/avif", "image/gif", "image/jpeg", "image/png", "image/webp", "image/svg+xml"}:
                        raise ArticleContentError("The article image has an unsupported format.")
                    body = _read_bounded_response(response, deadline)
                    if media_type == "image/svg+xml":
                        body = _rasterize_svg(body, deadline)
                        media_type = "image/png"
                        if len(body) > 5_000_000:
                            raise ArticleContentError("The article image is too large to load.")
                    else:
                        _validate_raster_image(body, media_type)
                    return body, media_type
        raise ArticleContentError("This image redirected too many times.")
    except ArticleContentError:
        raise
    except httpx.TimeoutException as exc:
        raise ArticleImageTimeout("Loading this article image timed out.") from exc
    except (httpx.HTTPError, UnicodeError, ValueError, zlib.error) as exc:
        raise ArticleContentError("Could not load this article image.") from exc


def parse_article_link(value: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower().removesuffix(".").removeprefix("www.")
        match = re.fullmatch(r"/([A-Za-z0-9_]{1,15}|i/web)/status/([0-9]+)(?:/)?", parsed.path)
        if (parsed.scheme != "https" or host not in {"x.com", "twitter.com", "mobile.twitter.com"}
                or parsed.username or parsed.password or parsed.port not in {None, 443} or not match):
            raise ValueError()
        return match[2], f"https://x.com/{match[1]}/status/{match[2]}"
    except (ValueError, TypeError, AttributeError):
        raise ArticleLinkError("Paste a full X or Twitter post link, such as https://x.com/username/status/123. Use the post that contains the article.") from None


def normalize_article(payload, source_url):
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ArticleContentError("X returned an unreadable article response. Try loading the article again.")
    title, body = data.get("articleTitle"), data.get("articleText")
    if not isinstance(title, str) or not title.strip() or not isinstance(body, str) or not body.strip():
        raise ArticleContentError("This post does not expose a full X article. Check the link and your Twitter CLI access; a post preview is not enough to print the article.")
    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    handle = author.get("screenName", "")
    handle = handle if isinstance(handle, str) and re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle) else ""
    rich = payload.get("rich_article")
    if isinstance(rich, dict):
        body = rich_article_markdown(rich) or body
    words = len(re.findall(r"\S+", body))
    return {
        "id": parse_article_link(source_url)[0], "source_url": source_url,
        "title": title.strip(), "markdown": body.replace("\r\n", "\n").strip("\r\n"),
        "author_name": author.get("name") if isinstance(author.get("name"), str) else "",
        "author_handle": handle, "published_at": data.get("createdAtISO") if isinstance(data.get("createdAtISO"), str) else "",
        "word_count": words, "reading_minutes": max(1, math.ceil(words / 220)),
    }


def article_image(media):
    """Only embed original images hosted on X's image CDN."""
    info = media.get("media_info", {}) if isinstance(media, dict) else {}
    url = info.get("original_img_url")
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname != "pbs.twimg.com" or parsed.username
                or parsed.password or parsed.port not in {None, 443}):
            return ""
    except ValueError:
        return ""
    query = dict(parse_qsl(parsed.query))
    query["name"] = "orig"
    url = urlunsplit(parsed._replace(query=urlencode(query), fragment=""))
    # Angle brackets prevent parentheses in a URL from terminating Markdown.
    url = url.replace("<", "%3C").replace(">", "%3E").replace("\n", "%0A").replace("\r", "%0D")
    alt = media.get("alt_text") or info.get("alt_text") or ""
    alt = re.sub(r"[\\\[\]\r\n]", " ", str(alt))
    return f"![{alt}](<{url}>)"


def rich_article_markdown(article):
    state = article.get("content_state") or {}
    blocks = state.get("blocks") or []
    if not blocks:
        return ""
    entities = state.get("entityMap") or {}
    if isinstance(entities, list):
        entities = {str(item["key"]): item.get("value", {}) for item in entities if isinstance(item, dict) and "key" in item}
    media = {str(item.get("media_id")): item for item in article.get("media_entities", []) if isinstance(item, dict)}
    parts = []
    cover = article_image(article.get("cover_media"))
    if cover:
        parts.append(cover)
    ordered_counter = 0
    for block in blocks:
        kind, text = block.get("type", "unstyled"), block.get("text", "")
        if kind == "atomic":
            for span in block.get("entityRanges", []):
                entity = entities.get(str(span.get("key")), {})
                data = entity.get("data") or {}
                if entity.get("type") == "MEDIA":
                    for item in data.get("mediaItems", []):
                        image = article_image(media.get(str(item.get("mediaId"))))
                        if image:
                            parts.append(image)
                elif entity.get("type") == "MARKDOWN" and isinstance(data.get("markdown"), str):
                    parts.append(data["markdown"])
                elif entity.get("type") == "DIVIDER":
                    parts.append("---")
                elif entity.get("type") == "TWEET" and re.fullmatch(r"[0-9]+", str(data.get("tweetId", ""))):
                    parts.append(f"[View embedded post on X](https://x.com/i/web/status/{data['tweetId']})")
            continue
        if not text:
            continue
        if kind != "ordered-list-item":
            ordered_counter = 0
        prefix = {"header-one": "# ", "header-two": "## ", "header-three": "### ",
                  "blockquote": "> ", "unordered-list-item": "- "}.get(kind, "")
        if kind == "ordered-list-item":
            ordered_counter += 1
            prefix = f"{ordered_counter}. "
        parts.append(f"```\n{text}\n```" if kind == "code-block" else prefix + text)
    return "\n\n".join(parts)


def _read_article(tweet_id, timeout=45):
    command = [*cli_python_command(), "-c",
               "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')",
               str(Path(__file__).with_name("article_bridge.py"))]
    try:
        result = subprocess.run(
            command,
            input=json.dumps({"tweet_id": tweet_id}),
            capture_output=True,
            text=True,
            timeout=max(0.1, min(45, timeout)),
            check=False,
            env={**os.environ, **cli_environment()},
        )
    except FileNotFoundError as exc:
        raise CliNotFoundError("The twitter CLI Python interpreter was not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise CliTimeoutError("Loading this X article timed out. Please retry.") from exc
    if result.returncode:
        raise CliExecutionError("Unable to load the article")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise InvalidCliOutputError("X returned an invalid article response") from exc


def fetch_article(url):
    try:
        tweet_id, source_url = parse_article_link(url)
    except ArticleLinkError:
        try:
            host = (urlsplit(url.strip()).hostname or "").lower().removesuffix(".").removeprefix("www.")
        except (ValueError, AttributeError):
            host = ""
        if host in {"x.com", "twitter.com", "mobile.twitter.com"}:
            raise
        return fetch_web_article(url)
    try:
        result = _read_article(tweet_id)
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise ArticleContentError("The X client could not retrieve this article. Confirm the saved X account can access the original post, then retry.") from exc
    return normalize_article(result, source_url)
